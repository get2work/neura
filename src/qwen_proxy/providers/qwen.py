"""Adapter for the existing Qwen web and Code handlers."""

from __future__ import annotations

from typing import Any

from fastapi import Response

from ..server import eventlog
from . import scope
from .adapter import Handler, Turn
from .config import Choices
from .idempotency import Idempotency


class QwenAdapter:
    id = "qwen"
    active = 0

    def __init__(self, chat: Handler, text: Handler) -> None:
        self.chat = chat
        self.text = text
        self._keys = Idempotency()

    async def respond(self, turn: Turn, choices: Choices) -> Response:
        # Code passes through additional OpenAI fields; local routing metadata must never reach it.
        body = {k: v for k, v in turn.body.items() if k not in ("provider", "agent_id", "project_id")}
        eventlog.hold(scope.request_scope(turn.agent, turn.project, turn.key))
        if scope.scoped() and "tools" in body:
            from .protocol import validate_tools

            validate_tools(body["tools"])
        if turn.key:
            self._keys.claim(turn.key, body=body, agent=turn.agent, project=turn.project)
        return await (self.text if turn.text else self.chat)(turn.request, body)

    def profile(self, choices: Choices) -> dict[str, Any]:
        from ..account import ACCOUNT
        from ..model_info import LIVE
        from ..models import FALLBACK_MODELS
        from ..usage import USAGE

        auth = {None: "unknown", True: "ready", False: "signed_out"}[ACCOUNT.logged_in]
        plan = (USAGE.health().get("plan") or {}).get("tier")
        models = [key for key in LIVE.entries()
                  if not scope.retired_model(key) and not scope.local_model(key)] or list(FALLBACK_MODELS)
        return {"name": "Qwen", "enabled": True, "auth": auth, "plan": plan,
                "message": {"ready": "Signed in.", "unknown": "Login not checked.", "signed_out": "Signed out."}[auth],
                "models": models, "capabilities": ["chat", "tools", "stream", "files"]}
