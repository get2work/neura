"""The dashboard's routes of Freebuff: its switch, its window, the connected services and the instructions of projects.

Public API: add_routes.

This computer and its WireGuard peers may read; only this computer itself switches it, opens the window or confirms services.
Nothing of the account and no text of Freebuff's page is in an answer.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from fastapi import APIRouter, Request

from ..errors import ConfigError, InvalidRequest, QwenError
from ..freebuff.page import FreebuffError
from ..projects import check_project_name
from ..settings import get_settings
from . import setup_api
from .captcha_view_api import NotHere
from .local_api import _here

__all__ = ["add_routes"]

log = logging.getLogger("qwen_proxy.server")

_PATH = "/ui/api/freebuff"
_SWITCH = setup_api.FREEBUFF[0]
_MAX_INSTRUCTIONS = 20_000


class Stale(InvalidRequest):
    http_status = 409
    code = "stale"


def add_routes(router: APIRouter, writes: Sequence[Any], save: Callable[[dict[str, str | None]], list[str]]) -> None:
    """``save``: store settings and give them to the running server."""
    from .dashboard import FieldErrors, Forbidden, _body

    def session_of(request: Request, *, here: bool = False) -> Any:
        from .app import _trusted_caller

        if not _trusted_caller(request, reads=request.method == "GET"):
            raise Forbidden("Freebuff is only for this computer or a trusted WireGuard peer.")
        if here and not _here(request):
            raise NotHere("Only this computer itself can do that.")
        return request.app.state.providers.freebuff.session

    def switched_on() -> None:
        if not get_settings().freebuff:
            raise FreebuffError("freebuff_off", "Freebuff is switched off.", 409)

    async def view_of(request: Request) -> dict[str, Any]:
        session, settings, here = session_of(request), get_settings(), _here(request)
        name, message, until = "off", None, None
        if settings.freebuff:
            state = None if session.starting else await session.state()
            name = "starting" if session.starting else "closed" if state is None else state.state
            if state is not None:
                message, until = state.message, state.until
        instructions = session.store.instructions
        return {
            "on": settings.freebuff, "can_change": here and setup_api._overridden(settings, _SWITCH) is None, "here": here,
            "state": name, "message": message, "until": until, "model": session.model, "waiting": session.waiting,
            "visible": session.visible if session.attached else None,
            "connected": None if session.connected is None else list(session.connected),
            "confirmed": session.store.confirmed(session.connected),
            "projects": [{"name": project, "instructions": instructions.get(project, ""), "files": session.projects.get(project)}
                         for project in sorted({*instructions, *session.projects}, key=str.casefold)],
            "last_error": session.last_error,
        }

    @router.get(_PATH)
    async def view(request: Request) -> dict[str, Any]:
        return await view_of(request)

    @router.put(_PATH, dependencies=list(writes))
    async def switch(request: Request) -> dict[str, Any]:
        session_of(request, here=True)
        on = (await _body(request)).get("on")
        if not isinstance(on, bool):
            raise InvalidRequest("on must be true or false")
        if message := setup_api._overridden(get_settings(), _SWITCH):
            raise setup_api.Overridden(message)
        try:
            save({_SWITCH: "1" if on else "0"})
        except ConfigError as exc:
            raise InvalidRequest(str(exc)) from None
        except OSError as exc:
            raise QwenError(f"config.env cannot be written ({type(exc).__name__}); nothing was changed") from None
        log.info("dashboard: Freebuff switched %s", "on" if on else "off")
        await request.app.state.providers.freebuff.follow()
        return await view_of(request)

    @router.post(_PATH + "/open", dependencies=list(writes))
    async def open_window(request: Request) -> dict[str, Any]:
        session = session_of(request, here=True)
        switched_on()
        await session.open_window()
        return await view_of(request)

    @router.post(_PATH + "/confirm", dependencies=list(writes))
    async def confirm(request: Request) -> dict[str, Any]:
        session = session_of(request, here=True)
        body = await _body(request)
        shown = body.get("connected", 0)
        if shown is not None and (not isinstance(shown, list) or not all(isinstance(name, str) for name in shown)):
            raise InvalidRequest("connected must be the list that was shown, or null")
        switched_on()
        if (None if shown is None else tuple(shown)) != session.connected:
            raise Stale("The connected services are others now. Look at them again.")
        session.store.confirm(session.connected)
        log.info("dashboard: Freebuff's connected services confirmed")
        return await view_of(request)

    @router.put(_PATH + "/project", dependencies=list(writes))
    async def project(request: Request) -> dict[str, Any]:
        session = session_of(request)
        body = await _body(request)
        name, text = body.get("name"), body.get("instructions")
        try:
            check_project_name(name if isinstance(name, str) else "")
        except ValueError as exc:
            raise FieldErrors({"name": str(exc)}) from None
        if not isinstance(text, str) or len(text) > _MAX_INSTRUCTIONS:
            raise FieldErrors({"instructions": f"Instructions are text of at most {_MAX_INSTRUCTIONS:,} characters."})
        session.store.instruct(name, text.strip())
        return await view_of(request)
