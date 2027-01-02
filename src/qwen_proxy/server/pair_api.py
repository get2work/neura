"""Loopback-only pairing controls and the separate, restricted TLS application."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive, Scope, Send

from ..errors import InvalidRequest, QwenError, UnsupportedMediaType, classify
from ..local import devices, transport
from ..local.pair_store import _FLAGS
from ..mcp.sharing import PREVIEW_ERRORS
from ..nodes import wire
from ..providers.errors import ProviderError
from ..settings import get_settings
from ..tools import _DIRECT_DECODER, _valid_strings
from . import device_api, mcp_transfer, node_peer, paired_mcp, paired_qwen
from .dashboard import Forbidden
from .local_api import _direct_dashboard

log = logging.getLogger("qwen_proxy.server")
_PATH = "/ui/api/local/pairing"
_SMALL = 8192
_ACTIONS = {
    "invite": ("name", "address", "grants"), "cancel": (), "join": ("code", "name"),
    "permissions": ("id", "grants", "expected"), "revoke": ("id",), "forget": ("id",),
}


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
    if len(data) > _SMALL:
        return await asyncio.to_thread(_decode, data, length)
    return _decode(data, length)


def _decode(data: bytearray, length: str | None) -> dict:
    try:
        body = _DIRECT_DECODER.decode(data.decode("utf-8"))
        if (length is None or int(length) == len(data)) and isinstance(body, dict) and _valid_strings(body):
            if ("qwen" in body and len(data) > paired_qwen.MAX_BODY
                    or "mcp" in body and len(data) > paired_mcp.MAX_BODY
                    or "mcp_copy" in body and len(data) > mcp_transfer.MAX_BODY
                    or "node" in body and len(data) > wire.MAX_REQUEST):
                raise ProviderError("too_large", "Request too large.", 413)
            return body
    except (ValueError, RecursionError):
        pass
    raise InvalidRequest("Send a JSON object.")


def _arguments(body: dict, fields: tuple[str, ...]) -> list:
    if body.keys() != set(fields):
        raise InvalidRequest("Invalid pairing fields.")
    for key, value in body.items():
        if key in ("grants", "expected"):
            if (not isinstance(value, dict) or value.keys() != set(_FLAGS)
                    or not all(type(flag) is bool for flag in value.values())):
                raise InvalidRequest("Specify all three permissions as booleans.")
        elif not isinstance(value, str) or key != "address" and not value.strip():
            raise InvalidRequest("Expected nonempty text for pairing.")
    return [body[key] for key in fields]


async def _while_connected(request: Request, work) -> dict:
    # Stop also cancels a preflight that hasn't sent the prompt yet.
    sending = asyncio.create_task(work)
    leaving = asyncio.create_task(request.receive())
    try:
        await asyncio.wait({sending, leaving}, return_when=asyncio.FIRST_COMPLETED)
        if not sending.done() and leaving.result().get("type") == "http.disconnect":
            raise ClientDisconnect
        return await sending
    finally:
        sending.cancel()
        leaving.cancel()
        await asyncio.gather(sending, leaving, return_exceptions=True)


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from . import link_api

    link_api.add_routes(router, writes)

    def endpoint(action: str):
        async def pairing(request: Request) -> Response:
            if not _direct_dashboard(request):
                raise Forbidden("Pair devices only on this computer.")
            try:
                args = [] if action == "status" else _arguments(await _body(request, _SMALL), _ACTIONS[action])
                try:
                    result = await getattr(request.app.state.pairing, action)(*args)
                finally:
                    if action == "revoke":  # also when the page left meanwhile: the write goes on
                        node_peer.revoked(request.app, args[0])
                if action == "revoke":
                    link_api.revoked(request.app, args[0])
                return JSONResponse(result)
            except (ProviderError, InvalidRequest, UnsupportedMediaType):
                raise
            except Exception:
                raise ProviderError("pairing", "Device pairing unavailable.", 503) from None
        return pairing

    def qwen_endpoint(action: str):
        async def paired(request: Request) -> Response:
            if not _direct_dashboard(request):
                raise Forbidden("Use paired Qwen only on this computer.")
            try:
                body = None
                if action != "status":
                    limit = paired_qwen.MAX_BODY if action == "chat" else _SMALL
                    body = await asyncio.wait_for(_body(request, limit), 15)
                work = paired_qwen.dashboard(request.app, action, body)
                if action == "chat":
                    return JSONResponse(await _while_connected(request, work))
                return JSONResponse(await work)
            except QwenError as exc:
                status = exc.http_status
            except asyncio.TimeoutError:
                status = 504
            except Exception:
                status = 503
            raise ProviderError("paired_qwen", "Paired Qwen request failed. Refresh and check sharing.", status) from None
        return paired

    def mcp_endpoint(action: str):
        async def paired(request: Request) -> Response:
            if not _direct_dashboard(request):
                raise Forbidden("Use paired tools only on this computer.")
            code = "paired_mcp"
            message = "Paired tools request failed. Refresh and check sharing."
            try:
                body = None
                if action != "status":
                    limit = _SMALL if action == "preview" else paired_mcp.MAX_BODY
                    body = await asyncio.wait_for(_body(request, limit), 15)
                work = paired_mcp.dashboard(request, action, body)
                if action in ("preview", "run"):
                    return JSONResponse(await _while_connected(request, work))
                return JSONResponse(await work)
            except QwenError as exc:
                status = exc.http_status
                if type(status) is not int or not 400 <= status <= 599:
                    status = 503
                if (action == "preview" and status == 409 and isinstance(exc, ProviderError)
                        and type(exc.code) is str and exc.code in PREVIEW_ERRORS):
                    code, message = exc.code, PREVIEW_ERRORS[exc.code]
            except asyncio.TimeoutError:
                status = 504
            except Exception:
                status = 503
            raise ProviderError(code, message, status) from None
        return paired

    copies = mcp_transfer.Copies()

    def copy_endpoint(action: str):
        async def transfer(request: Request) -> Response:
            if not _direct_dashboard(request):
                raise Forbidden("Copy MCP servers only on this computer.")
            try:
                body = None
                if action != "status":
                    limit = mcp_transfer.MAX_BODY if action == "accept" else _SMALL
                    body = await asyncio.wait_for(_body(request, limit), 15)
                work = copies.dashboard(request, action, body)
                if body is not None:
                    return JSONResponse(await _while_connected(request, work))
                return JSONResponse(await work)
            except mcp_transfer.CopyIssue as exc:
                return JSONResponse(classify(exc).body(), status_code=exc.http_status)
            except QwenError as exc:
                status = exc.http_status
                if type(status) is not int or not 400 <= status <= 599:
                    status = 503
            except asyncio.TimeoutError:
                status = 504
            except Exception:
                status = 503
            if status == 400:
                message = "Check the MCP server name, transport, paths and credentials."
            else:
                message = "MCP copy failed. Refresh and review the copy. If missing, ask the sender to share again."
            error = ProviderError("mcp_copy", message, status)
            return JSONResponse(classify(error).body(), status_code=status)
        return transfer

    path = "/ui/api/mcp-transfer"
    router.get(path, name="mcp_transfer_status")(copy_endpoint("status"))
    for action in ("preview", "send", "dismiss", "accept"):
        router.post(f"{path}/{action}", name="mcp_transfer_" + action, dependencies=writes)(copy_endpoint(action))

    path = "/ui/api/paired-mcp"
    router.get(path, name="paired_mcp_status")(mcp_endpoint("status"))
    for action in ("preview", "share", "run"):
        router.post(f"{path}/{action}", name="paired_mcp_" + action, dependencies=writes)(mcp_endpoint(action))

    path = "/ui/api/paired-qwen"
    router.get(path, name="paired_qwen_status")(qwen_endpoint("status"))
    for action in ("share", "chat"):
        router.post(f"{path}/{action}", name="paired_qwen_" + action, dependencies=writes)(qwen_endpoint(action))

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


def _known_path(scope: Scope, paths: Sequence[str]) -> bool:
    return (scope["method"] == "POST" and scope["path"] in paths and scope.get("raw_path") == scope["path"].encode()
            and not scope.get("root_path") and not scope["query_string"])


def _check_headers(request: Request) -> None:
    scope, headers = request.scope, request.headers
    if (not get_settings().ui or scope["scheme"] != "https" or not headers.get("host")
            or len(set(headers)) != len(headers) or set(headers) - device_api._HEADERS
            or "," in headers["host"] or headers.get("connection", "close").lower() not in ("close", "keep-alive")):
        raise devices.forbidden()


async def _peer(app: FastAPI, request: Request) -> Response:
    path, headers = request.scope["path"], request.headers
    if not _known_path(request.scope, ("/pair", devices.PEER_PATH)):
        return device_api._failure(404)
    _check_headers(request)
    pairing = app.state.pairing
    if path == "/pair":
        if devices.PEER_HEADER in headers:
            raise devices.forbidden()
        return JSONResponse(await pairing.redeem(await _body(request, _SMALL)))

    token = headers.get(devices.PEER_HEADER, "")
    scopes = await asyncio.to_thread(_authorize, pairing, token)
    body = await _body(request, transport._MAX_REQUEST)
    # A slow upload must not outlive a revocation or gain new permissions.
    scopes &= await asyncio.to_thread(_authorize, pairing, token)
    if "node" in body:  # what it may do is granted apart from the scopes
        return await node_peer.peer(app, token, body)
    if "mcp_copy" in body:
        with paired_mcp.turn(app.state):
            work = app.state.tool_bridge.transfers.peer(token, body)
            result = await _while_connected(request, work)
            await asyncio.to_thread(_authorize, pairing, token)
            return JSONResponse(result)
    if "mcp" in body:
        work = app.state.tool_bridge.peer(token, body)
        return JSONResponse(await _while_connected(request, work))
    if "qwen" in body:
        work = paired_qwen.peer(app, token, body)
        if body["qwen"] == "chat":
            return JSONResponse(await _while_connected(request, work))
        return JSONResponse(await work)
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


def private_app(handle: Callable[[Request], Awaitable[Response]]) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
    """What a private listener serves: an error is a status and nothing else."""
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
            reply = await handle(Request(scope, receive))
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

    return peer_app


def create_pairing(app: FastAPI):
    try:
        from ..local.pairing import Pairing

        return Pairing(private_app(lambda request: _peer(app, request)))
    except Exception:
        log.warning("Device pairing unavailable.")
        return None
