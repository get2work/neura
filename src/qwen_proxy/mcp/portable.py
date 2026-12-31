"""Review-only downstream server descriptions. No expansion, discovery, grants or installation."""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from urllib.parse import urlsplit

from ..local import pair_store
from ..server import eventlog, guard
from ..settings import get_settings
from . import config, sharing

_FIELDS = {"name", "transport", "command", "args", "cwd", "url", "timeout", "env_keys", "header_keys"}
_LIMIT = 32 * 1024
_ERROR = "Cannot copy this MCP configuration. Check the server, options and private values."
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_PACKAGE = re.compile(r"(?:@[\w.-]+/)?[\w.-]+(?:@(?:latest|next|beta|[v~]?[0-9][\w.-]*))?", re.ASCII)
_PATH = re.compile(r"(?:[a-zA-Z]:[/\\])?[\w./\\~+ -]+")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRIVATE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[-_]?key|token|password|passwd|passphrase|pwd|secret|credential|"
    r"authorization|auth|bearer|basic|cookie|session|signature|jwt|private[-_]?key|redacted)(?:$|[^a-z0-9])"
)
_EXTRA_FLAGS = re.compile(r"(?i)header|passwd|passphrase|passcode|login|user(name)?|jwt|oauth|"
                          r"(?:^|[-_])(?:env|envfile|pass|cert|proxy|eval|exec|command|encodedcommand)(?:$|[-_])")
_TOKEN = re.compile(r"(?:^|[._-])(?:" + config._SECRET_VALUE.pattern.removeprefix("^")
                    + r"|ghr_|xapp-|pypi-|ya29\.|sbp_|whsec_)")
_PROGRAMS = {"neura", "neura-mcp", "qwen-proxy", "qwen-proxy-mcp", "qwen-portal", "qwen-portal-mcp",
             "sh", "bash", "zsh", "dash", "fish", "cmd", "powershell", "pwsh"}


def _check_text(value: str, *, key: bool = False) -> None:
    if (not value or value.strip() != value or not value.isprintable() or not unicodedata.is_normalized("NFKC", value)
            or eventlog.mask(value) != value or re.search(r"(?i)[a-f0-9]{32}|[a-z0-9]{40}", value)
            or not key and _PRIVATE.search(value)):
        raise ValueError
    for word in re.findall(r"[\w.~-]+", value):
        if config._looks_token(word) or _TOKEN.search(word):
            raise ValueError


def _check_url(value: str) -> None:
    url = urlsplit(value)
    host = url.hostname
    if (url.scheme not in ("http", "https") or not host or url.username is not None
            or url.netloc.endswith(":") or url.port == 0 or not re.fullmatch(r"[/a-zA-Z0-9._~-]*", url.path)
            or "?" in value or "#" in value or config.mask_url(value) != value
            or config.self_reason(config.ServerEntry("copy", "http", url=value))):
        raise ValueError
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        if (not re.fullmatch(r"[a-zA-Z0-9.-]+(?::\d+)?", url.netloc)
                or not all(_HOST.fullmatch(label) for label in labels) or labels[-1].isdigit()
                or re.fullmatch(r"0x[0-9a-f]+", labels[-1])):
            raise ValueError
        local = guard.loopback_host(host)
    else:
        if isinstance(address, ipaddress.IPv6Address):
            if not re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::\d+)?", url.netloc):
                raise ValueError
            address = address.ipv4_mapped or address
        local = address.is_loopback or address.is_unspecified
    settings = get_settings()
    if ((local or host in (settings.host, settings.wireguard.partition("/")[0]))
            and (url.port or (443 if url.scheme == "https" else 80)) == settings.port):
        raise ValueError


def _check_word(value: str, *, argument: bool = False) -> None:
    # Only plain argv elements: no shell strings, environment assignments or interpolated values.
    if argument and value.startswith("-"):
        flag, sep, tail = value.partition("=")
        if (not re.fullmatch(r"--[a-zA-Z0-9][a-zA-Z0-9_.-]*|-[ymqvBIsV]|--", flag)
                or config._SECRET_WORD.search(flag) or _EXTRA_FLAGS.search(flag)):
            raise ValueError
        if not sep:
            return
        if not flag.startswith("--") or flag == "--":
            raise ValueError
        value = tail
    if argument and "://" in value:
        _check_url(value)
        return
    if (not value or value.startswith(("-", "//", "\\\\")) or value != value.strip()
            or not (_PACKAGE.fullmatch(value) or _PATH.fullmatch(value))
            or (" " in value or not value.isascii()) and not ("/" in value or "\\" in value)
            or re.search(r"\s[-/]\S", value)
            or config._program(value.rstrip(". ")) in _PROGRAMS or config._script_is_self(value)
            or value.lower().startswith(("neura.", "qwen_proxy.", "qwen_portal."))
            or value.lower().replace("\\", "/").endswith(("neura/__main__.py", "qwen_proxy/__main__.py", "qwen_proxy/cli.py"))):
        raise ValueError


def _check(entry: dict, private: set[str]) -> dict:
    if type(entry) is not dict or entry.keys() != _FIELDS or any(type(k) is not str for k in entry):
        raise ValueError
    data = entry.copy()
    for field in ("args", "env_keys", "header_keys"):
        if type(data[field]) is not list or len(data[field]) > _LIMIT:
            raise ValueError
        data[field] = data[field].copy()
    name, transport, timeout = data["name"], data["transport"], data["timeout"]
    command, args, cwd, url = data["command"], data["args"], data["cwd"], data["url"]
    env, headers = data["env_keys"], data["header_keys"]
    texts = [name, transport, *args, *(v for v in (command, cwd, url) if v is not None)]
    values = [*texts, *env, *headers]
    if (any(type(v) is not str for v in values) or sum(map(len, values)) > _LIMIT
            or type(timeout) not in (float, int) or not 0 < timeout <= 86400
            or len(sharing._json(data)) > _LIMIT or not pair_store.mcp_name(name) or sharing._recursive(name)):
        raise ValueError
    if transport == "stdio":
        if not command or url is not None or headers:
            raise ValueError
    elif transport not in ("http", "sse") or not url or command is not None or args or cwd is not None or env:
        raise ValueError
    target = config.ServerEntry(name, transport, command=command, args=args, cwd=cwd, url=url, timeout=timeout)
    config.validate(target)
    if transport == "stdio" and (config.self_reason(target) or config.masked_args(args) != args):
        raise ValueError
    for value in texts:
        _check_text(value)
    for keys, pattern in ((env, _ENV), (headers, _HEADER)):
        if len(set(map(str.lower, keys))) != len(keys):
            raise ValueError
        for key in keys:
            if not pattern.fullmatch(key):
                raise ValueError
            _check_text(key, key=True)
    if any(piece and piece in value for piece in private for value in values):
        raise ValueError
    if url:
        _check_url(url)
    else:
        _check_word(command)
        if cwd is not None:
            _check_word(cwd)
        for arg in args:
            _check_word(arg, argument=True)
    return data


def validate(entry: dict) -> dict:
    """Return a detached wire description, not permission to run the server."""
    try:
        return _check(entry, set())
    except Exception:
        pass
    raise ValueError(_ERROR)


def export(server: str) -> dict:
    """Read exactly one raw definition with duplicate rejection, without resolving any references."""
    try:
        if type(server) is not str or not pair_store.mcp_name(server):
            raise ValueError
        raw = sharing._config()[server]
        entry = config.entry_from_json(server, raw)
        if (any(config._type_value_kind(raw[k]) != entry.transport for k in ("type", "transport") if k in raw)
                or entry.transport == "stdio" and raw.get("headers")
                or entry.transport != "stdio" and (raw.get("args") or raw.get("cwd"))):
            raise ValueError
        # A credential may also appear in a nominally public argument or path.
        private = sharing._private(config.ServerEntry(server, entry.transport, env=entry.env, headers=entry.headers))
        private.update(value.strip() for value in entry.env.values())
        for key, value in entry.headers.items():
            if config._SECRET_WORD.search(key) or len(value.strip()) >= 4:
                private.add(value.strip())
        return _check({
            "name": entry.name, "transport": entry.transport, "command": entry.command, "args": entry.args,
            "cwd": entry.cwd, "url": entry.url, "timeout": entry.timeout,
            "env_keys": list(entry.env) if entry.transport == "stdio" else [], "header_keys": list(entry.headers),
        }, private)
    except Exception:
        pass
    raise ValueError(_ERROR)
