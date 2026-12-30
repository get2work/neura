"""Fresh text-only turns on one explicitly shared, signed-in browser account."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager

from fastapi import FastAPI

from .. import accounts, captcha, chats, timing
from ..account_runtime import DEFAULT_WEB, RUNTIMES, web_of
from ..browser import BrowserTransport
from ..contracts import DEFAULT_MODEL, ChatBackend, ChatRequest, ContentEvent, DoneEvent, ReasoningEvent, UsageEvent
from ..errors import ConfigError
from ..fallback import SendBudget
from ..providers.errors import ProviderError
from ..providers.registry import _slot
from ..settings import get_settings
from . import eventlog

MODEL = DEFAULT_MODEL
_MAX_ANSWER = 64 * 1024
_IDENTITY = re.compile("[0-9a-f]{64}")
_default: str | None = None


def _enabled() -> bool:
    settings = get_settings()
    return settings.ui and settings.browser and not eventlog.stopping()


async def resume(app: FastAPI) -> None:
    """After browser startup, only a saved default grant needs its login confirmed again."""
    from ..local import pair_store

    global _default
    _default = None
    try:
        saved = await asyncio.to_thread(pair_store.read)
        if any(row.get("qwen", {}).get("account") == accounts.DEFAULT for row in saved["inbound"]):
            await asyncio.wait_for(refresh(app), 5)
    except Exception:
        pass  # a broken or unavailable pairing never interrupts the ordinary browser watcher


async def refresh(app: FastAPI) -> None:
    """Host only. A default login saved on disk can be from a different browser or run."""
    global _default
    try:
        if _enabled() and app.state.shared_turns is not None and not DEFAULT_WEB.signing_in:
            backend = await app.state.shared_backend()
            transport = backend.transport
            if isinstance(transport, BrowserTransport) and transport.account is DEFAULT_WEB and await transport.running():
                _default = await transport.shared_owner(remember_default=True)
                return
    except asyncio.CancelledError:
        _default = None
        raise
    except Exception:
        pass
    _default = None


def available() -> list[dict]:
    """Host-only candidates for a grant. Never use this list alone as authority to send."""
    if not _enabled():
        return []
    try:
        known = accounts.load()
    except ConfigError:
        return []
    rows = []
    choices = [(accounts.DEFAULT, accounts.DEFAULT), *((a.id, a.label) for a in known.browser if a.enabled)]
    for account, label in choices:
        identity = accounts.confirmed_login(account)
        web = DEFAULT_WEB if account == accounts.DEFAULT else RUNTIMES._web.get(account)
        if web is not None and web.switches.logged_in is False:
            continue
        if identity and _IDENTITY.fullmatch(identity) and (account != accounts.DEFAULT or identity == _default):
            rows.append({"id": account, "label": label, "identity": identity})
    return rows


def _config(account: str, identity: str) -> accounts.BrowserAccount | None:
    known = accounts.load()
    config = None
    if account != accounts.DEFAULT:
        config = known.enabled(account)
        if not isinstance(config, accounts.BrowserAccount) or account != config.id:
            raise ValueError
    if not _IDENTITY.fullmatch(identity) or accounts.confirmed_login(account) != identity:
        raise ValueError
    return config


async def active(app: FastAPI, account: str, identity: str) -> bool:
    """Discovery only: never start a backend, probe a port or ask the page who is signed in."""
    try:
        config = await asyncio.to_thread(_config, account, identity)
        if not _enabled() or app.state.shared_turns is None:
            return False
        if config is None:
            if identity != _default:
                return False
            web, backend = DEFAULT_WEB, app.state.backend
        else:
            web = RUNTIMES._web.get(account)
            if not web or not web.started or web.leaving or web.config != config:
                return False
            backend = web.client()
        if backend is None or web.signing_in or web.switches.logged_in is False or web_of(backend) is not web:
            return False
        transport = backend.transport
        return isinstance(transport, BrowserTransport) and transport.account is web and transport.attached
    except Exception:
        return False


def _text(messages: list) -> list[dict]:
    if not messages or len(messages) % 2 == 0:
        raise ValueError
    result = []
    for i, message in enumerate(messages):
        role = "assistant" if i % 2 else "user"
        if (not isinstance(message, dict) or message.keys() != {"role", "content"} or message["role"] != role
                or not isinstance(message["content"], str) or not message["content"].strip()):
            raise ValueError
        result.append({"role": role, "content": message["content"]})
    return result


async def _collect(backend: ChatBackend, request: ChatRequest) -> str:
    from .app import _aclose

    events = backend.create_chat(request)
    size, parts = 0, []
    try:
        async for event in events:
            if isinstance(event, ContentEvent):
                size += len(event.text.encode())
                if size > _MAX_ANSWER:
                    raise ValueError
                if event.text:
                    parts.append(event.text)
            elif isinstance(event, DoneEvent):
                text = "".join(parts)
                if event.model in (None, MODEL) and text.strip() and eventlog.mask(text) == text:
                    return text
                raise ValueError
            elif not isinstance(event, (ReasoningEvent, UsageEvent)):
                raise ValueError
    finally:
        await _aclose(events)
    raise ValueError


@contextmanager
def _active(app: FastAPI, account: str, label: str) -> Iterator[None]:
    """Count the request for removal, restart and shutdown, even before it gets a turn slot."""
    registry = app.state.providers
    with ExitStack() as stack:
        stack.enter_context(_slot(registry.adapters["qwen"], registry.choices.qwen_concurrency))
        turns, task = app.state.shared_turns, asyncio.current_task()
        turns.add(task)
        stack.callback(turns.discard, task)
        log = eventlog.REQUESTS
        row = eventlog.RequestSummary(uuid.uuid4().hex[:12], eventlog._iso(time.time()), "paired Qwen",
                                      model=MODEL, account=account, account_label=label, provider="qwen", backend="web")
        stack.callback(timing.CURRENT.reset, timing.CURRENT.set(row.timing))
        log.begin(row)
        log.running += 1
        try:
            yield
            row.status = 200
        except asyncio.CancelledError:
            row.status = 499
            raise
        finally:
            row.status = row.status or 502
            row.duration_ms = int((time.monotonic() - row.started) * 1000)
            log.running -= 1
            log.add(row)


async def answer(app: FastAPI, account: str, identity: str, messages: list,
                 allowed: Callable[[], Awaitable[bool]]) -> str:
    """No routing, key selection, reuse or retries. Permission and browser ownership must survive every wait."""
    try:
        turns = app.state.shared_turns
        if turns is None or not _enabled() or await allowed() is not True:
            raise ValueError
        text = _text(messages)
        config = await asyncio.to_thread(_config, account, identity)
        if turns is not app.state.shared_turns:
            raise ValueError
        web = RUNTIMES.web(config) if config else DEFAULT_WEB

        async def check() -> None:
            if await asyncio.to_thread(_config, account, identity) != config or await allowed() is not True:
                raise ValueError
            web.check_usable()
            if turns is not app.state.shared_turns or not _enabled() or web.signing_in or web.captcha.blocked:
                raise ValueError

        with _active(app, account, web.label), ExitStack() as stack:
            await check()
            # Only QwenClient may spend the model's recovery probe, once it has a turn slot.
            if web.usage.chat_limit():
                raise ValueError
            if web is DEFAULT_WEB:
                backend = await app.state.shared_backend()
            else:
                web.unread = web.unread or not web.started
                backend = web.client()
            transport = backend.transport
            if (web_of(backend) is not web or not isinstance(transport, BrowserTransport) or transport.account is not web
                    or await transport.shared_owner() != identity):
                raise ValueError
            async with chats.original_login(transport, identity, None):
                stack.callback(captcha.AGAIN.reset, captcha.AGAIN.set(check))
                stack.callback(transport.shared_send.reset, transport.shared_send.set(check))
                await check()
                request = ChatRequest(MODEL, text, account=web.id, reasoning_effort="none", fallback=False,
                                      prompt_style="labeled", kind="paired", title_text="Paired Qwen chat",
                                      sends=SendBudget(limit=1), may_send=check)
                result = await _collect(backend, request)
                if await transport.known_owner() != identity or identity in result or app.state.ui.token in result:
                    raise ValueError
                await check()
                return result
    except Exception:
        raise ProviderError("paired_qwen", "Shared Qwen chat unavailable.") from None
