"""Official llama.cpp binaries, verified against GitHub release asset digests."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
import threading
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import aiohttp
from yarl import URL

from .install import InstallError, _blocking, _check

_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases"
_DOWNLOAD = "https://github.com/ggml-org/llama.cpp/releases/download"
_METADATA = 2 * 1024**2
_DOWNLOAD_LIMIT = 768 * 1024**2
_EXPANDED = 1536 * 1024**2
_CHUNK = 256 * 1024
_CUDA = "win-cuda-12.4-x64.zip"
_VULKAN = "win-vulkan-x64.zip"
_CPU = "win-cpu-x64.zip"
_LINUX_CUDA = "ubuntu-cuda-12.8-x64.tar.gz"
_MAC = "macos-arm64.tar.gz"
_BUILDS = {
    "win32": {"cpu": _CPU, "vulkan": _VULKAN, "cuda": _CUDA},
    "linux": {"cpu": "ubuntu-x64.tar.gz", "vulkan": "ubuntu-vulkan-x64.tar.gz", "cuda": _LINUX_CUDA,
              "rocm": "ubuntu-rocm-10.0-x64.tar.gz"},
    "darwin": {"metal": _MAC, "cpu": _MAC},
}
_DOWNLOAD_ERROR = "Could not download the llama.cpp release. Check your connection and retry."
_LIBRARY = re.compile(r"lib[A-Za-z0-9_.+-]+(?:\.dylib|\.so(?:\.[0-9]+)*)")
_MISSING = "No compatible verified llama.cpp build on GitHub. Try another accelerator or retry later."
_INVALID = "The llama.cpp archive is invalid or unsafe."


@dataclass(frozen=True)
class _Asset:
    url: str
    size: int
    digest: str


async def _fetch(http: aiohttp.ClientSession, url: str, out: BinaryIO, limit: int,
                 progress: Callable[[str], None] | None = None) -> None:
    target = URL(url)
    offset = out.tell()
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    for attempt in range(2):
        async with http.get(target, allow_redirects=False, headers=headers) as response:
            if attempt == 0 and response.status == 302 and url.startswith(_DOWNLOAD + "/"):
                # Preserve the signed query exactly. Never follow redirects from the API.
                target = URL(response.headers["Location"], encoded=True)
                if target.scheme == "https" and target.raw_authority == "release-assets.githubusercontent.com":
                    continue
            if response.status in (408, 429, 500, 502, 503, 504):
                raise aiohttp.ClientConnectionError()
            if response.headers.get("Content-Encoding", "identity") != "identity":
                break
            if response.status == 200:
                # Some CDNs ignore Range. Never append a second complete copy.
                out.seek(0)
                out.truncate()
            elif not (offset and response.status == 206 and
                      response.headers.get("Content-Range") == f"bytes {offset}-{limit - 1}/{limit}"):
                break
            last = 0.0
            async for chunk in response.content.iter_chunked(_CHUNK):
                if out.tell() + len(chunk) > limit:
                    raise InstallError("The llama.cpp download exceeded its size limit.", "local_download")
                out.write(chunk)
                if progress and (time.monotonic() - last > 1 or out.tell() == limit):
                    last = time.monotonic()
                    progress(f"Downloading llama.cpp: {out.tell() * 100 // limit}% ({out.tell()} / {limit} bytes)")
            return
    raise InstallError(_DOWNLOAD_ERROR, "local_download")


async def _retry(http: aiohttp.ClientSession, url: str, out: BinaryIO, limit: int,
                 progress: Callable[[str], None] | None = None) -> None:
    for attempt in range(3):
        try:
            await _fetch(http, url, out, limit, progress)
            if progress and out.tell() != limit:
                raise aiohttp.ClientPayloadError()
            return
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == 2:
                raise InstallError(_DOWNLOAD_ERROR, "local_download") from None
            if progress:
                progress("Download interrupted. Retrying llama.cpp…")
            else:
                out.seek(0)
            await asyncio.sleep(2 ** attempt)


async def _metadata(http: aiohttp.ClientSession, path: str):
    out = io.BytesIO()
    await _retry(http, _API + path, out, _METADATA)
    return json.loads(out.getvalue())


def _number(release: dict) -> int:
    tag = release.get("tag_name")
    if (release.get("draft") is False and isinstance(release.get("prerelease"), bool)
            and release.get("published_at") and isinstance(tag, str) and re.fullmatch(r"b[0-9]{4,9}", tag)):
        return int(tag[1:])
    return 0


def backend(accelerator: str) -> str:
    if accelerator == "auto":
        accelerator = "cpu"  # Never infer usable acceleration from installed libraries.
    if accelerator not in _BUILDS.get(sys.platform, {}):
        raise InstallError("No llama.cpp accelerator of this type for this platform.", "local_accelerator")
    return sys.platform + ":" + accelerator


def _assets(release: dict, build: str) -> list[_Asset]:
    tag = release["tag_name"]
    names = [f"llama-{tag}-bin-{build}"]
    if build == _CUDA:
        names.append("cudart-llama-bin-" + build)
    elif build == _LINUX_CUDA:
        names.append("cudart-" + names[0])
    result = []
    for name in names:
        matches = [a for a in release.get("assets", []) if a.get("name") == name]
        if len(matches) != 1:
            return []
        url = f"{_DOWNLOAD}/{tag}/{name}"
        asset, = matches
        size, digest = asset.get("size"), asset.get("digest")
        if (asset.get("state") != "uploaded" or asset.get("browser_download_url") != url
                or type(size) is not int or not 0 < size <= _DOWNLOAD_LIMIT
                or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
            raise InstallError(_MISSING, "local_build")
        result.append(_Asset(url, size, digest))
    return result


async def _release(http: aiohttp.ClientSession, build: str, minimum: int) -> tuple[str, bool, list[_Asset]]:
    latest = await _metadata(http, "/latest")
    if (latest.get("draft") is False and latest.get("prerelease") is False and latest.get("published_at")):
        # Semver releases point to the numbered binaries built from the same commit.
        if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", latest.get("tag_name") or ""):
            link = re.search(r"\*\*Nightly build:\*\* \[(b[0-9]{4,9})\]"
                             r"\(https://github\.com/ggml-org/llama\.cpp/releases/tag/\1\)", latest.get("body") or "")
            if link and int(link[1][1:]) >= minimum:
                pinned = await _metadata(http, "/tags/" + link[1])
                if (pinned.get("tag_name") != link[1] or not _number(pinned) or not latest.get("target_commitish")
                        or pinned.get("target_commitish") != latest["target_commitish"]):
                    raise InstallError(_MISSING, "local_build")
                latest = pinned
        if _number(latest) >= max(minimum, 1) and (assets := _assets(latest, build)):
            return latest["tag_name"], False, assets
    recent = await _metadata(http, "?per_page=5")
    eligible = (r for r in recent if _number(r) >= max(minimum, 1))
    for release in sorted(eligible, key=lambda r: (r["prerelease"], -_number(r))):
        if assets := _assets(release, build):
            return release["tag_name"], release["prerelease"], assets
    raise InstallError(_MISSING, "local_build")


def _name(path: str, folder: str) -> str:
    parts = path.removesuffix("/").split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.+-]{0,160}", p) or p.endswith(".")
           or re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", p) for p in parts):
        raise InstallError(_INVALID)
    if len(parts) == 1 or (len(parts) == 2 and parts[0] == folder):
        return parts[-1]
    return ""  # e.g. nested licenses; never create directories from archive paths


def _copy(stop: threading.Event, source: BinaryIO, target: Path, size: int) -> None:
    with target.open("xb") as dest:
        while size > 0:
            if stop.is_set():
                raise InstallError("Installation cancelled.")
            chunk = source.read(min(size, _CHUNK))
            if not chunk:
                raise InstallError(_INVALID)
            dest.write(chunk)
            size -= len(chunk)


def _unzip(stop: threading.Event, archive: Path, slot: Path, tag: str) -> None:
    budget = _EXPANDED
    with zipfile.ZipFile(archive) as z:
        if len(z.filelist) > 1024:
            raise InstallError(_INVALID)
        for item in z.filelist:
            name = _name(item.orig_filename, "llama-" + tag)
            kind = stat.S_IFMT(item.external_attr >> 16)
            budget -= item.file_size
            if (budget < 0 or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or item.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise InstallError(_INVALID)
            if not item.is_dir() and (name == "llama-server.exe" or name.lower().endswith(".dll")):
                with z.open(item) as source:
                    _copy(stop, source, slot / name, item.file_size)


def _untar(stop: threading.Event, archive: Path, slot: Path, folder: str) -> None:
    aliases = {}
    libraries = set()
    budget = _EXPANDED
    with gzip.open(archive) as raw, tarfile.open(fileobj=raw, mode="r|") as tar:
        for index, item in enumerate(tar):
            name = _name(item.name, folder)
            budget -= item.size
            if index >= 1024 or item.size < 0 or budget < 0 or item.issparse() or stop.is_set():
                raise InstallError(_INVALID)
            if item.isdir():
                continue
            if item.issym() and _LIBRARY.fullmatch(name) and _LIBRARY.fullmatch(item.linkname):
                aliases[name] = item.linkname
            elif not item.isfile():
                raise InstallError(_INVALID)
            elif name == "llama-server" or _LIBRARY.fullmatch(name):
                with tar.extractfile(item) as source:
                    _copy(stop, source, slot / name, item.size)
                libraries.add(name)
    # CMake ships SONAME symlinks. Materialize aliases only from verified sibling files.
    for name, target in aliases.items():
        for _ in range(4):
            if target not in aliases:
                break
            target = aliases[target]
        if target not in libraries:
            raise InstallError(_INVALID)
        size = (slot / target).stat().st_size
        budget -= size
        if budget < 0:
            raise InstallError(_INVALID)
        with (slot / target).open("rb") as source:
            _copy(stop, source, slot / name, size)


def _digest(stop: threading.Event, path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while not stop.is_set() and (chunk := source.read(_CHUNK)):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


async def _download(http: aiohttp.ClientSession, root: Path, asset: _Asset, progress: Callable[[str], None]) -> Path:
    # Outside the staging slot so cancellation and shutdown preserve a resumable prefix.
    path = root / (".llama-" + asset.digest[7:] + ".part")
    mode = "r+b" if _check(path) else "x+b"
    with path.open(mode) as out:
        size = out.seek(0, os.SEEK_END)
        if size < asset.size:
            await _retry(http, asset.url, out, asset.size, progress)
    if path.stat().st_size != asset.size or await _blocking(_digest, path) != asset.digest:
        path.unlink()
        raise InstallError("The llama.cpp download failed SHA-256 or size verification.", "local_download")
    return path


async def _archives(slot: Path, progress: Callable[[str], None], build: str, minimum: int):
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)
    async with aiohttp.ClientSession(trust_env=False, auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                                     headers={"Accept-Encoding": "identity"}, timeout=timeout) as http:
        tag, preview, assets = await _release(http, build, minimum)
        archives = []
        for asset in assets:
            kind = "prerelease " if preview else ""
            progress(f"Downloading llama.cpp {kind}{tag} ({build})")
            archives.append(await _download(http, slot.parent, asset, progress))
        return tag, preview, archives


async def install(slot: Path, progress: Callable[[str], None], backend: str, minimum: int,
                  install_timeout: int, download_timeout: int) -> tuple[str, bool]:
    progress("Checking official llama.cpp releases")
    build = _BUILDS[sys.platform][backend.split(":")[1]]
    try:
        tag, preview, archives = await asyncio.wait_for(_archives(slot, progress, build, minimum), download_timeout)
    except (asyncio.TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError, AttributeError):
        raise InstallError(_DOWNLOAD_ERROR, "local_download") from None
    progress(f"Unpacking verified llama.cpp {tag}")
    await asyncio.wait_for(_blocking(_unpack, archives, slot, tag, build), install_timeout)
    for archive in archives:
        archive.unlink()
    return tag, preview


def _unpack(stop: threading.Event, archives: list[Path], slot: Path, tag: str, build: str) -> None:
    windows = build.endswith(".zip")
    for index, archive in enumerate(archives):
        if windows:
            _unzip(stop, archive, slot, tag)
        else:
            folder = f"cudart-llama-{tag}-bin-{build[:-7]}" if index else "llama-" + tag
            _untar(stop, archive, slot, folder)
    server = slot / ("llama-server.exe" if windows else "llama-server")
    required = [server]
    if build == _CUDA:
        dlls = ("ggml-cuda.dll", "cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll")
        required.extend(slot / name for name in dlls)
    elif build == _LINUX_CUDA:
        libs = ("libggml-cuda.so", "libcudart.so.12", "libcublas.so.12", "libcublasLt.so.12")
        required.extend(slot / name for name in libs)
    elif "rocm" in build:
        required.append(slot / "libggml-hip.so")
    elif "vulkan" in build:
        required.append(slot / ("ggml-vulkan.dll" if windows else "libggml-vulkan.so"))
    if not all(p.is_file() and p.stat().st_size for p in required):
        raise InstallError("The llama.cpp release is incomplete.", "local_build")
    server.chmod(0o700)
