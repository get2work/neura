"""Trusted dashboard controls for local inference. Discovery is an explicit POST."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, Request

from ..errors import InvalidRequest
from ..local.service import LocalService
from .provider_api import _trusted


async def _body(request: Request, *fields: str) -> dict[str, Any]:
    from .app import _json_body

    body = await _json_body(request)
    if body.keys() - set(fields) or not isinstance(body.get("confirm", False), bool):
        raise InvalidRequest("Invalid local control options.")
    return body


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    from .device_api import add_device_routes

    add_device_routes(router, writes)

    @router.get("/ui/api/local")
    async def local_status(request: Request) -> dict[str, Any]:
        return await _trusted(request).local.snapshot()

    @router.post("/ui/api/local", dependencies=writes)
    async def local_settings(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "settings", "confirm")
        if not isinstance(body.get("settings"), dict):
            raise InvalidRequest("Send local settings as an object.")
        await local.change("save", settings=body["settings"], confirm=body.get("confirm", False))
        return await local.snapshot()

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
        await local.change("fallback", confirm=confirm, fallback=body)
        return await local.snapshot()

    @router.post("/ui/api/local/check", dependencies=writes)
    async def local_check(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "url")
        if "url" in body and not isinstance(body["url"], str):
            raise InvalidRequest("Send the address of the local server as text.")
        return await local.snapshot(models=await local.check(body.get("url")))

    async def control(request: Request, action: str) -> dict[str, Any]:
        local: LocalService = _trusted(request).local
        body = await _body(request) if action == "stop" else await _body(request, "confirm")
        await local.change(action, confirm=body.get("confirm", False))
        return await local.snapshot()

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
        return await local.snapshot(refresh=True)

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
        body = await _body(request, "confirm", "objective", "extended")
        if not isinstance(body.get("objective"), str) or not isinstance(body.get("extended"), bool):
            raise InvalidRequest("Send a benchmark objective and an extended flag.")
        await local.change("benchmark", settings=body, confirm=body.get("confirm", False))
        return await local.snapshot()

    @router.post("/ui/api/local/benchmark/cancel", dependencies=writes)
    async def local_benchmark_cancel(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        await _body(request)
        await local.change("cancel")
        return await local.snapshot()

    @router.post("/ui/api/local/benchmark/apply", dependencies=writes)
    async def local_benchmark_apply(request: Request) -> dict[str, Any]:
        local = _trusted(request).local
        body = await _body(request, "confirm", "id")
        if not isinstance(body.get("id"), str) or not body["id"]:
            raise InvalidRequest("Send the benchmark recommendation ID.")
        await local.change("apply", settings=body, confirm=body.get("confirm", False))
        return await local.snapshot()
