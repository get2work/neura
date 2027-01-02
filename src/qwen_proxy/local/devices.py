"""Optional private peers. No discovery, redirects, implicit devices or fallback.

~/.qwen-proxy/local-devices.json: {"devices": [{"id": "studio", "name": "Studio",
"endpoint": "https://10.0.0.2:8443", "sha256": "<64 hex digits of the leaf certificate>",
"token_env": "NEURA_LOCAL_DEVICE_STUDIO", "allow_management": true,
"allow_inference": true, "allow_automatic": false}]}. Generate a separate secrets.token_hex(32)
per destination. Administrator-provisioned peers and outbound pairings share one roster.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import astuple, dataclass, field, fields
from typing import Any

import aiohttp
from fastapi import Response
from fastapi.responses import JSONResponse

from ..identity import env
from ..providers.errors import ProviderError
from ..server import eventlog
from ..settings import config_dir
from ..tools import _DIRECT_DECODER
from ..wireguard import _PRIVATE
from . import transport
from .adapter import _Stream
from .config import Config
from .pair_store import _FLAGS
from .service import OPTIMIZE_OPTIONS, valid_benchmark_target, valid_config_stamp
from .stream import events

PEER_PATH = "/ui/local-peer"
PEER_HEADER = "X-QP-Local-Peer"
_MAX_DEVICES = 32
_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_SETTINGS = {f.name for f in fields(Config)} - {"url"}
_SELECTION = ("runtime_id", "weights_id")
_ACTIONS = {
    "/local": {"settings", "confirm", "config_stamp"}, "/local/plan": {"settings"},
    "/local/fallback": {"confirm", "engine", "accelerator", "repo", "offer"},
    "/local/detect": set(), "/local/stop": set(),
    "/local/benchmark": {"confirm", "objective", "extended", "config_stamp", *OPTIMIZE_OPTIONS},
    "/local/benchmark/cancel": set(), "/local/benchmark/apply": {"confirm", "id", "config_stamp"},
    **{"/local/" + name: {"confirm", "config_stamp"} for name in ("start", "update", "restart", "restore", "download")},
}
_COMPLETION = {"model", "provider", "messages", "prompt", "stream", "stream_options", "n", "temperature",
               "top_p", "presence_penalty", "frequency_penalty", "stop", "max_tokens", "max_completion_tokens",
               "tools", "tool_choice", "parallel_tool_calls", "response_format"}


@dataclass(frozen=True)
class _Device:
    id: str
    name: str
    endpoint: str
    pin: bytes
    token_env: str
    token: str = field(repr=False)
    allow_inference: bool = False
    allow_management: bool = False
    allow_automatic: bool = False

    @property
    def paired(self) -> bool:
        return not self.token_env

    def public_binding(self) -> str:
        # Consent covers the destination and grants, never the credential or its name.
        values = (self.id, self.name, self.endpoint, self.pin.hex(), *(getattr(self, key) for key in _FLAGS))
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()

    def binding(self) -> bytes:
        return hashlib.sha256(repr(astuple(self)).encode()).digest()


class _Status(dict):
    # Unlike the public dict field, the credential-sensitive attribute stays in process.
    __slots__ = ("binding",)

    def __init__(self, device: _Device, **values) -> None:
        super().__init__(**values)
        self.binding = device.binding()


def valid_token(value: str) -> bool:
    # Random generation is a provisioning requirement. Reject short values and common placeholders.
    return bool(re.fullmatch(r"(?:[a-f0-9]{2}){32,64}", value) and len(set(bytes.fromhex(value))) >= 20)


def _device(row: dict, *, paired: bool = False) -> _Device:
    extra = {"token", "mcp"} if paired else {"token_env"}
    if not isinstance(row, dict) or row.keys() - {"id", "name", "endpoint", "sha256", *extra, *_FLAGS}:
        raise ValueError
    key, name = row["id"], row["name"]
    if (not re.fullmatch(_SLUG, key) or len(key) > 64 or key in ("local", "auto", "self", "here")
            or not isinstance(name, str) or not 1 <= len(name) <= 80 or name.strip() != name or not name.isprintable()):
        raise ValueError
    match = re.fullmatch(r"https://([0-9.]+):([1-9][0-9]{0,4})", row["endpoint"])
    if not match or int(match[2]) > 65535 or not any(ipaddress.IPv4Address(match[1]) in net for net in _PRIVATE):
        raise ValueError
    if not re.fullmatch(r"[0-9a-fA-F]{64}", row["sha256"]):
        raise ValueError
    if paired:
        token = row["token"]
    else:
        variable = re.fullmatch(r"(?:NEURA|QWEN_PROXY)_(LOCAL_DEVICE_[A-Z0-9_]{1,64})", row["token_env"])
        if not variable:
            raise ValueError
        token = env("QWEN_PROXY_" + variable[1]) or ""
    if not valid_token(token):
        raise ValueError
    flags = {key: row.get(key, False) for key in _FLAGS}
    if any(type(flag) is not bool for flag in flags.values()):
        raise ValueError
    return _Device(key, name, row["endpoint"], bytes.fromhex(row["sha256"]), row.get("token_env", ""), token, **flags)


def _manual() -> list[dict]:
    try:
        text = (config_dir() / "local-devices.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    data = _DIRECT_DECODER.decode(text)
    if not isinstance(data, dict) or data.keys() != {"devices"} or not isinstance(data["devices"], list):
        raise ValueError
    return data["devices"]


def _check_roster(devices: list[_Device], inbound: set[str]) -> None:
    if len(devices) > _MAX_DEVICES:
        raise ValueError
    for attr in ("id", "endpoint"):
        if len({getattr(device, attr) for device in devices}) != len(devices):
            raise ValueError
    tokens = {device.token for device in devices}
    listener = env("QWEN_PROXY_LOCAL_PEER_TOKEN") or ""
    if (len(tokens) != len(devices) or listener in tokens
            or any(hashlib.sha256(token.encode()).hexdigest() in inbound for token in tokens)):
        raise ValueError
    if valid_token(listener):
        tokens.add(listener)
    if any(token in row.name or token in row.id for token in tokens for row in devices):
        raise ValueError


def _read_roster() -> tuple[list[_Device], set[str]]:
    from . import pair_store

    try:
        manual = _manual()
        data = pair_store.read()
        paired = data["outbound"]
        inbound = {row["digest"] for row in data["inbound"]}
        if not isinstance(paired, list) or len(manual) + len(paired) > _MAX_DEVICES:
            raise ValueError
        devices = [_device(row) for row in manual]
        devices.extend(_device(row, paired=True) for row in paired)
        _check_roster(devices, inbound)
        return devices, inbound
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise ProviderError("local_devices", "Check local-devices.json, pairings and the device environment.", 503) from None


def _roster() -> list[_Device]:
    return _read_roster()[0]


def validate_join(endpoint: str, pin: str) -> None:
    """Reject known roster conflicts before spending the one-use code."""
    devices = _roster()
    for device in devices:
        if device.paired and (device.endpoint == endpoint or device.pin.hex() == pin):
            raise ProviderError("local_pairing", "This device is already paired. Forget it before pairing again.", 409)
        if device.endpoint == endpoint:
            raise ProviderError("local_devices", "This address is already in local-devices.json.", 409)
    if len(devices) >= _MAX_DEVICES:
        raise ProviderError("local_devices", "Remove an existing device before adding another.", 409)


def validate_add(row: dict) -> None:
    """Check an outbound pairing against both sources before persisting it."""
    devices, inbound = _read_roster()
    try:
        _check_roster([*devices, _device(row, paired=True)], inbound)
    except (ValueError, KeyError, TypeError):
        raise ProviderError("local_devices", "Invalid or conflicting device, or roster full.", 409) from None


def _select(device_id: str) -> _Device:
    for device in _roster():
        if device.id == device_id:
            return device
    raise ProviderError("local_device", "Unknown local device.", 404)


def forbidden() -> ProviderError:
    return ProviderError("forbidden", "This device operation is not permitted.", 403)


def check_control(action: dict, *, management: bool) -> None:
    if action.keys() != {"method", "path", "body"} or not isinstance(action["body"], dict):
        raise forbidden()
    path, body = action["path"], action["body"]
    if action["method"] == "GET" and path == "/local" and not body:
        return
    if (not management or action["method"] != "POST" or not isinstance(path, str)
            or path not in _ACTIONS or body.keys() - _ACTIONS[path]
            or "config_stamp" in body and not valid_config_stamp(body["config_stamp"])):
        raise forbidden()
    if path == "/local/benchmark":
        stamped = body.get("objective") in ("optimize", "mcp")
        if not valid_benchmark_target(body) or stamped and (body.get("confirm") is not True or "config_stamp" not in body):
            raise forbidden()
    if path in ("/local", "/local/plan"):
        settings = body.get("settings")
        if (not isinstance(settings, dict) or settings.keys() - _SETTINGS
                or settings.get("mode") not in ("managed", "off")
                or any(settings.get(key, "") != "" for key in _SELECTION)):
            raise forbidden()


def check_completion(body: dict) -> None:
    model = body.get("model") if isinstance(body, dict) else None
    if (not isinstance(model, str) or len(model) > 70 or not re.fullmatch(r"local/[a-z0-9]+(?:[-.][a-z0-9]+)*", model)
            or body.keys() - _COMPLETION or body.get("provider", "local") != "local"
            or ("prompt" in body) == ("messages" in body) or type(body.get("stream", False)) is not bool):
        raise forbidden()


def _failed(status: int = 502) -> ProviderError:
    status = status if status in (400, 403, 404, 409, 413, 422, 429, 503, 504) else 502
    return ProviderError("local_peer", "The device did not complete this request.", status, uncertain=True)


@asynccontextmanager
async def _request(device: _Device, payload: dict, *, timeout: int, stream: bool = False) -> AsyncIterator:
    accept = "text/event-stream" if stream else "application/json"
    headers = {PEER_HEADER: device.token, "Accept": accept, "Accept-Encoding": "identity",
               "Content-Type": "application/json"}
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        if len(data) > transport._MAX_REQUEST:
            raise _failed(413)
        limits = aiohttp.ClientTimeout(total=timeout, connect=5)
        async with aiohttp.ClientSession(timeout=limits, trust_env=False, auto_decompress=False,
                                         cookie_jar=aiohttp.DummyCookieJar()) as http:
            async with http.post(device.endpoint + PEER_PATH, data=data, headers=headers,
                                 ssl=aiohttp.Fingerprint(device.pin), allow_redirects=False) as response:
                if response.status != 200:
                    raise _failed(response.status)
                if response.content_type != accept or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise ValueError
                yield response
    except asyncio.TimeoutError:
        raise _failed(504) from None
    except (aiohttp.ClientError, OSError, ValueError, TypeError, RecursionError):
        raise _failed() from None


def snapshot(data: dict) -> dict:
    # Only dashboard model data. Never relay raw worker events, diagnostics or connection details.
    allowed = {"settings", "presets", "hardware", "plan", "verified", "error_code", "accelerator", "fallback",
               "state", "engine", "model_id", "version", "active", "samples", "benchmark", "queued", "inventory",
               "telemetry", "profiles", "can_restore", "effective", "requested", "revision"}
    redacted = {"api_key", "key", "secret", "token", "token_env", "logs", "log", "events", "error", "message",
                "url", "endpoint", "path", "headers", "authorization", "stderr", "stdout", "raw", "prompt_text",
                "stamp", "config_stamp", "removable", "can_remove", "qwen_verification", "model_progress"}

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items() if k.lower() not in redacted}
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item

    value = clean({k: v for k, v in data.items() if k in allowed})
    progress = data.get("model_progress")
    if value.get("state") == "starting" and isinstance(progress, dict):
        stage = progress.get("stage")
        if stage in ("checking", "loading", "testing"):
            value["model_progress"] = {"stage": stage}
        elif stage in ("downloading", "verifying"):
            done, total = progress.get("done_bytes"), progress.get("total_bytes")
            if type(done) is int and type(total) is int and 0 < total < 2**53 and 0 <= done <= total:
                value["model_progress"] = {"stage": stage, "done_bytes": done, "total_bytes": total}
    if "config_stamp" in data:
        if not valid_config_stamp(data["config_stamp"]):
            raise ValueError
        value["config_stamp"] = data["config_stamp"]
    if isinstance(value.get("settings"), dict):
        value["settings"] = {k: v for k, v in value["settings"].items() if k in _SETTINGS}
    return value


async def _control(device: _Device, action: dict) -> tuple[dict, dict]:
    check_control(action, management=device.allow_management)
    body = action["body"]
    if "settings" in body and "config_stamp" not in body:
        # Pre-inventory peers reject even blank selection fields. Nonempty IDs were rejected above.
        settings = {k: v for k, v in body["settings"].items() if k not in _SELECTION}
        action = {**action, "body": {**body, "settings": settings}}
    async with _request(device, action, timeout=3 if action["method"] == "GET" else 120) as response:
        data = await transport._json(response, transport._MAX_BODY, device.token)
        if not isinstance(data.get("hardware"), dict) or action["path"] != "/local/plan" and not data.get("state"):
            raise ValueError
        scopes = response.headers.get("X-QP-Local-Allow", "").split(",")
        flags = {key: getattr(device, key) and key.removeprefix("allow_") in scopes for key in _FLAGS}
        result = snapshot(data)
        if device.paired and action["path"] != "/local/plan" and type(data.get("qwen_verification")) is bool:
            result["qwen_verification"] = data["qwen_verification"]
        if not flags["allow_management"]:
            result.pop("fallback", None)
        return result, flags


def stale() -> ProviderError:
    return ProviderError("local_stale", "The local device changed. Refresh devices and confirm the selection.", 409)


async def manage(device_id: str, action: dict, *, binding: str | None = None) -> dict:
    device = await asyncio.to_thread(_select, device_id)
    if binding is not None and binding != device.public_binding():
        raise stale()
    if not device.allow_management:
        raise forbidden()
    if device.paired:
        check_control(action, management=True)
        current = await _status(device)
        if not current["online"]:
            raise _failed(503)
        if not current["allow_management"] or await asyncio.to_thread(_select, device_id) != device:
            raise forbidden()
        if action["method"] == "GET":
            return current["snapshot"]
    result, _ = await _control(device, action)
    return result


async def _status(device: _Device) -> dict:
    row = {"id": device.id, "name": device.name, "address": device.endpoint, "binding": device.public_binding(),
           **{key: not device.paired and getattr(device, key) for key in _FLAGS}}
    if device.paired:
        # Paired flags are ceilings only. No live peer response means no grants.
        row["paired"] = True
    start = time.monotonic()
    try:
        result, flags = await _control(device, {"method": "GET", "path": "/local", "body": {}})
    except ProviderError:
        return dict(row, online=False, latency_ms=None, snapshot=None, error="Device unavailable.")
    row.update(flags)
    return _Status(device, **row, online=True, latency_ms=round((time.monotonic() - start) * 1000),
                   snapshot=result, error="")


async def overview(*, bindings: dict[str, str] | None = None) -> list[dict]:
    roster = await asyncio.to_thread(_roster)
    if bindings is not None:
        roster = [device for device in roster if device.id in bindings]
        if {device.id: device.public_binding() for device in roster} != bindings:
            raise stale()
    return list(await asyncio.gather(*(_status(device) for device in roster)))


def _answer(data: dict, model: str, *, stream: bool) -> bool:
    if (data.get("model") != model or data.keys() - {"id", "model", "created", "object", "choices", "usage"}
            or not isinstance(data.get("choices"), list) or len(data["choices"]) != 1):
        raise ValueError
    choice = data["choices"][0]
    if not isinstance(choice, dict) or choice.keys() - {"index", "finish_reason", "delta", "message", "text", "logprobs"}:
        raise ValueError
    reason = choice.get("finish_reason")
    if reason not in ("length", "stop", "tool_calls", None) or not stream and not reason:
        raise ValueError
    if "text" in choice:
        if not isinstance(choice["text"], str) or "message" in choice or "delta" in choice:
            raise ValueError
    else:
        part = choice.get("delta" if stream else "message")
        if (not isinstance(part, dict) or ("message" if stream else "delta") in choice
                or part.keys() - {"role", "content", "reasoning_content", "tool_calls"}):
            raise ValueError
    return reason is not None


async def _frames(response, device: _Device, model: str, used: dict) -> AsyncIterator[str]:
    """``used`` gets the usage that the device reports."""
    finished = False
    try:
        async for raw in events(response.content):
            if raw == b"[DONE]" and finished:
                break
            data = transport._decode(raw, device.token)
            if finished:
                if data.get("choices") != [] or data.get("model") != model or not isinstance(data.get("usage"), dict):
                    raise ValueError
                data = {k: data[k] for k in ("id", "object", "created", "model", "usage", "choices") if k in data}
                used.update(data["usage"])
            else:
                finished = _answer(data, model, stream=True)
            yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        else:
            raise ValueError
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, TypeError, RecursionError):
        yield 'data: {"error":{"code":"local_peer","type":"server_error","message":"Device stream interrupted."}}\n\n'
    yield "data: [DONE]\n\n"


class _PeerStream(_Stream):
    # The connection is already open, even if the client leaves before the first frame.
    stack: AsyncExitStack

    async def __call__(self, scope, receive, send) -> None:
        async with self.stack:
            await super().__call__(scope, receive, send)


def _identity(data: dict) -> dict:
    keys = ("model_id", "settings", "engine", "accelerator", "version", "revision", "effective", "requested")
    if any(key not in data for key in keys):
        raise _failed(409)
    return {key: data[key] for key in keys}


async def infer(device_id: str, body: dict, *, automatic: bool = False, expected: dict | None = None) -> Response:
    check_completion(body)
    device = await asyncio.to_thread(_select, device_id)
    if not device.allow_inference or type(automatic) is not bool or automatic and not device.allow_automatic:
        raise forbidden()
    if expected is not None and (not isinstance(expected, _Status) or expected.binding != device.binding()
                                 or expected.get("binding") != device.public_binding()
                                 or expected.get("id") != device.id or expected.get("address") != device.endpoint
                                 or expected.get("allow_inference") is not True
                                 or automatic and expected.get("allow_automatic") is not True):
        raise forbidden()
    # Recheck the destination without sending the prompt. Recheck the roster after that await.
    current = await _status(device)
    if not current["online"]:
        raise _failed(503)
    if (not current["allow_inference"] or automatic and not current["allow_automatic"]
            or await asyncio.to_thread(_select, device_id) != device):
        raise forbidden()
    data = current["snapshot"]
    identity = _identity(data)
    if (data.get("model_id") != body["model"] or data.get("verified") is not True or data.get("state") != "ready"
            or not isinstance(data.get("settings"), dict) or data["settings"].get("mode") != "managed"
            or not isinstance(data.get("revision"), str) or not re.fullmatch("[a-f0-9]{40}", data["revision"])
            or expected is not None and identity != _identity(expected["snapshot"])):
        raise _failed(409)
    payload = {"inference": body, "automatic": automatic, "expected": identity}
    stream = body.get("stream", False)
    try:
        async with AsyncExitStack() as stack:
            remote = await stack.enter_async_context(_request(device, payload, timeout=86400, stream=stream))
            if not stream:
                result = await transport._json(remote, transport._MAX_BODY, device.token)
                _answer(result, body["model"], stream=False)
                eventlog.note_use(result.get("usage"))
                return JSONResponse(result)
            used: dict = {}
            result = _PeerStream(_frames(remote, device, body["model"], used), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            result.stack = stack.pop_all()
            eventlog.note_use(used)
            return result
    except BaseException as exc:
        if getattr(exc, "http_status", 502) in (502, 504):  # with any other status the device refused it
            eventlog.note_use(None)
        raise
