"""What a provider receives after routing, and the interface it implements."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from fastapi import Request, Response

from .config import Choices

Handler = Callable[[Request, dict[str, Any]], Awaitable[Response]]


@dataclass(frozen=True)
class Turn:
    request: Request
    body: dict[str, Any]
    agent: str
    project: str
    key: str | None
    text: bool


class Adapter(Protocol):
    id: str
    active: int

    async def respond(self, turn: Turn, choices: Choices) -> Response: ...
    def profile(self, choices: Choices) -> dict[str, Any]: ...
