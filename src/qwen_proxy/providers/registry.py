"""Resolve a turn once, before touching any account, project, login or browser."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from functools import cached_property
from typing import Any

from fastapi import Request, Response

from .. import timing
from ..apikey import looks_like_api_key
from ..errors import InvalidRequest, ModelUnavailable
from ..local import routing
from ..local.config import Config
from ..local.service import LocalService
from ..local.transport import LOCAL_HEADER
from ..server import eventlog
from ..settings import get_settings
from . import scope
from .adapter import Adapter, Handler, Turn
from .config import Choices
from .errors import ProviderError
from .freebuff import FreebuffAdapter
from .idempotency import Idempotency
from .qwen import QwenAdapter
from .scope import local_model


def _field(request: Request, header: str, body: dict[str, Any], name: str) -> str | None:
    values = request.headers.getlist(header)
    if len(values) > 1:
        raise InvalidRequest(f"{header} may be sent once")
    if name in body:
        values.append(body[name])
    if not values:
        return None
    if any(not isinstance(v, str) or not v or v.strip() != v or not v.isprintable() or len(v) > 256 for v in values):
        raise InvalidRequest(f"{header} must be a nonempty printable string up to 256 characters")
    if values[0] != values[-1]:
        raise InvalidRequest(f"{header} and {name} disagree")
    return values[0]


def check_local(request: Request, body: dict[str, Any]) -> None:
    from ..server.app import _trusted_caller

    if not _trusted_caller(request, reads=request.method == "GET"):
        raise ProviderError("forbidden", "Local inference requires a local client or trusted WireGuard peer.", 403)
    if request.method == "GET" and ("model" in body or "model" in request.query_params):
        raise InvalidRequest("Select a local model by its path.")
    if (any(key in body or key in request.query_params for key in ("token", "conversation_id", "parent_id"))
            or any(header in request.headers for header in ("x-qwen-account", "x-qwen-group", "x-qwen-project"))
            or any(looks_like_api_key(value) for header in ("authorization", "x-api-key")
                   for value in request.headers.getlist(header))):
        raise InvalidRequest("Local inference does not use a Qwen login, account, project or conversation.")


def selector(request: Request, body: dict[str, Any]) -> str | None:
    # Even a catalog lookup for an unfamiliar slash ID must not precede these refusals.
    if LOCAL_HEADER in request.headers:
        raise InvalidRequest("Local model requests must not return to qwen-proxy.")
    routing.check_fields(request, body)
    for key in (*body, *request.query_params):
        if key != key.strip().lower() and key.strip().lower() in ("model", "provider"):
            raise InvalidRequest("Use model and provider as written.")
    for key in ("conversation_id", "parent_id"):
        for value in (body.get(key), *request.query_params.getlist(key)):
            scope.check_id(value)
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        raise InvalidRequest("model must be a string")
    if any(scope.retired_model(name) for name in (model or "", *request.query_params.getlist("model"))):
        raise InvalidRequest("Unknown provider or model.")
    if any(local_model(name) for name in request.query_params.getlist("model")):
        raise InvalidRequest("Select a local model in the request body or model path, not the query.")
    query = request.query_params.getlist("provider")
    if len(query) > 1 or query and "provider" in body and body["provider"] != query[0]:
        raise InvalidRequest("Conflicting provider choices.")
    selected = _field(request, "X-Provider", {"provider": query[0]} if query else body, "provider")
    if model and local_model(model):
        if request.method == "GET" or selected not in (None, "local"):
            raise InvalidRequest("Unexpected local model selector.")
        selected = "local"
    if selected == "local" and "model" in request.query_params:
        raise InvalidRequest("Conflicting model choices.")
    return selected


@contextlib.contextmanager
def _slot(adapter: Adapter | LocalService, limit: int) -> Iterator[None]:
    if limit and adapter.active >= limit:
        raise ProviderError("provider_busy", "The provider is at its concurrency limit.", 429)

    adapter.active += 1
    try:
        yield
    finally:
        adapter.active -= 1


class Registry:
    def __init__(self, chat: Handler, text: Handler, catalog: Callable[[], Awaitable[list[str]]]) -> None:
        self._catalog = catalog
        self._adapters: dict[str, Adapter] = {QwenAdapter.id: QwenAdapter(chat, text)}
        self.freebuff = FreebuffAdapter()
        self.local = LocalService()
        self._local_keys = Idempotency()
        self._waiting: deque[asyncio.Future] = deque()
        self.controls = asyncio.Lock()
        self.listed: set[str] = set()

    @property
    def adapters(self) -> dict[str, Adapter]:
        """Freebuff only while it is on: off, its name is as unknown as any other."""
        return {**self._adapters, self.freebuff.id: self.freebuff} if get_settings().freebuff else self._adapters

    @cached_property
    def choices(self) -> Choices:
        return Choices.load()

    async def configure(self, changes: dict[str, Any]) -> None:
        # A client leaving must not release the lock while its replace is still pending.
        saving = asyncio.create_task(self._save(changes))
        try:
            await asyncio.shield(saving)
        except asyncio.CancelledError:
            saving.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            raise

    async def _save(self, changes: dict[str, Any]) -> None:
        async with self.controls:
            choices = self.choices.updated(changes)
            await asyncio.to_thread(choices.save)
            self.choices = choices

    def _known(self, model: str) -> bool:
        from ..model_info import LIVE
        from ..models import FALLBACK_MODELS, parse_model_id

        base = parse_model_id(model).base.lower()
        return base in self.listed or base in FALLBACK_MODELS or any(base == key.lower() for key in LIVE.entries())

    def split(self, model: str, selected: str | None, *, lookup: bool = False) -> tuple[str, str]:
        if scope.retired_model(model):
            raise ModelUnavailable("Unknown provider or model.")
        if local_model(model):
            if selected not in (None, "local"):
                raise InvalidRequest("The model and provider disagree.")
            if not model.startswith("local/") or model.count("/") != 1 or not model.removeprefix("local/").strip():
                raise ModelUnavailable("Unknown local model.")
            return "local", model
        prefix, slash, name = model.partition("/")
        if (not slash or "@" in prefix or prefix.lower() == "code"
                or prefix not in self.adapters and (lookup or self._known(model))):
            prefix, name = "qwen", model
        if prefix not in self.adapters or not name.strip():
            raise ModelUnavailable("Unknown provider or model.")
        inner, nested, _ = name.partition("@")[0].partition("/")
        if nested and prefix == "qwen" and inner in self.adapters:
            raise ModelUnavailable("Nested provider names are not supported.")
        if selected and selected != prefix:
            raise InvalidRequest("The model and provider disagree.")
        return prefix, name

    def _wake(self) -> None:
        if self._waiting and not self._waiting[0].done() and self.local.active < self.local.config.concurrency:
            self._waiting[0].set_result(None)

    @contextlib.contextmanager
    def _local_slot(self, config: Config) -> Iterator[None]:
        try:
            with _slot(self.local, config.concurrency):
                yield
        finally:
            self._wake()

    async def _admit(self, request: Request, config: Config) -> None:
        service = self.local
        routing.current(service, config)
        if service.active < config.concurrency and not self._waiting:
            eventlog.hold(self._local_slot(config))
            return
        if not config.queue_timeout or len(self._waiting) >= 32:
            raise ProviderError("provider_busy", "The provider is at its concurrency limit.", 429)

        worker = service._worker
        began = timing.clock()
        wake = asyncio.get_running_loop().create_future()
        self._waiting.append(wake)
        service.queued += 1
        leaving = asyncio.create_task(request.receive())
        try:
            while True:
                routing.current(service, config)
                remaining = config.queue_timeout - (timing.clock() - began)
                if remaining <= 0:
                    raise ProviderError("local_queue_timeout", "Timed out waiting for the local model.", 429)
                if self._waiting[0] is wake and service.active < config.concurrency:
                    eventlog.hold(self._local_slot(config))
                    break
                # Uvicorn waits for open requests before closing the local service.
                if wake.done():
                    wake = self._waiting[0] = asyncio.get_running_loop().create_future()
                await asyncio.wait((leaving, wake), timeout=min(remaining, 0.1), return_when=asyncio.FIRST_COMPLETED)
                if leaving.done():
                    raise ProviderError("local_disconnect", "The client disconnected.", 499)
        finally:
            self._waiting.remove(wake)
            service.queued -= 1
            self._wake()
            timing.current().queued += timing.clock() - began
            leaving.cancel()
            await asyncio.gather(leaving, return_exceptions=True)
        routing.current(service, config)
        if service._worker is not worker:
            raise ProviderError("local_stale", "The local model changed while waiting.", 409)

    async def respond(self, request: Request, body: dict[str, Any], *, text: bool = False) -> Response:
        selected = selector(request, body)
        route = routing.selection(request, body, text=text)
        model = body.get("model")
        if model:
            provider, name = self.split(model.strip(), selected, lookup=True)
            alias = name != model.strip()
            if provider == "qwen" and (alias or "/" in name.partition("@")[0]) and not name.lower().startswith("code/"):
                if not self._known(name):
                    try:
                        self.listed = {key.lower() for key in await self._catalog()}
                    except Exception:
                        raise ModelUnavailable("Cannot verify the model in the Qwen catalog.") from None
                    if not self._known(name):
                        raise ModelUnavailable("Unknown provider or model.")
            if provider == "qwen" and alias:
                body = {**body, "model": name}
        else:
            provider = selected or "qwen"
            if provider != "local" and provider not in self.adapters:
                raise ModelUnavailable("Unknown provider.")
        eventlog.note(provider=provider)
        if provider == "local":
            check_local(request, body)
            cfg = self.local.config
            if not route:
                if body.get("model", cfg.model_id) != cfg.model_id:
                    raise ModelUnavailable("Unknown local model.")
                if cfg.mode == "off":
                    raise ProviderError("local_unavailable", "Local inference is off.", 503)
                body = {**body, "model": cfg.model_id}
        if "idempotency_key" in body:
            raise InvalidRequest("Send Idempotency-Key as a header.")
        turn = Turn(request, body, _field(request, "X-Agent-Id", body, "agent_id") or "",
                    _field(request, "X-Project-Id", body, "project_id") or "",
                    _field(request, "Idempotency-Key", {}, "idempotency_key"), text)
        if provider == "local":
            from ..local.adapter import respond

            if not route:
                await self._admit(request, cfg)
            if turn.key:
                self._local_keys.claim(turn.key, body=body, agent=turn.agent, project=turn.project)
            if route:
                remote = await routing.dispatch(turn, route, self.local, cfg)
                if remote is not None:
                    return remote
                await self._admit(request, cfg)
            return await respond(turn, self.local)
        adapter = self.adapters[provider]
        eventlog.hold(_slot(adapter, getattr(self.choices, provider + "_concurrency", 0)))
        return await adapter.respond(turn, self.choices)
