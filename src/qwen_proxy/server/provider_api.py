"""Trusted dashboard provider controls. Status reads never open a window."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request

from ..providers.registry import Registry
from . import eventlog


def _recent(provider: str) -> dict[str, Any]:
    rows = [row for row in eventlog.REQUESTS.recent() if row.provider == provider
            and row.endpoint in ("/v1/chat/completions", "/v1/completions")]
    errors = []
    for row in rows:
        if row.error or row.status >= 400:
            code = (row.error or "").partition(":")[0]
            errors.append({"at": int(datetime.fromisoformat(row.t).timestamp()), "status": row.error_status or row.status,
                           "code": code if re.fullmatch("[a-z_][a-z0-9_]{0,63}", code) else "request_failed"})
    usage = next((r.usage for r in rows if r.tokens), {"kind": "unavailable", "tokens": None})
    return {"errors": errors[:10], "usage": usage,
            "timing": {"requests": len(rows), "failed": len(errors), "last_ms": rows[0].duration_ms if rows else None,
                       "avg_ms": round(sum(r.duration_ms for r in rows) / len(rows)) if rows else None}}


def _dashboard(registry: Registry) -> dict[str, Any]:
    settings = asdict(registry.choices)
    providers = [{"id": key, **adapter.profile(registry.choices), **_recent(key),
                  "concurrency": {"active": adapter.active, "limit": settings.get(key + "_concurrency", 1)}}
                 for key, adapter in registry.adapters.items()]
    return {"settings": settings, "providers": providers}


def _trusted(request: Request) -> Registry:
    from .app import _trusted_caller
    from .dashboard import Forbidden

    if not _trusted_caller(request, reads=request.method == "GET"):
        raise Forbidden("Provider controls are only available locally or to trusted WireGuard peers.")
    return request.app.state.providers


def add_routes(router: APIRouter, writes: Sequence[Any]) -> None:
    @router.get("/ui/api/providers")
    async def providers(request: Request) -> dict[str, Any]:
        return _dashboard(_trusted(request))

    @router.post("/ui/api/providers", dependencies=writes)
    async def configure(request: Request) -> dict[str, Any]:
        from .app import _json_body

        registry = _trusted(request)
        await registry.configure(await _json_body(request))
        return _dashboard(registry)
