"""Trusted dashboard controls for local inference. Discovery is an explicit POST."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Request

from ..errors import InvalidRequest
from ..local import profiles
from ..local.config import Config
from ..local.service import OPTIMIZE_OPTIONS, LocalService, valid_benchmark_target, valid_config_stamp
from ..mcp.http import _direct, _local_request
from ..settings import get_settings
from .provider_api import _trusted


def _here(request: Request) -> bool:
    from ..local.devices import PEER_HEADER

    return (not request.scope.get("local_peer") and PEER_HEADER not in request.headers
            and _local_request(request.scope, get_settings().port, typed=request.method == "GET"))


def _removal_host(request: Request) -> str:
    from .dashboard import Forbidden

    if not _here(request) or request.scope["query_string"]:
        raise Forbidden("Remove models only from the dashboard on this computer.")
    return request.headers["host"].lower()


def _identifier(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{32}", value):
        raise InvalidRequest("Send a valid inventory ID and, for removal, its preview offer.")
    return value


async def _body(request: Request, *fields: str) -> dict[str, Any]:
    from .app import _json_body

    body = await _json_body(request)
    if (body.keys() - set(fields) or not isinstance(body.get("confirm", False), bool)
            or "config_stamp" in body and not valid_config_stamp(body["config_stamp"])):
        raise InvalidRequest("Invalid local control options.")
    return body


def _direct_dashboard(request: Request) -> bool:
    return (_here(request) and not request.scope["query_string"] and len(request.headers.getlist("x-qp-token")) <= 1
            and not {"via", "x-forwarded", "proxy-authorization"}.intersection(request.headers))


def _add_verification(data: dict) -> None:
    from ..account_runtime import DEFAULT_WEB, RUNTIMES

    if get_settings().share_verification is not True:
        return
    complete = True
    for web in (DEFAULT_WEB, *RUNTIMES._web.values()):
        try:
            c = web.captcha
            # Pending starts before the decision to hand the challenge to a person.
            flags = c.pending, c._handed, c.solving, c.blocked
        except Exception:
            complete = False
            continue
        if not all(type(flag) is bool for flag in flags):
            complete = False
        elif flags == (True, True, False, False):
            data["qwen_verification"] = True
            return
    if complete:
        data["qwen_verification"] = False


async def _snapshot(request: Request, local: LocalService, **options: Any) -> dict[str, Any]:
    data = {**await local.snapshot(**options), "can_remove": _here(request)}
    data.pop("model_configs", None)
    if _direct_dashboard(request):
        _add_verification(data)
        config = getattr(local, "config", None)
        if (_direct(request.scope, get_settings().port) and isinstance(config, Config)
                and data.get("settings") == asdict(config) and valid_config_stamp(data.get("config_stamp"))):
            data["model_configs"] = await asyncio.to_thread(profiles.model_configs, config)
    return data


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from .device_api import add_device_routes

    add_device_routes(router, writes)

    @router.get("/ui/api/local")
    async def local_status(request: Request) -> dict[str, Any]:
        return await _snapshot(request, _trusted(request).local)

    @router.post("/ui/api/local", dependencies=writes)
    async def local_settings(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "settings", "confirm", "config_stamp")
        if not isinstance(body.get("settings"), dict):
            raise InvalidRequest("Send local settings as an object.")
        await local.change("save", settings=body["settings"], confirm=body.get("confirm", False),
                           remote=not _here(request), config_stamp=body.get("config_stamp"))
        return await _snapshot(request, local)

    @router.post("/ui/api/local/remove/preview", dependencies=writes)
    async def local_remove_preview(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        host = _removal_host(request)
        body = await _body(request, "id")
        return await local.preview_removal(_identifier(body, "id"), host)

    @router.post("/ui/api/local/remove", dependencies=writes)
    async def local_remove(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        host = _removal_host(request)
        body = await _body(request, "id", "offer", "confirm")
        await local.remove(_identifier(body, "id"), host, _identifier(body, "offer"), confirm=body.get("confirm", False))
        return await _snapshot(request, local)

    @router.post("/ui/api/local/plan", dependencies=writes)
    async def local_plan(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "settings")
        if not isinstance(body.get("settings"), dict):
            raise InvalidRequest("Send local settings as an object.")
        return await local.preview(body["settings"])

    @router.post("/ui/api/local/fallback", dependencies=writes)
    async def local_fallback(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        fields = ("engine", "accelerator", "repo", "offer")
        body = await _body(request, "confirm", *fields)
        confirm = body.pop("confirm", False)
        if not all(isinstance(body.get(key), str) and body[key] for key in fields):
            raise InvalidRequest("Send the proposed engine, accelerator, repository and offer ID.")
        await local.change("fallback", confirm=confirm, fallback=body, remote=not _here(request))
        return await _snapshot(request, local)

    @router.post("/ui/api/local/check", dependencies=writes)
    async def local_check(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "url")
        if "url" in body and not isinstance(body["url"], str):
            raise InvalidRequest("Send the address of the local server as text.")
        return await _snapshot(request, local, models=await local.check(body.get("url")))

    async def control(request: Request, action: str) -> dict[str, Any]:
        local: LocalService = _trusted(request).local
        body = await _body(request) if action == "stop" else await _body(request, "confirm", "config_stamp")
        await local.change(action, confirm=body.get("confirm", False), remote=not _here(request),
                           config_stamp=body.get("config_stamp"))
        return await _snapshot(request, local)

    @router.post("/ui/api/local/start", dependencies=writes)
    async def local_start(request: Request) -> dict[str, Any]:
        return await control(request, "start")

    @router.post("/ui/api/local/stop", dependencies=writes)
    async def local_stop(request: Request) -> dict[str, Any]:
        return await control(request, "stop")

    @router.post("/ui/api/local/update", dependencies=writes)
    async def local_update(request: Request) -> dict[str, Any]:
        return await control(request, "update")

    @router.post("/ui/api/local/detect", dependencies=writes)
    async def local_detect(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        await _body(request)
        return await _snapshot(request, local, refresh=True)

    @router.post("/ui/api/local/restart", dependencies=writes)
    async def local_restart(request: Request) -> dict[str, Any]:
        return await control(request, "restart")

    @router.post("/ui/api/local/restore", dependencies=writes)
    async def local_restore(request: Request) -> dict[str, Any]:
        return await control(request, "restore")

    @router.post("/ui/api/local/download", dependencies=writes)
    async def local_download(request: Request) -> dict[str, Any]:
        return await control(request, "download")

    @router.post("/ui/api/local/benchmark", dependencies=writes)
    async def local_benchmark(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "confirm", "objective", "extended", "config_stamp", *OPTIMIZE_OPTIONS)
        if not isinstance(body.get("objective"), str) or not isinstance(body.get("extended"), bool):
            raise InvalidRequest("Send a benchmark objective and an extended flag.")
        if not valid_benchmark_target(body):
            raise InvalidRequest("MCP requires a non-extended test. Only extended optimization accepts a target "
                                 "(512–1048576 tokens), a smaller quick context (32768 or 65536), up to three "
                                 "distinct inventory IDs and boolean find_fit, resume or tune_kv options.")
        await local.change("benchmark", settings=body, confirm=body.get("confirm", False),
                           remote=not _here(request), config_stamp=body.get("config_stamp"))
        return await _snapshot(request, local)

    @router.post("/ui/api/local/benchmark/cancel", dependencies=writes)
    async def local_benchmark_cancel(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        await _body(request)
        await local.change("cancel")
        return await _snapshot(request, local)

    @router.post("/ui/api/local/benchmark/draft", dependencies=writes)
    async def local_benchmark_draft(request: Request) -> dict[str, Any]:
        from ..local import trial_draft
        from .dashboard import Forbidden

        local = _trusted(request).local
        if not _direct_dashboard(request) or not _direct(request.scope, get_settings().port):
            raise Forbidden("Load benchmark settings on the computer that ran the test.")
        body = await _body(request, "id", "config_stamp")
        if not valid_config_stamp(body.get("id")) or "config_stamp" not in body:
            raise InvalidRequest("Send the benchmark result ID and current settings stamp.")
        settings = await trial_draft.load(local, body["id"], body["config_stamp"])
        return {**body, "settings": settings}

    @router.post("/ui/api/local/benchmark/apply", dependencies=writes)
    async def local_benchmark_apply(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "confirm", "id", "config_stamp")
        if not isinstance(body.get("id"), str) or not body["id"]:
            raise InvalidRequest("Send the benchmark recommendation ID.")
        await local.change("apply", settings=body, confirm=body.get("confirm", False),
                           remote=not _here(request), config_stamp=body.get("config_stamp"))
        return await _snapshot(request, local)
