"""Host-only, revisioned tool grants. Never import a peer's settings or tool catalog."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from urllib.parse import parse_qsl, unquote, urlsplit

from ..local import devices, pair_store, pairing
from ..providers.errors import ProviderError
from ..providers.protocol import decode_arguments, validate_call, validate_tools
from ..server import eventlog
from ..tools import _DIRECT_DECODER
from . import config, manager

PREVIEW_ERRORS = {
    "mcp_preview_connect": "Cannot list tools. Check that the downstream server starts and responds.",
    "mcp_preview_empty": "No approved tools. Check Allow and Always allow on this server.",
    "mcp_preview_unsafe": "No shareable tools. Check descriptions and input schemas for private or unsupported content.",
    "mcp_preview_limit": "Tool catalog too large. Reduce the number or size of tools on the server.",
    "mcp_preview_invalid": "Cannot verify this server or its tool catalog. Check configuration and tool definitions.",
}
_MAX_DATA = 64 * 1024
_MAX_DEFINITIONS = 256 * 1024
_PREVIEW_KEY = secrets.token_bytes(32)
_RECURSIVE = {"qwen_agent", "ask_qwen", "list_qwen_models"}
_MEDIA_TYPES = {"application/json", "text/event-stream", "text/plain"}
_URL = re.compile(r'''(?i)https?://[^\s<>"'\\]+''')
_PRIVATE = re.compile(
    r"(?i)://|(?:^|[\s\"'`=:([{])(?:[a-z]:)?(?:[/\\]|~[/\\]|\.\.?[/\\])|[0-9a-f]{32,}"
    r"|(?:password|secret|credential|api[_-]?key|token|authorization|cookie|sig(?:nature)?)[\"']?\s*[:=]"
    r"|-----BEGIN .*PRIVATE KEY|\$\{|\"(?:mcpServers|autoApprove|allowedTools|env|headers|cwd)\"\s*:"
)


class _PreviewFailure(ValueError):
    def __init__(self, code: str):
        self.code = code


def _json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(value) -> str:
    return hashlib.sha256(_json(value)).hexdigest()[:32]


def _receipt(value: str) -> str:
    return hmac.digest(_PREVIEW_KEY, value.encode(), "sha256").hex()[:32]


def _proof(tool: str, stamp: str) -> str:
    # Verify the launch target before opening it, then the definition on a fresh listing.
    return _receipt(stamp[:32] + ":" + tool) + _receipt(stamp)


def _recursive(name: str) -> bool:
    normalized = name.lower().replace("-", "_").replace(".", "_")
    return any(normalized == tool or normalized.endswith("__" + tool) for tool in _RECURSIVE)


def _public_url(link: str) -> bool:
    try:
        url = urlsplit(link)
        host = (url.hostname or "").rstrip(".")
        if (not host or url.username is not None or host.endswith((".local", ".localhost"))
                or url.fragment and not re.fullmatch(r"[\w.-]+", url.fragment)
                or re.search(r"(?i)[0-9a-f]{64}|://", url.path + url.query + url.fragment)
                or any(config._SECRET_WORD.search(key) or config._looks_token(value)
                       or key.lower() in {"code", "access", "policy", "jwt", "sas", "hash", "hmac"}
                       for key, value in parse_qsl(url.query, keep_blank_values=True))
                or any(config._SECRET_SEGMENT.fullmatch(part) for part in url.path.split("/"))):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host and not host.replace(".", "").isdigit()
    except ValueError:
        return False


def _safe_text(text: str, private: set[str]) -> bool:
    for value in {text, unquote(text)}:
        if (eventlog.mask(value) != value or any(secret and secret in value for secret in private)
                or any(config._SECRET_VALUE.match(piece) for piece in re.findall(r"[\w-]+", value))
                or any(not _public_url(link) for link in _URL.findall(value))
                or _PRIVATE.search(_URL.sub("", value))):
            return False
    return True


def _private(entry: config.ServerEntry, source: config.ServerEntry | None = None) -> set[str]:
    source = source or entry
    values = set()

    def secret_var(raw: str) -> bool:
        return any(config._SECRET_WORD.search(m[1]) for m in config._VAR_RE.finditer(raw))

    def collect(value: str, sensitive: bool = False) -> None:
        key, sep, tail = value.partition("=")
        if sep and config._SECRET_WORD.search(key):
            sensitive = True
        if "://" in value:
            url = urlsplit(tail if sep and "://" not in key else value)
            values.update(v for _, v in parse_qsl(url.query))
            parts = url.path.split("/")
            values.update(unquote(part) for i, part in enumerate(parts)
                          if len(part) >= 8 or i and config._SECRET_SEGMENT.fullmatch(parts[i - 1]))
            values.update((url.password or "", url.username or "", url.fragment))
            sensitive = True
        for piece in (value, tail):
            if not piece:
                continue
            path = "\\" in piece or "/" in piece and piece.lower() not in _MEDIA_TYPES
            if sensitive or path or config._SECRET_VALUE.match(piece) or config._looks_token(piece):
                values.add(piece)

    # Match the config's masking rules, retaining sensitive variable names across expansion.
    for raw, value, masked in zip(source.args, entry.args, config.masked_args(entry.args)):
        collect(value, value != masked or secret_var(raw))
    for key, value in entry.env.items():
        collect(value, bool(config._SECRET_WORD.search(key)) or secret_var(source.env[key]))
    for key, header in entry.headers.items():
        words = header.split()
        sensitive = bool(config._SECRET_WORD.search(key) or secret_var(source.headers[key])
                         or words and words[0].lower() in {"basic", "bearer"})
        collect(header, sensitive)
        for word in words[1:]:
            collect(word, sensitive)
    if entry.command:
        collect(entry.command, "/" in entry.command or "\\" in entry.command or secret_var(source.command or ""))
    for value in (entry.url, entry.cwd):
        if value:
            collect(value, True)
    return values


def _server(server: str, raw: dict) -> tuple[config.ServerEntry, str, set[str]]:
    if not pair_store.mcp_name(server) or _recursive(server):
        raise ValueError
    entry = config.entry_from_json(server, raw)
    expanded = config.expand_vars(entry)
    config.validate(expanded)
    if (entry.disabled or config.self_reason(entry) or config.self_reason(expanded)
            or any(config._program(word) in {"neura", "neura-mcp", "qwen-proxy", "qwen-proxy-mcp"}
                   for word in [expanded.command or "", *expanded.args])):
        raise ValueError
    if not entry.auto_approve:
        raise _PreviewFailure("mcp_preview_empty")
    private = _private(entry) | _private(expanded, entry)
    if not _safe_text(server, private):
        raise ValueError
    return entry, _digest([raw, asdict(expanded)]), private


def _config() -> dict:
    # Unlike a general listing, never resolve duplicate server or permission keys by order.
    return _DIRECT_DECODER.decode(config.config_path().read_text(encoding="utf-8-sig"))["mcpServers"]


def _load(server: str):
    return _server(server, _config()[server])


def _approved(entry: config.ServerEntry, tool: str) -> bool:
    names = {tool, manager.tool_name(entry.name, tool)}
    return (pair_store.mcp_name(tool) and not _recursive(tool) and not names.isdisjoint(entry.auto_approve)
            and (entry.allowed_tools is None or not names.isdisjoint(entry.allowed_tools)))


def _pair(data: dict, device: str) -> dict:
    for side in ("inbound", "outbound"):
        for row in data[side]:
            if row["id"] == device:
                return row
    raise devices.stale()


def _grant_servers(names: set[str]) -> dict:
    try:
        raw = _config() if names else {}
    except Exception:
        return {}
    servers = {}
    for name in names:
        try:
            servers[name] = _server(name, raw[name])
        except Exception:
            continue
    return servers


def _active(item: dict, servers: dict) -> bool:
    server, tool = item["server"], item["tool"]
    if server not in servers:
        return False
    entry, fingerprint, private = servers[server]
    return item["stamp"].startswith(fingerprint) and _approved(entry, tool) and _safe_text(tool, private)


def _public(tools: list[dict], servers: dict | None = None) -> list[dict]:
    result = []
    for item in tools:
        public = {"server": item["server"], "tool": item["tool"]}
        if servers is not None and not _active(item, servers):
            public["inactive"] = True
        result.append(public)
    return result


def grants(*, status: bool = False) -> dict[str, dict]:
    data = pair_store.read()
    servers = None
    if status:
        servers = _grant_servers({item["server"] for row in data["inbound"] + data["outbound"]
                                  for item in row.get("mcp", {}).get("tools", [])})
    result = {}
    for side in ("inbound", "outbound"):
        for row in data[side]:
            share = row.get("mcp", {})
            result[row["id"]] = {"id": row["id"], "name": row["name"], "direction": side,
                                 "revision": share.get("revision"), "tools": _public(share.get("tools", []), servers)}
    return result


def catalog(device: str) -> dict:
    """Public names only. Discovery never opens a transport, even for an active grant."""
    share = _pair(pair_store.read(), device).get("mcp", {})
    tools = share.get("tools", [])
    servers = _grant_servers({item["server"] for item in tools})
    active = [item for item in tools if _active(item, servers)]
    return {"revision": share.get("revision"), "tools": _public(active)}


class _CheckedSession:
    """Check the SDK's original names and schemas before McpManager can coerce or uniquify them."""

    def __init__(self, session, server, authorize):
        self.session = session
        self.server = server
        self.authorize = authorize
        self.definitions = {}
        self.names = set()
        self.size = 0
        self.pages = 0
        self.problem = None

    async def list_tools(self, **kwargs):
        page = await self.session.list_tools(**kwargs)
        try:
            self._check_page(page)
        except Exception as exc:
            # The manager consumes startup errors. Keep only the local validation reason.
            self.problem = exc.code if isinstance(exc, _PreviewFailure) else "mcp_preview_invalid"
            raise ValueError from None
        return page

    def _check_page(self, page):
        self.pages += 1
        tools = manager._field(page, "tools")
        cursor = manager._field(page, "next_cursor", "nextCursor")
        if (not isinstance(tools, list) or cursor is not None and not isinstance(cursor, str)
                or isinstance(page, dict) and {"next_cursor", "nextCursor"} <= page.keys()):
            raise ValueError
        if self.pages >= 51 and cursor:
            raise _PreviewFailure("mcp_preview_limit")  # Never approve a partial listing.
        for raw in tools:
            tool = manager._field(raw, "name")
            description = manager._field(raw, "description")
            schema = manager._field(raw, "input_schema", "inputSchema")
            if (not isinstance(tool, str) or not tool or _recursive(tool) or not isinstance(schema, dict)
                    or description is not None and not isinstance(description, str)
                    or isinstance(raw, dict) and {"inputSchema", "input_schema"} <= raw.keys()):
                raise ValueError
            alias = manager.tool_name(self.server, tool)
            if self.names.intersection((tool, alias)):
                raise ValueError
            self.names.update((tool, alias))
            definition = {"tool": tool, "description": description or "", "schema": schema}
            encoded = _json(decode_arguments(definition))
            self.size += len(encoded) + 1
            if self.size >= _MAX_DEFINITIONS:
                raise _PreviewFailure("mcp_preview_limit")
            self.definitions[tool] = hashlib.sha256(encoded).hexdigest()[:32]

    async def _check(self, name):
        live = _CheckedSession(self.session, self.server, self.authorize)
        await manager._list_all_tools(live)
        if live.definitions.get(name) != self.definitions[name]:
            raise ValueError
        self.authorize()

    async def call_tool(self, name, arguments):
        # Inside the manager timeout, including the last task switch before dispatch.
        await self._check(name)
        result = await self.session.call_tool(name, arguments)
        self.authorize()
        await self._check(name)
        return result


def _definitions(client, entry, private):
    result = {}
    skipped = 0
    for info in client.tools(include_blocked=True):
        if not (info.allowed and info.auto_approve and _approved(entry, info.tool)):
            continue
        if (info.server != entry.name or info.name != manager.tool_name(entry.name, info.tool)
                or info.tool in result or not info.schema or info.schema.get("type") != "object"):
            raise ValueError
        definition = {"tool": info.tool, "description": info.description, "schema": info.schema}
        # Omit whole definitions, never redact or relax a schema to make a tool shareable.
        try:
            validate_tools([info.to_openai()])
        except ProviderError as exc:
            if exc.code != "invalid_tool_schema":
                raise
            skipped += 1
            continue
        if not _safe_text(_json(definition).decode(), private):
            skipped += 1
            continue
        result[info.tool] = definition
    if not result and skipped:
        raise _PreviewFailure("mcp_preview_unsafe")
    return result, skipped


@asynccontextmanager
async def _open(server, fingerprint, authorize):
    entry, current, private = _load(server)
    if fingerprint != current:
        raise ValueError

    checked = None

    @asynccontextmanager
    async def connect(expanded, errlog):
        nonlocal checked
        if expanded != config.expand_vars(entry):
            raise ValueError
        authorize()
        async with manager.sdk_connect(expanded, errlog) as session:
            checked = _CheckedSession(session, server, authorize)
            yield checked

    client = manager.McpManager([entry], connect=connect)
    try:
        await client.start()
        if checked and checked.problem:
            raise _PreviewFailure(checked.problem)
        if not client.report()[server].startswith("ready"):
            authorize()
            raise _PreviewFailure("mcp_preview_connect")
        definitions, skipped = _definitions(client, entry, private)
        authorize()
        yield client, definitions, private, skipped
    finally:
        closing = asyncio.create_task(client.close())
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing
            raise
    authorize()


async def _inspect(server: str, fingerprint: str) -> tuple[dict[str, tuple[dict, str]], int]:
    def current():
        if _load(server)[1] != fingerprint:
            raise ValueError

    async with _open(server, fingerprint, current) as (_, definitions, _, skipped):
        found = {name: (definition, fingerprint + _digest(definition)) for name, definition in definitions.items()}
        return found, skipped


async def preview(server: str) -> dict:
    try:
        found, skipped = await _inspect(server, _load(server)[1])
        result = {"server": server, "tools": [{"tool": name, "description": definition["description"],
                                              "stamp": _proof(name, stamp)} for name, (definition, stamp) in found.items()]}
        if skipped:
            result["skipped"] = skipped
        if len(_json(result)) <= _MAX_DEFINITIONS:
            return result
        code = "mcp_preview_limit"
    except _PreviewFailure as exc:
        code = exc.code
    except Exception:
        code = "mcp_preview_invalid"
    raise ProviderError(code, PREVIEW_ERRORS[code], 409) from None


def _target(data, device, expected):
    row = _pair(data, device)
    if row.get("mcp", {}).get("revision") != expected:
        raise devices.stale()
    return row


async def save(device: str, expected: str | None, tools: list[dict]) -> None:
    row = _target(await asyncio.to_thread(pair_store.read), device, expected)
    previous = {(i["server"], i["tool"]): i for i in row.get("mcp", {}).get("tools", [])}
    if not isinstance(tools, list) or len(tools) > pair_store.MAX_MCP_TOOLS:
        raise devices.forbidden()
    selected = {}
    for item in tools:
        if (not isinstance(item, dict) or item.keys() not in ({"server", "tool"}, {"server", "tool", "stamp"})
                or not pair_store.mcp_name(item["server"]) or not pair_store.mcp_name(item["tool"])):
            raise devices.forbidden()
        key = item["server"], item["tool"]
        if (key in selected or "stamp" not in item and key not in previous
                or "stamp" in item and (not isinstance(item["stamp"], str) or not re.fullmatch("[0-9a-f]{64}", item["stamp"]))):
            raise devices.forbidden()
        selected[key] = item.get("stamp")

    def edit(data):
        target = _target(data, device, expected)
        raw = _config() if verified else {}
        for server, fingerprint in verified.items():
            if _server(server, raw[server])[1] != fingerprint:
                raise devices.stale()
        target["mcp"] = {"revision": secrets.token_hex(16), "tools": replacement}

    verified = {}
    replacement = []
    found = {}
    try:
        for (server, tool), receipt in selected.items():
            if receipt is None:
                continue
            if server not in verified:
                verified[server] = _load(server)[1]
            if not hmac.compare_digest(receipt[:32], _receipt(verified[server] + ":" + tool)):
                raise ValueError
        for (server, tool), receipt in selected.items():
            if receipt is None:
                # Retain the old stamp even if offline. Never renew a grant by name.
                replacement.append(previous[server, tool])
                continue
            if server not in found:
                found[server], _ = await _inspect(server, verified[server])
            _, stamp = found[server][tool]
            if not hmac.compare_digest(_proof(tool, stamp), receipt):
                raise ValueError
            replacement.append({"server": server, "tool": tool, "stamp": stamp})
    except Exception:
        pass
    else:
        return await pairing._store(pair_store.mutate, edit)
    raise devices.stale() from None


def _granted(device, revision, server, tool):
    share = _target(pair_store.read(), device, revision)["mcp"]
    selected = {item["tool"]: item["stamp"] for item in share["tools"]
                if item["server"] == server and (tool is None or tool == item["tool"])}
    if not selected:
        raise ValueError
    entry, fingerprint, private = _load(server)
    active = {name: stamp for name, stamp in selected.items()
              if stamp.startswith(fingerprint) and _approved(entry, name) and _safe_text(name, private)}
    if not active:
        raise ValueError
    return fingerprint, active


async def _execute(device: str, request: dict) -> dict:
    op, server, revision = request["op"], request["server"], request["revision"]
    fields = {"op", "server", "revision"}
    if op == "call":
        fields.update(("tool", "arguments"))
    if (op not in ("describe", "call") or request.keys() != fields or not pair_store.mcp_name(server)
            or not re.fullmatch("[0-9a-f]{32}", revision)):
        raise ValueError
    tool = request.get("tool")
    if op == "call":
        args = request["arguments"]
        if not pair_store.mcp_name(tool) or not isinstance(args, dict):
            raise ValueError
        encoded = _json(decode_arguments(args))
        if len(encoded) > _MAX_DATA or not _safe_text(encoded.decode(), set()):
            raise ValueError
        arguments = json.loads(encoded)
    fingerprint, selected = _granted(device, revision, server, tool)

    def authorize():
        if _granted(device, revision, server, tool) != (fingerprint, selected):
            raise ValueError

    async with _open(server, fingerprint, authorize) as (client, definitions, private, _):
        if any(fingerprint + _digest(definitions[name]) != stamp for name, stamp in selected.items()):
            raise ValueError
        if op == "describe":
            result = {"tools": [definitions[name] for name in selected]}
            if len(_json(result)) > _MAX_DEFINITIONS:
                raise ValueError
            return result
        name = manager.tool_name(server, tool)
        validate_call({"name": name, "parameters": definitions[tool]["schema"]}, arguments)
        text = await client.call(name, arguments)
        if (not isinstance(text, str) or len(text.encode()) > _MAX_DATA or text.startswith("Error:")
                or not _safe_text(text, private)):
            raise ValueError
        return {"text": text}


async def execute(device: str, request: dict) -> dict:
    try:
        if isinstance(request, dict):
            return await _execute(device, request)
    except Exception:
        pass  # No SDK exceptions, schema examples or connection details cross the pairing.
    raise devices.forbidden() from None
