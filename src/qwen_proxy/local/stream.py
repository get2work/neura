"""Bounded server-sent events from a local OpenAI server."""

from collections.abc import AsyncIterator

import aiohttp

_MAX_EVENT = 1024 * 1024
# A million single-token events can contain hundreds of MiB of repeated envelope fields.
_MAX_STREAM = 512 * 1024 * 1024


def generated(delta: dict) -> bool:
    """Role announcements, empty deltas and tool indices alone aren't generation."""
    if any(delta.get(key) for key in ("content", "reasoning_content", "reasoning")):
        return True
    return generated_tool(delta.get("tool_calls"))


def generated_tool(calls: list | None) -> bool:
    if isinstance(calls, list):
        for call in calls:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and (fn.get("name") or fn.get("arguments")):
                return True
    return False


def _data(event: bytes) -> bytes | None:
    data = []
    for line in event.split(b"\n"):
        field, _, value = line.partition(b":")
        if field == b"data":
            data.append(value.removeprefix(b" "))
        elif field == b"event" and value.strip() == b"error":
            raise ValueError
        elif field not in (b"", b"id", b"retry", b"event"):
            raise ValueError
    return b"\n".join(data).strip() if data else None


async def events(content: aiohttp.StreamReader) -> AsyncIterator[bytes]:
    """Join data fields only at a blank line, never flush a cut event at EOF."""
    pending = bytearray()
    total = 0
    first = True
    cr = False
    async for chunk in content.iter_chunked(16384):
        total += len(chunk)
        if total > _MAX_STREAM:
            raise ValueError
        # CR, LF and CRLF are line ends. A pair can straddle two reads.
        if cr:
            chunk = chunk.removeprefix(b"\n")
        cr = chunk.endswith(b"\r")
        start = max(0, len(pending) - 1)
        pending.extend(chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
        while (end := pending.find(b"\n\n", start)) >= 0:
            if end > _MAX_EVENT:
                raise ValueError
            event = bytes(pending[:end])
            del pending[:end + 2]
            start = 0
            if first:
                event = event.removeprefix(b"\xef\xbb\xbf")
                first = False
            data = _data(event)
            if data is not None:
                yield data
        if len(pending) > _MAX_EVENT + 1:
            raise ValueError
    if pending.strip(b"\n"):
        raise ValueError
