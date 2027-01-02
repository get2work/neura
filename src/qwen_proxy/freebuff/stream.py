"""The answer of one Freebuff run, from the raw events that its own page receives.

Public API: Delta, NativeTool, Unclear, Incomplete, SseText, RunStream, Run.

Shapes as recorded on 2027-01-01 (tests/fixtures/freebuff/). Text comes twice: live in ``preview``, the whole tail that is not
committed yet, and then as ``chunk`` events. Each character is given on once. What does not fit raises :class:`Unclear`: a reply
that is not understood is an error, never half an answer.
"""

from __future__ import annotations

import codecs
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from ..sse import _block_data

__all__ = ["Delta", "NativeTool", "Unclear", "Incomplete", "SseText", "RunStream", "Run"]

RUNNING = ("queued", "running")  # "queued" also during a run: it says nothing of a waiting queue
_NOT_ANSWER = ("subagent_chunk",)


class Unclear(Exception):
    """The stream says something that this module does not know. Its text never holds what the stream said."""


class Incomplete(Unclear):
    """A part of the run did not get here. The same run from its beginning, or its stored events, can still give the whole answer."""


@dataclass(frozen=True)
class Delta:
    """Text that was added to the answer, or to the thinking before it."""

    text: str
    thinking: bool = False


@dataclass(frozen=True)
class NativeTool:
    """Freebuff's agent calls a tool of its own."""

    name: str


class SseText:
    """The JSON objects of an event stream that arrives in pieces of bytes."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._rest = ""

    def feed(self, data: bytes) -> list[dict[str, Any]]:
        try:
            self._rest += self._decoder.decode(data).replace("\r\n", "\n")
        except UnicodeDecodeError:
            raise Unclear("the stream is not UTF-8") from None
        *blocks, self._rest = self._rest.split("\n\n")
        found = []
        for block in blocks:
            said = _block_data(block)
            if said is None:
                continue
            try:
                value = json.loads(said)
            except (ValueError, RecursionError):
                raise Unclear("an event is not JSON") from None
            if isinstance(value, dict):
                found.append(value)
            elif value != "":  # the keep-alive
                raise Unclear("an event is not an object")
        return found


class _Text:
    """One kind of text: what is committed, and how much was given on."""

    def __init__(self) -> None:
        self.committed = ""
        self.given = ""

    def more(self, preview: str) -> str:
        now = self.committed + preview
        if not now.startswith(self.given):
            if self.given.startswith(now):
                return ""  # a frame without the preview
            raise Unclear("text that was already given on was replaced")
        new, self.given = now[len(self.given):], now
        return new


class RunStream:
    """One run. The page may ask for its stream again, from a later event on: an event counts once, by its id."""

    def __init__(self) -> None:
        self.prompt: str | None = None  # as Freebuff has it
        self.finished: str | None = None  # the id of the finish event
        self.status = ""
        self.error: str | None = None
        self.asks = False  # it waits for an answer or an approval in the window
        self.native: str | None = None
        self.usage: dict[str, int] | None = None  # only the numbers that were told
        self.context = 0  # the tokens its chat holds now
        self.compacts_at: int | None = None
        self.compactions = 0  # how often Freebuff shortened its chat, as far as this run says
        self.seen: Counter[str] = Counter()  # kinds of events, for the log
        self._last = 0
        self._answer, self._thought = _Text(), _Text()

    @property
    def text(self) -> str:
        return self._answer.committed

    @property
    def last(self) -> int:
        """The number of the last event; 0: none."""
        return self._last

    @property
    def over(self) -> bool:
        return self.status not in ("", *RUNNING)

    @property
    def whole(self) -> bool:
        """Its agent said that it is finished, and all text that was shown is committed."""
        return self.finished is not None and self._answer.given == self._answer.committed

    def fresh(self) -> RunStream:
        """The same run, to be read from its beginning again; what was given on already is not given on again."""
        again = RunStream()
        again._answer.given, again._thought.given = self._answer.given, self._thought.given
        return again

    def feed(self, frame: dict[str, Any]) -> list[Delta | NativeTool]:
        events, status = frame.get("events"), frame.get("status")
        if frame.get("v") != 1 or not isinstance(events, list) or not isinstance(status, str):
            raise Unclear("an event has another form")
        self.status = status
        self.seen["frame"] += 1
        if frame.get("error"):
            self.error = str(frame["error"])
        self.asks = bool(frame.get("questions"))
        before = self.native
        for event in events:
            self._event(event)
        preview = self._preview(frame.get("preview"))
        found: list[Delta | NativeTool] = []
        if new := self._thought.more(preview["reasoning"]):
            found.append(Delta(new, thinking=True))
        if new := self._answer.more(preview["text"]):
            found.append(Delta(new))
        if self.native is not None and before is None:
            found.append(NativeTool(self.native))
        if status == "completed" and not self.whole:
            raise Incomplete("the run ended without the end of its answer")
        return found

    def _event(self, event: Any) -> None:
        try:
            number, kind, payload = int(event["id"]), event["kind"], event["payload"]
        except (KeyError, TypeError, ValueError):
            raise Unclear("an event has another form") from None
        if number <= self._last:
            return
        name = f"{kind}/{payload.get('type')}" if isinstance(payload, dict) and payload.get("type") else str(kind)
        self.seen[name if re.fullmatch(r"[\w/]{1,40}", name) else "other"] += 1
        if kind != "user" and self.prompt is None:
            raise Incomplete("the beginning of the run is missing")
        self._last = number
        if kind == "chunk":
            self._chunk(payload)
        elif not isinstance(payload, dict):
            raise Unclear("an event has another form")
        elif kind == "user":
            if self.prompt is None and isinstance(payload.get("prompt"), str):
                self.prompt = payload["prompt"]
        elif kind == "metrics":
            self._metrics(payload)
        elif kind == "event":
            self._agent(payload, str(event["id"]))

    def _chunk(self, payload: Any) -> None:
        if isinstance(payload, str):
            self._answer.committed += payload
        elif isinstance(payload, dict) and payload.get("type") == "reasoning_chunk" and isinstance(payload.get("chunk"), str):
            if not payload.get("ancestorRunIds"):  # else a helper's of its agent
                self._thought.committed += payload["chunk"]
        elif not isinstance(payload, dict) or payload.get("type") not in _NOT_ANSWER:
            raise Unclear("a piece of the answer has another form")

    def _agent(self, payload: dict[str, Any], event_id: str) -> None:
        kind = payload.get("type")
        if kind == "finish":
            self.finished = event_id
        elif kind == "tool_call":
            self.native = self.native or str(payload.get("toolName") or "a tool")
        elif kind == "error" and str(payload.get("message") or "").startswith("Tool `"):
            # Said of a tool it tried and does not have; the run goes on.
            self.native = self.native or str(payload["message"]).split("`")[1]

    def _metrics(self, payload: dict[str, Any]) -> None:
        usage, context, shorter = payload.get("usage"), payload.get("context"), payload.get("compactions")
        if shorter:
            self.compactions = max(self.compactions, len(shorter) if isinstance(shorter, list) else 1)
        if isinstance(usage, dict):
            self.usage = {name: usage[key] for name, key in (
                ("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"), ("total_tokens", "totalTokens"),
                ("cached_tokens", "cachedInputTokens")) if type(usage.get(key)) is int and usage[key] >= 0}
        if isinstance(context, dict):
            used, most = context.get("usedTokens"), context.get("compactionThresholdTokens")
            self.context = used if type(used) is int else self.context
            self.compacts_at = most if type(most) is int else self.compacts_at

    def _preview(self, preview: Any) -> dict[str, str]:
        found = {"text": "", "reasoning": ""}
        if preview is None:
            return found
        parts = preview.get("parts") if isinstance(preview, dict) else None
        base = str(preview.get("base")) if isinstance(preview, dict) else ""
        if not isinstance(parts, list) or not base.isdecimal():
            raise Unclear("the live text has another form")
        if int(base) < self._last:
            return found  # from before what is committed already: the page asked for the stream again
        if int(base) > self._last:
            raise Incomplete("events before the live text are missing")
        for part in parts:
            if not isinstance(part, dict) or part.get("kind") not in found or not isinstance(part.get("text"), str):
                raise Unclear("the live text has another form")
            found[part["kind"]] += part["text"]
        for tool in preview.get("tools") or ():
            if isinstance(tool, dict):
                self.native = self.native or str(tool.get("toolName") or "a tool")
        return found


class Run:
    """A run from everything that the page got of it: one or more streams, and its stored events. When a part is missing, the whole is
    put together anew from all of them, so that no text is left out unnoticed."""

    def __init__(self) -> None:
        self.now = RunStream()
        self._streams: list[tuple[int, list[dict[str, Any]]]] = []
        self._stored: list[Any] = []
        self._holed = False

    def opened(self, after: int) -> None:
        """The page asks for the events that follow number ``after``."""
        self._streams.append((after, []))
        self._holed = self._holed or 0 < self.now.last < after

    def feed(self, frame: dict[str, Any]) -> list[Delta | NativeTool]:
        """Raises :class:`Incomplete` as long as something is missing."""
        if not self._streams:
            self._streams.append((0, []))
        frames = self._streams[-1][1]
        if frames:
            frames[-1] = self._slim(frames[-1])
        frames.append(frame)
        if not self._holed:
            try:
                return self.now.feed(frame)
            except Incomplete:
                self._holed = True
        return self._again()

    @staticmethod
    def _slim(frame: dict[str, Any]) -> dict[str, Any]:
        """Without its live text, as the next frame has it whole again. What it says of earlier events stays, or a gap would go unseen."""
        preview = frame.get("preview")
        if not isinstance(preview, dict):
            return frame
        tools = [{"toolName": tool.get("toolName")} for tool in preview.get("tools") or () if isinstance(tool, dict)]
        return {**frame, "preview": {"base": preview.get("base"), "parts": [], "tools": tools}}

    def stored(self, events: list[Any]) -> list[Delta | NativeTool]:
        """Its stored events, from the first one on."""
        self._stored = events
        return self._again()

    def _again(self) -> list[Delta | NativeTool]:
        run = self.now.fresh()
        found = run.feed({"v": 1, "status": "running", "events": self._stored, "questions": []}) if self._stored else []
        for after, frames in self._streams:
            if run.last and not self._joins(run.last, after, frames):
                raise Incomplete("events before those of a stream are missing")
            for frame in frames:
                found += run.feed(frame)
        self.now, self._holed = run, False
        return found

    @staticmethod
    def _joins(last: int, after: int, frames: list[dict[str, Any]]) -> bool:
        """Whether certainly nothing is missing between event ``last`` and what a stream brought."""
        if after:
            return after <= last
        first = next((event for frame in frames for event in frame["events"]), None)
        return first is not None and (first["kind"] == "user" or int(first["id"]) <= last)

    def told(self) -> str:
        """What came of it, for the log: kinds and counts, no text."""
        kinds = " ".join(f"{kind}={count}" for kind, count in sorted(self.now.seen.items()))
        return (f"streams {len(self._streams)}, frames {sum(len(frames) for _, frames in self._streams)}, stored events {len(self._stored)}, "
                f"a part missing {'yes' if self._holed else 'no'}, last status {self.now.status or '-'}, read: {kinds or 'nothing'}")
