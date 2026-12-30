"""One request to a loopback OpenAI server. No proxy login, session reuse or fallback."""

from __future__ import annotations

import asyncio
import json
import math
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from urllib.parse import urlsplit

import aiohttp

from ..mlx_endpoint import completion_url
from ..providers.errors import ProviderError
from ..settings import get_settings
from ..tools import _DIRECT_DECODER, _valid_strings
from .stream import events, generated

LOCAL_HEADER = "X-Qwen-Proxy-Local"
_MAX_MODELS = 4096
_MAX_LIST = 2 * 1024 * 1024
_MAX_REQUEST = 64 * 1024 * 1024  # allow multi-million-token text or an inline image
_MAX_BODY = 16 * 1024 * 1024


def _endpoint(url: str, chat: bool, headers: dict) -> tuple[str, str]:
    try:
        url = completion_url(url)
    except ValueError:
        raise ProviderError("local_url", "Expected a loopback OpenAI server address.", 400) from None
    endpoint = urlsplit(url)
    if (endpoint.port or (443 if endpoint.scheme == "https" else 80)) == get_settings().port:
        raise ProviderError("local_url", "The local model cannot use the proxy port.", 400)
    if not chat:
        url = url.removesuffix("/chat/completions") + "/models"
    if endpoint.hostname == "localhost":
        # Pin the connection without changing the HTTP Host or TLS certificate name.
        headers["Host"] = endpoint.netloc
        url = url.replace("localhost", "127.0.0.1", 1)
    return url, endpoint.hostname


def _body(payload: dict, stream: bool) -> bytes:
    try:
        data = json.dumps({**payload, "stream": stream}, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise ProviderError("local_request", "Expected a JSON chat request.", 400) from None
    if len(data) > _MAX_REQUEST:
        raise ProviderError("local_request", "The local chat request is too large.", 413)
    return data


def _validate_timeout(seconds: float) -> None:
    if type(seconds) not in (int, float) or seconds <= 0 or not math.isfinite(seconds):
        raise ProviderError("local_timeout", "Expected a positive timeout.", 400)


@asynccontextmanager
async def _request(url: str, timeout: float, api_key: str, *, body: bytes | None = None,
                   stream: bool = False, prompt_timeout: float | None = None) -> AsyncIterator[aiohttp.ClientResponse]:
    chat = body is not None
    accept = "text/event-stream" if stream else "application/json"
    headers = {LOCAL_HEADER: "1", "Accept-Encoding": "identity", "Accept": accept}
    url, hostname = _endpoint(url, chat, headers)
    _validate_timeout(timeout)
    if body is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        # Only the managed server's per-launch key, never the caller's authorization.
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", api_key):
            raise ProviderError("local_key", "Invalid managed server key.", 500)
        headers["Authorization"] = "Bearer " + api_key
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout), trust_env=False,
                                         auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar()) as http:
            # Newer aiohttp retries even a fresh GET if the socket closes before the headers.
            if hasattr(http, "_retry_connection"):
                http._retry_connection = False
            request = http.request("POST" if chat else "GET", url, headers=headers, data=body,
                                   allow_redirects=False, server_hostname=hostname)
            if prompt_timeout is not None and prompt_timeout < timeout:
                try:
                    response = await asyncio.wait_for(request, prompt_timeout)
                except asyncio.TimeoutError:
                    raise ProviderError("local_prompt_timeout", "Timed out waiting for local response headers "
                                        "during prompt processing.", 504, uncertain=True) from None
            else:
                response = await request
            async with response:
                status = response.status
                if status != 200:
                    raise ProviderError("local_http", f"The local server returned HTTP {status}.",
                                        status if status in (400, 404, 413, 422, 429, 503, 504) else 502,
                                        uncertain=chat and status >= 500)
                encoding = response.headers.get("Content-Encoding", "identity")
                if response.content_type != accept or encoding.lower() != "identity":
                    raise ValueError
                yield response
    except asyncio.TimeoutError:
        raise ProviderError("local_timeout", "The local server timed out.", 504, uncertain=chat) from None
    except aiohttp.ClientConnectorError:
        raise ProviderError("local_unavailable", "Could not connect to the local server.", 503) from None
    except (aiohttp.ClientError, OSError):
        raise ProviderError("local_interrupted", "The local connection ended unexpectedly.", uncertain=chat) from None
    except (ValueError, RecursionError):
        raise ProviderError("local_response", "Invalid or incomplete local response.", uncertain=chat) from None


def _decode(raw: bytes | bytearray, api_key: str) -> dict:
    value = _DIRECT_DECODER.decode(raw.decode("utf-8"))
    if not isinstance(value, dict) or value.get("error") is not None or not _valid_strings(value):
        raise ValueError
    if api_key and api_key in json.dumps(value):
        raise ValueError
    return value


async def _json(response: aiohttp.ClientResponse, limit: int, api_key: str) -> dict:
    data = bytearray()
    async for chunk in response.content.iter_chunked(16384):
        data.extend(chunk)
        if len(data) > limit:
            raise ValueError
    return _decode(data, api_key)


async def models(url: str, *, timeout: float = 8, api_key: str = "") -> list[str]:
    async with _request(url, timeout, api_key) as response:
        entries = (await _json(response, _MAX_LIST, api_key)).get("data")
        if not isinstance(entries, list) or len(entries) > _MAX_MODELS:
            raise ValueError
        ids = []
        for entry in entries:
            name = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not 1 <= len(name) <= 512 or not name.isprintable() or name != name.strip():
                raise ValueError
            ids.append(name)
        return list(dict.fromkeys(ids))


def _finished(value: dict, *, stream: bool) -> bool:
    choices = value.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ValueError
    choice = choices[0]
    reason = choice.get("finish_reason")
    if reason is not None and (not isinstance(reason, str) or not reason.strip()):
        raise ValueError
    if stream:
        if not isinstance(choice.get("delta", {} if reason else None), dict):
            raise ValueError
    elif not isinstance(choice.get("message"), dict):
        raise ValueError
    return reason is not None


async def complete(url: str, payload: dict, *, timeout: float, stream: bool, api_key: str = "",
                   prompt_timeout: float = 3600, first_token_timeout: float = 3600,
                   idle_timeout: float = 300) -> AsyncIterator[dict]:
    """Yield native completions. JSON servers may send no headers until generation ends."""
    for seconds in (timeout, prompt_timeout, first_token_timeout, idle_timeout):
        _validate_timeout(seconds)
    now = asyncio.get_running_loop().time
    end = now() + timeout
    async with _request(url, timeout, api_key, body=_body(payload, stream), stream=stream,
                        prompt_timeout=prompt_timeout if stream else None) as response:
        if not stream:
            value = await _json(response, _MAX_BODY, api_key)
            if not _finished(value, stream=False):
                raise ValueError
            yield value
            return
        finished = started = False
        deadline = now() + first_token_timeout
        async with aclosing(events(response.content)) as source:
            while True:
                # Never leave a task timer armed across yield: the caller may resume in a different task.
                remaining = min(end, deadline) - now()
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    data = await asyncio.wait_for(anext(source, None), remaining)
                except asyncio.TimeoutError:
                    if end <= deadline:
                        raise
                    if started:
                        raise ProviderError("local_idle_timeout", "The local stream stopped generating tokens.",
                                            504, uncertain=True) from None
                    raise ProviderError("local_first_token_timeout", "Timed out waiting for the first local token.",
                                        504, uncertain=True) from None
                if data is None or data == b"[DONE]":
                    break
                value = _decode(data, api_key)
                if finished:
                    if value.get("choices", []) != [] or not isinstance(value.get("usage"), dict):
                        raise ValueError
                else:
                    finished = _finished(value, stream=True)
                    if generated(value["choices"][0].get("delta", {})):
                        started = True
                        deadline = now() + idle_timeout
                yield value
        # Some servers close cleanly after the finish chunk instead of sending [DONE].
        if not finished:
            raise ProviderError("local_interrupted", "The local stream ended early.", uncertain=True)
