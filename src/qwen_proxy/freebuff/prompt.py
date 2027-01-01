"""The text that Freebuff gets for a request, in one message or in parts, and the calls in its reply.

Public API: BATCH, RESULT, ToolNames, units, write, history, parts, confirmed, read.

Freebuff's agent has tools of its own, which work on a computer of Freebuff's. Told of the client's tools as tools, it tries its own
first, or says that they are not there. So the words "tool" and "function" do not occur: its reply is a document, a work order in JSON
or a report. Of four ways tried on the real page with 20 tools (2027-01-01) this one did every task, over several turns; tools under
other names than the client's did none. The text says that it comes through Neura, and claims nothing of the agent's own computer.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from ..contracts import Message, OpenAITool, ToolCall
from ..tools import _assistant_calls, _call_signs, _function, content_text, preprocess, render_history, split_tool_calls, tool_names

__all__ = ["BATCH", "RESULT", "ToolNames", "units", "write", "history", "parts", "confirmed", "read"]

_MAX_NAME = 64
_SHORT = 240  # characters of a description in the list
BATCH = "steps"
RESULT = "Outcome"
_AGAIN = "An earlier try gave no answer that the program could use."


def units(text: str) -> int:
    """The length of ``text`` as Freebuff's page counts it, in JavaScript: a character such as an emoji is two."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


class ToolNames:
    """The names of one conversation's tools as Freebuff sees them, and back. The same names give the same result in every turn."""

    def __init__(self, names: Iterable[str]) -> None:
        self._theirs: dict[str, str] = {}  # the client's name -> Freebuff's
        self._ours: dict[str, str] = {}
        for name in names:
            self.add(name)

    def add(self, name: str) -> str:
        known = self._theirs.get(name)
        if known is not None:
            return known
        plain = re.sub(r"[^A-Za-z0-9_-]", "_", name)
        alias, n = plain, 0
        # One that was changed gets a mark of the whole name, as others can have the same beginning.
        while alias in self._ours or len(alias) > _MAX_NAME or (not n and alias != name):
            n += 1
            mark = "_" + hashlib.sha256(f"{name}\0{n}".encode("utf-8", "surrogatepass")).hexdigest()[:8]
            alias = plain[:_MAX_NAME - len(mark)] + mark
        self._theirs[name], self._ours[alias] = alias, name
        return alias

    def back(self, alias: str) -> str:
        return self._ours[alias]

    def tools(self, tools: list[OpenAITool]) -> list[OpenAITool]:
        return [{"type": "function", "function": {**_function(tool), "name": self.add(_function(tool)["name"])}} for tool in tools]


def _kind(schema: Any) -> str:
    """A JSON schema in a few characters; the schema itself where that would leave something out."""
    if not isinstance(schema, dict):
        return "any"
    kind, known = schema.get("type"), {"type", "description", "title", "default", "additionalProperties"}
    if isinstance(schema.get("enum"), list) and set(schema) <= known | {"enum"}:
        return " | ".join(json.dumps(value, ensure_ascii=False) for value in schema["enum"])
    if kind in ("string", "integer", "number", "boolean") and set(schema) <= known:
        return kind
    if kind == "array" and set(schema) <= known | {"items"}:
        return f"[{_kind(schema.get('items'))}, ...]"
    if kind == "object" and isinstance(schema.get("properties"), dict) and set(schema) <= known | {"properties", "required"}:
        return "{" + _parameters(schema) + "}"
    return json.dumps(schema, ensure_ascii=False) if schema else "any"


def _parameters(schema: dict[str, Any]) -> str:
    required = schema.get("required") or ()
    return ", ".join(f"{name}{'' if name in required else '?'}: {_kind(part)}" for name, part in schema["properties"].items())


def _signatures(tools: list[OpenAITool]) -> str:
    lines = []
    for tool in tools:
        fn = _function(tool)
        schema = fn.get("parameters")
        plain = not schema or _kind(schema).startswith("{") and isinstance(schema.get("properties"), dict) and "$defs" not in schema
        takes = _parameters(schema) if plain and schema else "" if plain else "arguments as in " + json.dumps(schema, ensure_ascii=False)
        said = " ".join(str(fn.get("description") or "").split())
        if len(said) > _SHORT:
            said = said[:_SHORT].rpartition(" ")[0] + " ..."
        lines.append(f"- {fn['name']}({takes})" + (f": {said}" if said else ""))
    return "\n".join(lines)


_FORM = '{"%s": [{"name": "NAME", "arguments": {"param": "value"}}]}' % BATCH
# Before everything, in every message with tools.
_TOP = (
    "This message comes through Neura from a program on the user's computer. The program takes your reply as a document. There "
    "are two kinds, and each reply is exactly one of them:\n"
    f"1. A work order, which is one JSON document: {_FORM}\n"
    "   The program carries its steps out on the user's computer and sends you the outcome of each.\n"
    "2. A report in Markdown, when there is nothing left to carry out.\n"
    "Writing the document is all there is to do in a turn. The user's files are only on the user's computer, so what you want to "
    "know about them goes into a work order as a step."
)
_STEPS = "The steps that a work order can have, each with the arguments it takes (\"?\": can be left out):\n\n"


def _end(tools: list[OpenAITool]) -> str:
    """The last thing in every message with tools."""
    return (f"[Your reply] One document: the work order as JSON, {_FORM}, with steps from this list: {', '.join(tool_names(tools))}. "
            "Or, when nothing is left to carry out, the report in Markdown.")


def _plain(messages: list[Message], names: ToolNames) -> list[Message]:
    """The history with its calls as work orders and their results as outcomes, under the names that Freebuff sees."""
    found: list[Message] = []
    called: dict[str, str] = {}
    for message in messages:
        text = content_text(message.get("content"))
        if message.get("role") == "assistant" and (calls := _assistant_calls(message)):
            called |= {call_id: name for call_id, name, _ in calls if call_id}
            said = json.dumps({BATCH: [{"name": names.add(name) if name else "", "arguments": arguments}
                                       for _, name, arguments in calls]}, ensure_ascii=False)
            found.append({"role": "assistant", "content": f"{text}\n{said}" if text else said})
        elif message.get("role") in ("tool", "function"):
            call_id = str(message.get("tool_call_id") or "")
            name = message.get("name") or called.get(call_id)
            head = f"{RESULT}: {names.add(name) if name else 'tool'}" + (f" (id={call_id})" if call_id else "")
            found.append({"role": "user", "content": f"[{head}]\n{text}"})
        else:
            found.append(message)
    return preprocess(found)


def write(messages: list[Message], tools: list[OpenAITool], names: ToolNames, *, followup: bool = False, instructions: str = "",
          again: bool = False) -> str:
    """The text for ``messages``. ``tools`` are the client's; ``instructions`` those of the project, in a new chat only. ``again``: an
    answer to the same conversation was of no use."""
    if not tools and not (instructions and not followup) and len(messages) == 1 and messages[0].get("role") == "user":
        text = content_text(messages[0].get("content"))
        if text[:1].isalpha():  # as a person writes it, which also names the chat; "/" or "@" first could be a command of the page
            return text
    theirs = names.tools(tools)
    told = [] if followup else [_STEPS + _signatures(theirs)] * bool(theirs) + [instructions] * bool(instructions)
    # System texts are joined line by line: without the empty line the client's own would look like a part of the list.
    history = [{"role": "system", "content": "\n\n".join(told) + "\n"}] * bool(told) + list(messages)
    parts = [_TOP if theirs else "", render_history(_plain(history, names))]
    if theirs:
        parts.append(_end(theirs) + (f" {_AGAIN}" if again else ""))
    return "\n\n".join(filter(None, parts))


_PART = (
    "This message comes through Neura. It is part {i} of {n} of one conversation, which is sent in parts only because of its length. "
    "Keep it for the last part and do nothing of what it says yet. Reply with exactly: OK {i}\n\n"
    "=== Part {i} of {n} ===\n{piece}\n=== End of part {i} of {n} ===\n"
    "Reply with exactly: OK {i}"
)
_LAST = (
    "This message comes through Neura. It is the last part, {n} of {n}, of the conversation whose other parts you confirmed. It goes on "
    "where part {before} ended. All parts together are the whole conversation.\n\n"
    "=== Part {n} of {n} ===\n{piece}\n=== End of part {n} of {n} ==="
)
_NOW = "That was the last part. Now answer the newest message of the conversation, with all parts in mind."


def history(messages: list[Message], names: ToolNames, *, instructions: str = "") -> str:
    """What the parts of a conversation carry. That of a longer one begins with it."""
    told = [{"role": "system", "content": instructions + "\n"}] * bool(instructions)
    return render_history(_plain([*told, *messages], names))


def parts(messages: list[Message], tools: list[OpenAITool], names: ToolNames, most: int, *, instructions: str = "") -> list[str]:
    """A whole conversation as the messages that carry it into a new chat, each of at most ``most`` :func:`units`: one as :func:`write` has
    it, or several. Their pieces joined are all of its text. Only the last one asks for something: the list of steps and the rules are in
    it, next to the question, and not far back in the first. Empty: there is no room for a piece beside them."""
    text = write(messages, tools, names, instructions=instructions)
    if units(text) <= most:
        return [text]
    theirs = names.tools(tools)
    text = history(messages, names, instructions=instructions)
    after = [_STEPS + _signatures(theirs), f"{_NOW}\n\n{_end(theirs)}"] if theirs else [_NOW]

    def last(piece: str, n: int) -> str:
        return "\n\n".join([*[_TOP] * bool(theirs), _LAST.format(n=n, before=n - 1, piece=piece), *after])

    room, rest = most - units(_PART.format(i=99, n=99, piece="")), most - units(last("", 99))
    if min(room, rest) < 1000:
        return []
    pieces = _pieces(text, room, rest)
    n = len(pieces)
    return [*(_PART.format(i=i, n=n, piece=piece) for i, piece in enumerate(pieces[:-1], 1)), last(pieces[-1], n)]


def _pieces(text: str, room: int, rest: int) -> list[str]:
    """Cut at the end of a line, or else of a word, as long as that leaves a piece at most a tenth shorter: there is a limit for how many
    there are. The last piece has as much of the end as fits into ``rest``: a short newest message is never cut."""
    start = max(0, len(text) - rest)
    while (over := units(text[start:]) - rest) > 0:  # a character has at most two: never more than needed
        start += (over + 1) // 2
    if start:
        start = next((cut + 1 for mark in "\n " if (cut := text.find(mark, start - 1, start + (len(text) - start) // 10)) >= 0), None) or _between(text, start, 1)
    found, at = [], 0
    while at < start:
        end = min(at + room, start)
        while (over := units(text[at:end]) - room) > 0:
            end -= (over + 1) // 2
        if end < start:
            end = next((cut + 1 for mark in "\n " if (cut := text.rfind(mark, end - (end - at) // 10, end)) >= 0), None) or _between(text, end, -1)
        found.append(text[at:end])
        at = end
    return [*found, text[start:]]


def _between(text: str, at: int, step: int) -> int:
    """``at``, or a place near it that does not divide what is seen as one character, such as a letter and its accent."""
    for near in range(at, at + 64 * step, step):
        if not (unicodedata.category(text[near]).startswith("M") or text[near] in "\u200d\n" or "\U0001f3fb" <= text[near] <= "\U0001f3ff"
                or "\udc00" <= text[near] <= "\udfff" or text[near - 1] == "\u200d"):
            return near
    return at


def confirmed(text: str, number: int) -> bool:
    return re.fullmatch(rf"\W*OK\W*{number}\W*", text, re.I) is not None


_WHOLE = re.compile(r"\s*(?:```\w*[ \t]*\n(.*)\n[ \t]*```|(\{.*\}))\s*", re.S)
_BATCH = re.compile(r'\s*(?:```\w*\s*)?\{[\s,]*"(?:tool_calls|%s)"\s*:' % BATCH)


def read(text: str, tools: list[OpenAITool], names: ToolNames) -> list[ToolCall] | None:
    """The calls of a reply that is a work order and nothing else, under the names that Freebuff sees. None: there is no order in it.
    Empty: there is one, or a part of one, that is not the whole reply. It can be an example or a quote, so it is never carried out."""
    theirs = names.tools(tools)
    offered = tool_names(theirs)
    if calls := _order(text, offered):
        return calls
    known = "|".join(map(re.escape, offered))
    loose = re.sub(r'(\{\s*)"%s"(?=\s*:\s*\[\s*\{\s*"name"\s*:\s*"(?:%s)")' % (BATCH, known), r'\1"tool_calls"', text)
    return [] if _BATCH.match(text) or _call_signs(offered).search(text) or split_tool_calls(loose, theirs)[0] else None


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object. With a key that is there twice it is not clear which value is meant."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError
    return found


def _order(text: str, offered: list[str]) -> list[ToolCall]:
    whole = _WHOLE.fullmatch(text)
    try:
        value = json.loads(whole[1] or whole[2], strict=False, object_pairs_hook=_once) if whole else None
    except (ValueError, RecursionError):
        return []
    steps = value[BATCH] if isinstance(value, dict) and value.keys() == {BATCH} else None
    if not isinstance(steps, list):
        return []
    calls = []
    for step in steps:
        if not isinstance(step, dict) or not step.keys() <= {"name", "arguments"} or step.get("name") not in offered:
            return []
        if not isinstance(step.get("arguments", {}), dict):
            return []
        calls.append(ToolCall(step["name"], step.get("arguments", {})))
    return calls
