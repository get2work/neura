"""Build a local OpenAI request from allowed fields only. Never forward the caller's envelope."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

from ..attachments import IMAGE_TYPES, MAX_FILE_BYTES
from ..providers import protocol
from ..providers.adapter import Turn
from ..providers.errors import ProviderError
from ..providers.schema import compile_schema
from ..tools import _valid_strings
from .config import Config


def _bad(reason: str) -> ProviderError:
    return ProviderError("local_request", reason, 400)


def _image(spec: Any) -> dict:
    if isinstance(spec, str):
        spec = {"url": spec}
    url = spec.get("url") if isinstance(spec, dict) else None
    if not isinstance(url, str) or not url.startswith("data:image/"):
        raise _bad("Local vision accepts only inline base64 image data URLs.")
    header, _, raw = url.partition(",")
    if (header not in {f"data:{mime};base64" for mime in IMAGE_TYPES.values()} or not raw
            or len(raw) > 4 * ((MAX_FILE_BYTES + 2) // 3)):
        raise _bad("Expected an inline PNG, JPEG, GIF or WebP image within the file limit.")
    try:
        if not 0 < len(base64.b64decode(raw, validate=True)) <= MAX_FILE_BYTES:
            raise ValueError
    except ValueError:
        raise _bad("Invalid base64 image data.") from None
    if spec.get("detail", "auto") not in ("auto", "low", "high"):
        raise _bad("Invalid image detail.")
    return {key: spec[key] for key in ("url", "detail") if key in spec}


def _content(value: Any, role: str, vision: bool) -> str | list:
    if isinstance(value, str) and _valid_strings(value) and (role == "tool" or value.strip()):
        return value
    if not isinstance(value, list) or not value:
        raise _bad("Expected nonempty text or content parts.")
    parts = []
    for part in value:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text" and isinstance(part.get("text"), str) and _valid_strings(part["text"]):
            parts.append({"type": "text", "text": part["text"]})
        elif kind == "image_url" and role == "user":
            if not vision:
                raise _bad("Vision is disabled for the local model.")
            parts.append({"type": "image_url", "image_url": _image(part.get("image_url"))})
        else:
            raise _bad("Only text and inline user images are supported by the local model.")
    if role != "tool" and not any(p.get("image_url") or p["text"].strip() for p in parts):
        raise _bad("Expected nonempty content.")
    return parts


def _history(messages: Any, vision: bool) -> list[dict]:
    protocol.validate_messages(messages)
    if not messages:
        raise _bad("Expected at least one chat message.")
    result = []
    for item in messages:
        role, content = item["role"], item.get("content")
        row = {"role": role}
        if item.get("files") or item.get("attachments"):
            raise _bad("Use inline image parts instead of file attachments.")
        if "name" in item:
            if not protocol._name(item["name"]):
                raise _bad("Invalid message name.")
            row["name"] = item["name"]
        if (reasoning := item.get("reasoning_content")) is not None:
            if role != "assistant" or not isinstance(reasoning, str) or not _valid_strings(reasoning):
                raise _bad("Expected assistant reasoning_content to be text.")
            row["reasoning_content"] = reasoning
        if role == "tool":
            row["tool_call_id"] = item["tool_call_id"]
        if calls := item.get("tool_calls"):
            row["tool_calls"] = []
            for call in calls:
                fn = call["function"]
                args = fn["arguments"]
                if isinstance(args, dict):
                    args = json.dumps(args, ensure_ascii=False)
                public = {"name": fn["name"], "arguments": args}
                row["tool_calls"].append({"id": call["id"], "type": "function", "function": public})
        row["content"] = None if calls and content in (None, "") else _content(content, role, vision)
        result.append(row)
    return result


def _messages(turn: Turn, vision: bool) -> list[dict]:
    body = turn.body
    if body.get("files") or body.get("attachments"):
        raise _bad("Local chat accepts text and inline images, not file attachments.")
    if not turn.text:
        return _history(body.get("messages"), vision)
    unsupported = ("messages", "tools", "tool_choice", "parallel_tool_calls", "suffix")
    if body.get("echo") or any(body.get(k) is not None for k in unsupported):
        raise _bad("Local text completions support one prompt without tools, suffix or echo.")
    prompt = body.get("prompt")
    if isinstance(prompt, list) and len(prompt) == 1:
        prompt = prompt[0]
    if not isinstance(prompt, str) or not prompt.strip() or not _valid_strings(prompt):
        raise _bad("Expected one nonempty text prompt.")
    return [{"role": "user", "content": prompt}]


def _sampling(body: dict, config: Config) -> dict:
    if body.get("max_tokens") is not None and body.get("max_completion_tokens") is not None:
        raise _bad("Specify only one output token limit.")
    limit = body.get("max_tokens")
    if limit is None:
        limit = body.get("max_completion_tokens")
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise _bad("Expected a positive integer output token limit.")
    if limit is not None and limit > config.max_tokens:
        raise ProviderError("local_context", f"Requested output exceeds the configured {config.max_tokens} token limit. "
                            "Reduce the request or raise the local output limit.", 400)
    result = {"max_tokens": limit or config.max_tokens}
    for key, default, low, high in (("temperature", config.temperature, 0, 2), ("top_p", config.top_p, 0, 1),
                                    ("presence_penalty", None, -2, 2), ("frequency_penalty", None, -2, 2)):
        value = body.get(key)
        if value is None:
            if default is not None:
                result[key] = default
        elif type(value) not in (int, float) or not low <= value <= high or key == "top_p" and value == 0:
            raise _bad(f"Invalid {key}.")
        else:
            result[key] = value
    if (stop := body.get("stop")) is not None:
        values = [stop] if isinstance(stop, str) else stop
        if (not isinstance(values, list) or not 1 <= len(values) <= 4
                or not all(isinstance(v, str) and 0 < len(v) <= 1024 and _valid_strings(v) for v in values)):
            raise _bad("Expected one to four nonempty stop strings.")
        result["stop"] = stop
    return result


def _schema(schema: dict) -> Any:
    # Keep both the runtime grammar and our validator on a small, non-recursive subset.
    if (not isinstance(schema, dict) or schema.get("type") != "object"
            or len(json.dumps(schema, allow_nan=False)) > 16384):
        raise _bad("Expected an object schema of at most 16 KiB.")
    nodes = [(schema, 1)]
    for node, depth in nodes:
        if len(nodes) > 128 or depth > 8 or not isinstance(node, dict):
            raise _bad("Expected a response schema of at most 128 nodes and 8 levels.")
        kind = node.get("type")
        allowed = {"type", "description", "title"}
        if kind == "object":
            allowed.update(("additionalProperties", "properties", "required"))
            props = node.get("properties", {})
            if not isinstance(props, dict):
                raise _bad("Expected a property map in the response schema.")
            nodes.extend((child, depth + 1) for child in props.values())
        elif kind == "array":
            allowed.add("items")
            nodes.append((node.get("items"), depth + 1))
        elif kind in ("string", "integer", "number", "boolean", "null"):
            allowed.add("enum")
            values = node.get("enum", [])
            if not isinstance(values, list) or len(values) > 64 or any(isinstance(v, (dict, list)) for v in values):
                raise _bad("Expected at most 64 scalar enum values.")
        else:
            raise _bad("Use one explicit JSON type per response schema node.")
        if node.keys() - allowed:
            raise _bad("Unsupported response schema keyword. References and patterns are not supported.")
    try:
        return compile_schema(schema, strict=True)
    except ProviderError as exc:
        if exc.http_status == 503:
            raise
        raise _bad("Strict response schemas must require all properties and set additionalProperties to false.") from None


def _format(spec: Any, config: Config, tools: bool, payload: dict) -> Any:
    if spec is None or spec == {"type": "text"}:
        return None
    if not config.structured:
        raise _bad("Structured output is disabled for the local model.")
    if tools:
        raise _bad("Structured output cannot be combined with tools or tool history.")
    if spec == {"type": "json_object"}:
        payload["response_format"] = {"type": "json_object"}
        return None
    if not protocol._object(spec) or spec.keys() != {"type", "json_schema"} or spec["type"] != "json_schema":
        raise _bad("Expected response_format type text, json_object or json_schema.")
    fmt = spec["json_schema"]
    if (not isinstance(fmt, dict) or fmt.keys() - {"name", "strict", "schema", "description"}
            or not protocol._name(fmt.get("name")) or fmt.get("strict", True) is not True
            or not isinstance(fmt.get("description", ""), str) or len(fmt.get("description", "")) > 1024):
        raise _bad("Expected a named strict JSON schema.")
    validator = _schema(fmt.get("schema"))
    payload["response_format"] = {"type": "json_schema", "json_schema": {**fmt, "strict": True}}
    return validator


def _estimate(messages: list, tools: list, response_format: dict | None) -> int:
    # No tokenizer for an arbitrary server. Budget UTF-8 bytes / 3 plus template and image allowances.
    size = images = 0
    for row in messages:
        value = row["content"]
        if isinstance(value, list):
            images += sum(p["type"] == "image_url" for p in value)
            value = "".join(p.get("text", "") for p in value)
        size += len((value or "").encode())
        if len(row) > 2:
            size += len(json.dumps({k: v for k, v in row.items() if k != "content"}, ensure_ascii=False).encode())
    if tools or response_format:
        size += len(json.dumps(tools or response_format, ensure_ascii=False).encode())
    return 4 + 8 * len(messages) + 1024 * images + (size + 2) // 3


@dataclass
class Prepared:
    payload: dict
    estimated: int
    catalog: dict
    mode: str
    named: str | None
    parallel: bool
    include_usage: bool
    uses_tools: bool
    validator: Any
    context: int

    @property
    def structured(self) -> bool:
        return "response_format" in self.payload


def prepare(turn: Turn, config: Config, model: str, *, effective_context: int | None = None) -> Prepared:
    body = turn.body
    stream = body.get("stream", False)
    if type(stream) is not bool or type(body.get("n", 1)) is not int or body.get("n", 1) != 1:
        raise _bad("Expected a boolean stream and n=1.")
    options = body.get("stream_options", {})
    if not isinstance(options, dict) or type(options.get("include_usage", True)) is not bool:
        raise _bad("Expected a boolean stream_options.include_usage.")
    unsupported = ("functions", "function_call", "best_of", "json_schema", "grammar", "structured_outputs",
                   "guided_json", "guided_regex", "guided_choice", "guided_grammar")
    if any(body.get(k) is not None for k in unsupported):
        raise _bad("Unsupported local completion option. Use native function tools or response_format.")
    # Reasoning budgets, when supported, are managed launch settings, not portable API options.
    controls = ("reasoning", "reasoning_effort", "reasoning_budget", "reasoning_budget_tokens",
                "thinking", "thinking_budget", "thinking_mode", "enable_thinking", "chat_template_kwargs",
                "truncate_prompt_tokens", "truncation", "truncate")
    for options_map in (body, body.get("extra_body")):
        if isinstance(options_map, dict) and any(options_map.get(k) is not None for k in controls):
            raise _bad("Per-request reasoning and truncation settings are not supported for local inference.")
    messages = _messages(turn, config.vision)
    payload = {"model": model, "messages": messages, "stream": stream, **_sampling(body, config)}
    if stream:
        payload["stream_options"] = {"include_usage": True}
    uses_tools = bool(body.get("tools")) or any(row["role"] == "tool" for row in messages)
    if uses_tools and not config.tools:
        raise _bad("Tool calling is disabled for the local model.")
    validator = _format(body.get("response_format"), config, uses_tools, payload)
    catalog = protocol._catalog(body.get("tools", []))
    choice, parallel = body.get("tool_choice"), body.get("parallel_tool_calls", True)
    mode, named = protocol._selection(catalog, choice, parallel)
    if catalog:
        payload["tools"] = [{"type": "function", "function": fn} for fn, _ in catalog.values()]
        if choice is not None:
            payload["tool_choice"] = choice
        if "parallel_tool_calls" in body:
            payload["parallel_tool_calls"] = parallel
    estimated = _estimate(messages, payload.get("tools", []), payload.get("response_format"))
    context = config.context
    if effective_context is not None:
        if type(effective_context) is not int or effective_context <= 0:
            raise ProviderError("local_context", "The running model reported an invalid context size.", 503)
        context = min(context, effective_context)
    available = context - estimated
    explicit = body.get("max_tokens") is not None or body.get("max_completion_tokens") is not None
    if available <= 0 or explicit and payload["max_tokens"] > available:
        raise ProviderError("local_context", f"Estimated prompt ({estimated} tokens) and requested output do not fit "
                            f"the {context} token context. Shorten the request or increase the context; "
                            "token counts are approximate.", 400)
    payload["max_tokens"] = min(payload["max_tokens"], available)
    return Prepared(payload, estimated, catalog, mode, named, parallel, options.get("include_usage", True),
                    uses_tools, validator, context)
