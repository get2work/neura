"""Anonymous, bounded Hub transfers. The caller owns the engine lease."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import aiohttp
from yarl import URL

from .install import _blocking, _check

_HUB = "https://huggingface.co"
_CDN = {
    "cdn-lfs.huggingface.co", "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co",
    "cas-bridge.xethub.hf.co", "cas-bridge-direct.xethub.hf.co", "us.aws.cdn.hf.co", "eu.aws.cdn.hf.co",
}
_CHUNK = 1024**2
_METADATA = 4 * _CHUNK
_BACKOFF = (1, 3, 9)
_FAILED = "Could not download the public model from Hugging Face. Check network access and retry."
_INVALID = "The model failed size or checksum verification. Retry the download."
_UNSAFE = "Cannot safely use the local weights folder."


class WeightError(RuntimeError):
    """Only static messages; never expose a signed URL, path or server reply."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class File:
    remote: str
    size: int
    digest: str

    @property
    def name(self) -> str:
        return self.remote.rsplit("/", 1)[-1]


@asynccontextmanager
async def _response(http, url: str, offset: int = 0, *, metadata: bool = False):
    target = URL(url)
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    for _ in range(5):
        async with http.get(target, headers=headers, allow_redirects=False) as response:
            status = response.status
            if not metadata and status in (301, 302, 303, 307, 308):
                # Keep the signature byte-for-byte. Small Git blobs use a relative cache redirect.
                location = response.headers.get("Location", "")
                if location.startswith("/api/resolve-cache/models/"):
                    location = _HUB + location
                target = URL(location, encoded=True)
                cache = target.raw_authority == "huggingface.co" and target.raw_path.startswith("/api/resolve-cache/models/")
                if target.scheme != "https" or not (cache or target.raw_authority in _CDN):
                    break
                continue
            if status == 416 and headers:
                # Retry from the pinned origin once. Keep the partial until we get a full response.
                target, headers = URL(url), {}
                continue
            if status in (408, 429) or 500 <= status < 600:
                raise aiohttp.ClientConnectionError
            if status == 206 and not headers:
                break
            if status not in (200, 206) or response.headers.get("Content-Encoding", "identity") != "identity":
                break
            yield response
            return
    raise WeightError("local_download", _FAILED)


async def _retry(work, *args):
    for attempt in range(len(_BACKOFF) + 1):
        try:
            return await work(*args)
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, asyncio.TimeoutError):
            if attempt == len(_BACKOFF):
                break
            await asyncio.sleep(_BACKOFF[attempt])
    raise WeightError("local_download", _FAILED)


async def _metadata(http, repo: str, revision: str) -> bytes:
    suffix = f"/revision/{revision}" if revision else ""
    async with _response(http, f"{_HUB}/api/models/{repo}{suffix}?blobs=true", metadata=True) as response:
        data = bytearray()
        async for chunk in response.content.iter_chunked(_CHUNK):
            data.extend(chunk)
            if len(data) > _METADATA:
                raise WeightError("local_format", "The model file list is too large.")
        return bytes(data)


async def metadata(http, repo: str, revision: str = "") -> bytes:
    return await _retry(_metadata, http, repo, revision)


def _space(folder: Path, needed: int) -> None:
    if needed and shutil.disk_usage(folder).free < needed + 256 * _CHUNK:
        raise WeightError("local_disk", "Not enough disk space for the selected model. Free space and retry.")


def _offset(path: Path, item: File) -> int:
    if not _check(path):
        return 0
    size = path.stat().st_size
    if size > item.size:
        raise WeightError("local_disk", _UNSAFE)
    return size


def _verify(stop: threading.Event, path: Path, item: File) -> bool:
    if not _check(path) or path.stat().st_size != item.size:
        return False
    if len(item.digest) == 64:
        digest = hashlib.sha256()
    else:
        digest = hashlib.sha1(f"blob {item.size}\0".encode(), usedforsecurity=False)
    with path.open("rb") as source:
        while not stop.is_set():
            chunk = source.read(_CHUNK)
            if not chunk:
                return digest.hexdigest() == item.digest
            digest.update(chunk)
    raise asyncio.CancelledError


def _inspect(stop, files: dict[Path, File]) -> dict[Path, int]:
    pending = {}
    needed = 0
    for folder in {path.parent for path in files}:
        if not _check(folder, directory=True):
            folder.mkdir(mode=0o700)
        # The Python engines glob this directory. No unlisted files, not even another set of weights.
        for path in folder.iterdir():
            if path not in files and not (path.suffix == ".part" and path.with_suffix("") in files):
                raise WeightError("local_disk", _UNSAFE)
            _check(path)
    for path, item in files.items():
        part = path.with_name(path.name + ".part")
        if _check(path):
            if _check(part) or not _verify(stop, path, item):
                raise WeightError("local_disk", "Cached model verification failed. Check the local weights folder.")
        else:
            pending[path] = _offset(part, item)
            needed += item.size - pending[path]
    _space(next(iter(files)).parent, needed)
    return pending


def _open(stop, stack: ExitStack, part: Path, item: File, offset: int):
    current = _offset(part, item)
    if offset and current != offset:
        raise WeightError("local_disk", _UNSAFE)
    dest = stack.enter_context(open(part, "ab", opener=_opener))
    if os.fstat(dest.fileno()).st_nlink != 1:
        raise WeightError("local_disk", _UNSAFE)
    if current and not offset:
        dest.truncate(0)
    return dest


def _opener(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


async def _transfer(http, url: str, item: File, part: Path, report: Callable[[int], None]) -> None:
    offset = await _blocking(lambda stop: _offset(part, item))
    if offset == item.size:
        return
    report(offset)
    async with _response(http, url, offset) as response:
        restart = offset > 0 and response.status == 200
        if response.status == 206:
            expected = f"bytes {offset}-{item.size - 1}/{item.size}"
            if not offset or response.headers.get("Content-Range") != expected:
                raise WeightError("local_download", _INVALID)
        else:
            if "Content-Range" in response.headers:
                raise WeightError("local_download", _INVALID)
            offset = 0  # A server ignoring Range sent the entire file, not the tail.
        length = response.headers.get("Content-Length")
        if length is not None and length != str(item.size - offset):
            raise WeightError("local_download", _INVALID)
        stack = ExitStack()
        try:
            dest = await _blocking(_open, stack, part, item, offset)
            if restart:
                report(0)  # Only after truncating the old partial.
            last = None
            async for chunk in response.content.iter_chunked(_CHUNK):
                offset += len(chunk)
                if offset > item.size:
                    raise WeightError("local_download", _INVALID)
                await _blocking(lambda stop, data: dest.write(data), chunk)
                now = time.monotonic()
                if last is None or now - last >= 0.5 or offset == item.size:
                    report(offset)
                    last = now
        finally:
            await _blocking(lambda stop: stack.close())
        if offset != item.size:
            raise aiohttp.ClientPayloadError


def _publish(stop, part: Path, path: Path, item: File) -> None:
    if not _verify(stop, part, item):
        part.unlink(missing_ok=True)
        raise WeightError("local_download", _INVALID)
    if _check(path):
        raise WeightError("local_disk", _UNSAFE)
    part.replace(path)


async def fetch(http, repo: str, revision: str, files: dict[Path, File], progress: Callable[[str], None],
                check_snapshot: Callable | None) -> None:
    progress("Checking cached model files and disk space")
    pending = await _blocking(_inspect, files)
    if not pending:
        progress("Using verified cached model files offline")
    total = sum(item.size for item in files.values())
    done = total - sum(files[p].size - offset for p, offset in pending.items())

    def report(count: int) -> None:
        progress(f"Downloading model: {done + count:,} of {total:,} bytes")

    # Validate the small config and index before starting any multi-GB shard.
    for path, saved in pending.items():
        if check_snapshot and path.suffix == ".safetensors":
            progress("Checking model configuration and index")
            await _blocking(check_snapshot, files)
            check_snapshot = None
        done -= saved  # The transfer reports absolute offsets, including any resumed bytes.
        item = files[path]
        part = path.with_name(path.name + ".part")
        url = f"{_HUB}/{repo}/resolve/{revision}/{item.remote}"
        await _retry(_transfer, http, url, item, part, report)
        done += item.size
        progress(f"Verifying model: {done:,} of {total:,} bytes")
        await _blocking(_publish, part, path, item)
    if check_snapshot:
        progress("Checking model configuration and index")
        await _blocking(check_snapshot, files)
