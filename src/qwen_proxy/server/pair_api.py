"""Loopback-only pairing controls and the separate, two-operation TLS application."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from ..errors import InvalidRequest, QwenError, UnsupportedMediaType
from ..local import devices, transport
from ..providers.errors import ProviderError
from ..settings import get_settings
from ..tools import _DIRECT_DECODER, _valid_strings
from . import device_api
from .dashboard import Forbidden
from .local_api import _direct_dashboard

log = logging.getLogger("qwen_proxy.server")
_PATH = "/ui/api/local/pairing"
_SMALL = 8192
_ACTIONS = {
    "invite": ("name", "address", "grants"), "cancel": (), "join": ("code", "name"),
    "permissions": ("id", "grants", "expected"), "revoke": ("id",), "forget": ("id",),
}
_GRANTS = {"allow_inference", "allow_management", "allow_automatic"}


async def _body(request: Request, limit: int) -> dict:
    headers = request.headers
    if (len(headers.getlist("content-type")) != 1 or "content-encoding" in headers
            or not re.fullmatch(r'application/json(?:\s*;\s*charset=(?:utf-8|"utf-8"))?',
                                headers["content-type"], re.I)):
        raise UnsupportedMediaType("Send application/json.")
    length = headers.get("content-length")
    if (len(headers.getlist("content-length")) > 1 or length is not None and (
            "transfer-encoding" in headers or not re.fullmatch("[0-9]{1,16}", length))
            or headers.getlist("transfer-encoding") not in ([], ["chunked"])):
        raise InvalidRequest("Invalid body length.")
    if length and int(length) > limit:
        raise ProviderError("too_large", "Request too large.", 413)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise ProviderError("too_large", "Request too large.", 413)
        data.extend(chunk)
    try:
        body = _DIRECT_DECODER.decode(data.decode("utf-8"))
        if (length is None or int(length) == len(data)) and isinstance(body, dict) and _valid_strings(body):
            return body
    except (ValueError, RecursionError):
        pass
    raise InvalidRequest("Send a JSON object.")


def _arguments(body: dict, fields: tuple[str, ...]) -> list:
    if body.keys() != set(fields):
        raise InvalidRequest("Invalid pairing fields.")
    for key, value in body.items():
        if key in ("grants", "expected"):
            if (not isinstance(value, dict) or value.keys() != _GRANTS
                    or not all(type(flag) is bool for flag in value.values())):
                raise InvalidRequest("Specify all three permissions as booleans.")
        elif not isinstance(value, str) or key != "address" and not value.strip():
            raise InvalidRequest("Expected nonempty text for pairing.")
    return [body[key] for key in fields]


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    def endpoint(action: str):
        async def pairing(request: Request) -> Response:
            if not _direct_dashboard(request):
                raise Forbidden("Pair devices only on this computer.")
            try:
                args = [] if action == "status" else _arguments(await _body(request, _SMALL), _ACTIONS[action])
                result = await getattr(request.app.state.pairing, action)(*args)
                return JSONResponse(result)
            except (ProviderError, InvalidRequest, UnsupportedMediaType):
                raise
            except Exception:
                raise ProviderError("pairing", "Device pairing unavailable.", 503) from None
        return pairing

    router.get(_PATH, name="pairing_status")(endpoint("status"))
    for action in _ACTIONS:
        router.post(f"{_PATH}/{action}", name="pairing_" + action, dependencies=writes)(endpoint(action))


def _authorize(pairing, token: str) -> set[str]:
    if not token or not token.isascii() or not token.isprintable() or " " in token or "," in token:
        raise devices.forbidden()
    scopes = pairing.authorize(token)
    if not isinstance(scopes, set) or scopes - {"management", "inference", "automatic"}:
        raise devices.forbidden()
    return scopes.copy()


async def _peer(app: FastAPI, request: Request) -> Response:
    scope = request.scope
    path = scope["path"]
    if (scope["method"] != "POST" or path not in ("/pair", devices.PEER_PATH)
            or scope.get("raw_path") != path.encode() or scope.get("root_path") or scope["query_string"]):
        return device_api._failure(404)
    headers = request.headers
    if (not get_settings().ui or scope["scheme"] != "https" or not headers.get("host")
            or len(set(headers)) != len(headers) or set(headers) - device_api._HEADERS
            or "," in headers["host"] or headers.get("connection", "close").lower() not in ("close", "keep-alive")):
        raise devices.forbidden()
    pairing = app.state.pairing
    if path == "/pair":
        if devices.PEER_HEADER in headers:
            raise devices.forbidden()
        return JSONResponse(await pairing.redeem(await _body(request, _SMALL)))

    token = headers.get(devices.PEER_HEADER, "")
    scopes = _authorize(pairing, token)
    body = await _body(request, transport._MAX_REQUEST)
    # A slow upload must not outlive a revocation or gain new permissions.
    scopes &= _authorize(pairing, token)
    port = get_settings().port
    internal = Request({
        "type": "http", "http_version": "1.1", "scheme": "http", "app": app, "local_peer": True, "paired_peer": True,
        "method": "POST", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "server": ("127.0.0.1", port), "client": ("127.0.0.1", 0),
        "headers": [(b"host", f"127.0.0.1:{port}".encode()), (b"content-type", b"application/json")],
    }, request.receive)
    reply = await device_api.dispatch(internal, body, scopes, token)
    # A snapshot can outlive a revocation while the local service gathers telemetry.
    if "inference" not in body and get_settings().share_verification is True and not scopes <= _authorize(pairing, token):
        raise devices.forbidden()
    return reply


def create_pairing(app: FastAPI):
    async def peer_app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close"})
            return
        if scope["type"] != "http":
            return
        started = streaming = False

        async def output(message: Message) -> None:
            nonlocal started, streaming
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["cache-control"] = "no-store"
                streaming = headers.get("content-type", "").startswith("text/event-stream")
            await send(message)

        try:
            reply = await _peer(app, Request(scope, receive))
            await reply(scope, receive, output)
        except ClientDisconnect:
            return
        except Exception as exc:
            if not started:
                status = exc.http_status if isinstance(exc, QwenError) else 502
                await device_api._failure(status)(scope, receive, output)
            elif streaming:
                frame = b"data: " + device_api._failure(502).body + b"\n\ndata: [DONE]\n\n"
                await send({"type": "http.response.body", "body": frame})

    try:
        from ..local.pairing import Pairing

        return Pairing(peer_app)
    except Exception:
        log.warning("Device pairing unavailable.")
        return None
