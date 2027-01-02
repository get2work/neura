"""Trusted dashboard device controls and a separate, opt-in loopback peer endpoint.

Publish ONLY POST /ui/local-peer through a private, TLS-terminating VPN reverse proxy.
Rewrite Host to the loopback listener, strip forwarding headers and do not log bodies
or X-QP-Local-Peer. Set NEURA_LOCAL_PEER_TOKEN and explicitly grant comma-separated
NEURA_LOCAL_PEER_ALLOW scopes (management,inference,automatic); token alone is read-only.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse

from ..errors import QwenError
from ..identity import env
from ..local import devices
from ..mcp.http import _local_request
from ..providers.errors import ProviderError
from ..settings import get_settings
from . import eventlog
from .local_api import _add_verification, _direct_dashboard
from .provider_api import _trusted

_HEADERS = {"host", "accept", "accept-encoding", "content-type", "content-length", "connection", "user-agent",
            "transfer-encoding", devices.PEER_HEADER.lower()}


def _permissions(request: Request) -> set[str]:
    secret = env("QWEN_PROXY_LOCAL_PEER_TOKEN") or ""
    supplied = request.headers.getlist(devices.PEER_HEADER)
    if (not _local_request(request.scope, get_settings().port) or request.scope["query_string"]
            or set(request.headers) - _HEADERS or not devices.valid_token(secret) or len(supplied) != 1
            or not hmac.compare_digest(secret.encode(), supplied[0].encode())):
        raise devices.forbidden()
    scopes = set(filter(None, (env("QWEN_PROXY_LOCAL_PEER_ALLOW") or "").split(",")))
    if scopes - {"management", "inference", "automatic"}:
        raise devices.forbidden()
    return scopes


def _failure(status: int) -> JSONResponse:
    return JSONResponse({"error": {"code": "local_peer", "message": "Device request failed."}}, status_code=status)


def guard_peer_errors(app: FastAPI) -> None:
    # Internal controls re-enter the dashboard. Its normal error reporter logs exception text.
    report = app.exception_handlers[Exception]

    async def guarded(request: Request, exc: Exception) -> Response:
        if request.scope.get("local_peer"):
            return _failure(exc.http_status if isinstance(exc, QwenError) else 502)
        return await report(request, exc)

    for kind, handler in app.exception_handlers.items():
        if handler is report:
            app.add_exception_handler(kind, guarded)


def _scope(request: Request, method: str, path: str) -> dict:
    headers = [(b"host", request.headers["host"].encode()), (b"content-type", b"application/json")]
    return {"type": "http", "http_version": "1.1", "scheme": "http", "app": request.app, "local_peer": True,
            "method": method, "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
            "server": request.scope["server"], "client": request.scope["client"], "headers": headers}


async def _execute(request: Request, action: dict, scopes: set[str], secret: str) -> Response:
    # Re-enter the actual dashboard handlers and all their guards with only the validated action.
    scope = _scope(request, action["method"], "/ui/api" + action["path"])
    scope["headers"].extend([(b"x-qp-token", request.app.state.ui.token.encode()),
                             (b"sec-fetch-site", b"same-origin")])
    body = json.dumps(action["body"], allow_nan=False).encode()
    status = 502
    result = bytearray()

    async def receive():
        nonlocal body
        if body is None:
            return await request.receive()
        content, body = body, None
        return {"type": "http.request", "body": content}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            result.extend(message.get("body", b""))

    await request.app(scope, receive, send)
    if status != 200:
        return _failure(status)
    data = devices.snapshot(json.loads(result))
    if request.scope.get("paired_peer") and "state" in data:
        _add_verification(data)
    if "management" not in scopes:
        data.pop("fallback", None)
    reply = JSONResponse(data, headers={"X-QP-Local-Allow": ",".join(sorted(scopes))})
    local = request.app.state.providers.local
    if any(key and key.encode() in reply.body for key in (local.api_key, secret, request.app.state.ui.token)):
        return _failure(502)
    return reply


class _Inference(Response):
    def __init__(self, request: Request, registry, body: dict, secret: str) -> None:
        super().__init__()
        self.scope = _scope(request, "POST", devices.PEER_PATH)
        self.private = (secret.encode(), request.app.state.ui.token.encode())
        self.registry = registry
        self.turn = body["inference"]
        self.expected = body.get("expected")

    async def __call__(self, scope, receive, send) -> None:
        clean = Request(self.scope, receive)
        # Off /v1 the request recorder is absent. Keep the registry slot through the last write,
        # including a cancelled SSE stream, without recording a second request.
        with ExitStack() as stack:
            token = eventlog._HOLDS.set(stack)
            stack.callback(eventlog._HOLDS.reset, token)
            # The device that asked counts the tokens.
            stack.callback(eventlog._CURRENT.reset, eventlog._CURRENT.set(None))
            local = self.registry.local
            if local.config.mode != "managed" or local.state != "ready" or self.turn["model"] != local.config.model_id:
                reply = _failure(503)
            elif self.expected is not None and self.expected != devices.snapshot({
                "model_id": local.config.model_id, "settings": asdict(local.config), "engine": local.engine,
                "version": local.version, "revision": getattr(local._worker, "revision", None),
                "effective": getattr(local._worker, "effective", {}), "accelerator": local._accelerator,
                "requested": getattr(local._worker, "requested", {}),
            }):
                reply = _failure(409)
            else:
                try:
                    reply = await self.registry.respond(clean, self.turn, text="prompt" in self.turn)
                except QwenError as exc:
                    reply = _failure(exc.http_status)
                except Exception:
                    reply = _failure(502)
            if any(key in getattr(reply, "body", b"") for key in self.private):
                reply = _failure(502)

            async def guarded(message):
                if any(key in message.get("body", b"") for key in self.private):
                    raise devices.forbidden()
                await send(message)

            await reply(clean.scope, receive, guarded)


async def dispatch(request: Request, body: dict, scopes: set[str], secret: str) -> Response:
    registry = _trusted(request)
    if body.keys() in ({"inference", "automatic"}, {"inference", "automatic", "expected"}):
        if ("inference" not in scopes or type(body["automatic"]) is not bool
                or body["automatic"] and "automatic" not in scopes):
            raise devices.forbidden()
        devices.check_completion(body["inference"])
        return _Inference(request, registry, body, secret)
    devices.check_control(body, management="management" in scopes)
    try:
        return await _execute(request, body, scopes, secret)
    except Exception:
        raise ProviderError("local_peer", "Device operation failed.", 502) from None


def add_device_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from . import nodes_api, pair_api
    from .app import _json_body

    pair_api.add_routes(router, writes)
    nodes_api.add_routes(router, writes)

    @router.get("/ui/api/local/devices")
    async def local_devices(request: Request) -> dict:
        _trusted(request)
        rows = await devices.overview()
        if not _direct_dashboard(request):
            for row in rows:
                if row.get("snapshot"):
                    row["snapshot"].pop("qwen_verification", None)
        return {"devices": rows}

    @router.post("/ui/api/local/device", dependencies=writes)
    async def local_device(request: Request) -> dict:
        _trusted(request)
        action = await _json_body(request)
        if "binding" in action and not isinstance(action["binding"], str):
            raise devices.forbidden()
        binding = action.pop("binding", None)
        result = await devices.manage(action.pop("device", None), action, binding=binding)
        if not _direct_dashboard(request):
            result.pop("qwen_verification", None)
        return result

    @router.post(devices.PEER_PATH, include_in_schema=False)
    async def local_peer(request: Request) -> Response:
        scopes = _permissions(request)
        return await dispatch(request, await _json_body(request), scopes, request.headers[devices.PEER_HEADER])
