"""The dashboard's routes of the captcha view (``captcha_view``): what there is to solve, the switch, and the WebSocket.

Public API: add_routes.

Whoever may use the dashboard, this computer and its WireGuard peers, may open the view; only this computer itself switches it on
or off. No list of what a paired device or a node may ask for has these routes.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import APIRouter, FastAPI, Request, WebSocket

from .. import phone_alert
from ..account_runtime import RUNTIMES
from ..accounts import DEFAULT
from ..captcha_view import VIEW, Session, kind_of
from ..contracts import ChatBackend
from ..errors import ConfigError, InvalidRequest, QwenError
from ..identity import system_name
from ..settings import get_settings
from ..wireguard import trusted
from . import attention, setup_api
from .guard import SOCKET
from .local_api import _here

__all__ = ["add_routes"]

log = logging.getLogger("qwen_proxy.server")

_PATH = "/ui/api/captcha-view"
_MAX_MESSAGE = 1024
HELLO_SECONDS = 5.0


class NotHere(QwenError):
    http_status = 403
    error_type = "invalid_request_error"
    code = "not_here"


async def _message(ws: WebSocket) -> str | None:
    """None: the page left. Raises ValueError for what our page does not send."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        return None
    text = message.get("text")
    if text is None or len(text) > _MAX_MESSAGE:
        raise ValueError
    return text


def _account(text: str) -> str:
    hello = json.loads(text)
    if not isinstance(hello, dict) or hello.keys() != {"account"} or not isinstance(hello["account"], str):
        raise ValueError
    return hello["account"]


def _no_frames(record: logging.LogRecord) -> bool:
    """At DEBUG the WebSocket library logs what each message says: where the person's finger is."""
    return record.levelno > logging.DEBUG or record.msg not in ("< %s", "> %s")


def _computer() -> str:
    return phone_alert.device_name(get_settings()) or system_name()


def add_routes(app: FastAPI, router: APIRouter, writes: Sequence[Any], save: Callable[[dict[str, str | None]], list[str]],
               current_backend: Callable[[], ChatBackend | None]) -> None:
    """``save``: store settings and give them to the running server."""
    from .dashboard import Forbidden, _body

    logging.getLogger("uvicorn.error").addFilter(_no_frames)

    def transport_of(account: str) -> Any:
        """The transport of an account whose Chrome is attached. Nothing is made or started for a view."""
        from ..browser import BrowserTransport

        backend = current_backend() if account == DEFAULT else attention.in_use(account)
        transport = backend.transport if backend is not None else None
        return transport if isinstance(transport, BrowserTransport) and transport.attached else None

    def from_here(request: Request) -> bool:
        """Whether this computer itself asks; a WireGuard peer may ask too, and nobody else."""
        here = _here(request)
        if not here and (request.scope.get("local_peer") or not trusted(request.scope, get_settings())):
            raise Forbidden("The captcha view is only for this computer or a trusted WireGuard peer.")
        return here

    async def shown() -> list[dict[str, Any]]:
        open_ = [transport for account in (DEFAULT, *RUNTIMES._web) if (transport := transport_of(account)) is not None]
        kinds = await asyncio.gather(*map(kind_of, open_))
        return [{"id": transport.account.id or DEFAULT, "label": transport.account.label, "kind": kind}
                for transport, kind in zip(open_, kinds, strict=True) if kind is not None]

    async def body(here: bool) -> dict[str, Any]:
        settings = get_settings()
        return {"on": settings.captcha_view, "can_change": here and setup_api._overridden(settings, setup_api.VIEW) is None,
                "wireguard": bool(settings.wireguard), "here": here, "computer": _computer(),
                "accounts": await shown() if settings.captcha_view else []}

    @router.get(_PATH)
    async def view(request: Request) -> dict[str, Any]:
        return await body(from_here(request))

    @router.put(_PATH, dependencies=list(writes))
    async def switch(request: Request) -> dict[str, Any]:
        if not from_here(request):
            raise NotHere("Only this computer itself can switch the captcha view on or off.")
        on = (await _body(request)).get("on")
        if not isinstance(on, bool):
            raise InvalidRequest("on must be true or false")
        if message := setup_api._overridden(get_settings(), setup_api.VIEW):
            raise setup_api.Overridden(message)
        try:
            save({setup_api.VIEW: "1" if on else "0"})
        except ConfigError as exc:
            raise InvalidRequest(str(exc)) from None
        except OSError as exc:
            raise QwenError(f"config.env cannot be written ({type(exc).__name__}); nothing was changed") from None
        log.info("dashboard: captcha view switched %s", "on" if on else "off")
        if not on:
            VIEW.end("off")
        return await body(True)

    # Not on the router: its dependencies are for requests. The guard has checked Host, Origin and peer.
    @app.websocket(SOCKET)
    async def socket(ws: WebSocket) -> None:
        await ws.accept()
        said = {"account": "", "label": "", "computer": _computer()}
        state: str | None = "refused"
        try:
            hello = await asyncio.wait_for(_message(ws), HELLO_SECONDS)
            if hello is None:
                return
            said["account"] = _account(hello)
            state = await opened(ws, said)
        except (ValueError, RecursionError, asyncio.TimeoutError):
            pass
        with contextlib.suppress(Exception):  # the page may be gone
            if state is not None:
                await ws.send_text(json.dumps({"state": state, **said}))
            await ws.close()

    async def opened(ws: WebSocket, said: dict[str, str]) -> str | None:
        """Run the session. The state to close with when there is none; None: the page was told, or left."""
        if not get_settings().captcha_view:
            return "off"
        transport = transport_of(said["account"])
        if transport is None:
            return "gone"
        said["label"] = transport.account.label

        async def send(message: str | bytes) -> None:
            await (ws.send_text(message) if isinstance(message, str) else ws.send_bytes(message))

        session = Session(transport, said, lambda: _message(ws), send)
        if not VIEW.take(session):
            return "busy"
        try:
            log.info("captcha view opened from %s, account %s", ws.client.host if ws.client else "?", said["label"])
            await session.run()
        finally:
            VIEW.leave(session)
        return None
