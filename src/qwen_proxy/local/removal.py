"""Preview a cache removal, then revalidate under the same leases as local inference."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter
from contextlib import ExitStack, suppress
from pathlib import Path

from .. import mlx_support, mlx_worker, settings
from ..providers.errors import ProviderError
from . import download, managed, runtimes, weights
from .config import Config, _ENGINES, _PRESETS, _REPO
from .install import InstallError, _check

_UNSAFE = "Cannot safely remove these weights. Check the cache and refresh the library."
_STALE = "The cache changed. Refresh the library and preview removal again."
_SHARED = "Another selection shares these weights, projector or download record."
_INCOMPLETE = "The model cache is incomplete or contains unexpected files."
_BUSY = "Stop local inference and the MLX assistant and finish downloads before removing weights."
_INVALID = (OSError, ValueError, KeyError, IndexError, TypeError, RecursionError, download.WeightError, InstallError)


def _require(condition, message: str = _UNSAFE) -> None:
    if not condition:
        raise ProviderError("local_removal", message, 409)


def _id(row: dict) -> str:
    return weights._key(json.dumps(["managed", row["engine"], row["repo"].lower(), row["revision"],
                                    row["quant"], row["files"]]))


def _settings(row: dict) -> dict:
    repo, engine = row["repo"], row["engine"]
    preset = next((k for k, p in _PRESETS.items() if p["models"].get(engine, "").lower() == repo.lower()), "custom")
    alias = re.sub("[^a-z0-9]+", "-", repo.lower())[:64].rstrip("-")
    if alias in _PRESETS:
        alias = "custom"
    return dict(mode="managed", engine=engine, preset=preset, alias=alias, model=repo, quant=row["quant"],
                model_file=row["files"][0] if engine == "llama" else "", revision=row["revision"],
                vision=bool(row["projector"]), projector=row["projector"] or "auto", weights_id="")


def _dependencies(row: dict):
    key = row["engine"], row["repo"].lower(), row["revision"]
    yield (*key, row["quant"])
    if row["projector"]:
        yield (*key, row["files"][-1])


def managed_inventory(root: Path) -> list[dict]:
    rows = weights.inventory(root)
    uses = Counter(key for row in rows for key in _dependencies(row))
    for row in rows:
        reason = "" if row["complete"] else _INCOMPLETE
        if any(uses[key] > 1 for key in _dependencies(row)):
            reason = _SHARED
        overrides = _settings(row)
        usable = row["complete"]
        try:
            Config().updated(overrides)
        except ProviderError:
            usable = False
        row.update(source="managed", id=_id(row), removable=not reason, usable=usable, settings=overrides,
                   reason=reason or ("" if usable else "Unsupported cached model settings."))
    return rows


def _directory(path: Path) -> os.stat_result:
    _require(path.is_absolute() and not path.anchor.startswith(("\\\\", "//")) and ".." not in path.parts)
    for parent in (*reversed(path.parents), path):
        _require(_check(parent, directory=True))
    info = path.lstat()
    if os.name == "posix":
        _require(info.st_uid == os.getuid() and not info.st_mode & 0o022)
    return info


def _children(path: Path, limit: int) -> list[Path]:
    found = []
    with os.scandir(path) as entries:
        for entry in entries:
            _require(len(found) < limit)
            found.append(path / entry.name)
    return sorted(found, key=str)


def _managed(root: Path, row: dict) -> tuple[Path, list[Path]]:
    _require(row["removable"], row["reason"])
    engine = row["engine"]
    cache = root / engine / "weights"
    _directory(cache)
    # Inventory is intentionally truncated and deduplicated. Check *all* pins for shared folders.
    references = Counter()
    remaining = 16 * 1024**2
    items = []
    count = 0
    for pin in _children(cache, 512):
        if not re.fullmatch(r"[a-f0-9]{32}\.json", pin.name):
            continue
        raw = weights._cached(None, pin)
        _require(raw and len(raw) <= remaining)
        remaining -= len(raw)
        info = weights._object(raw)
        _require(set(info) == {"id", "sha", "quant", "siblings", "selections"})
        selections = info["selections"]
        _require(isinstance(selections, list) and 0 < len(selections) <= weights._MAX_SELECTIONS)
        _require(all(isinstance(s, list) and len(s) == 2 and all(isinstance(v, str) for v in s) for s in selections))
        entries = list(weights._entries(engine, pin, info))
        _require(len(entries) == len(selections) and info["quant"] == info["quant"].lower())
        names = weights._manifest(info, info["id"])
        for candidate, (exact, preference) in zip(entries, selections):
            count += len(candidate["files"])
            _require(count <= 8192)
            choice = weights._Selection(info["id"], engine, info["quant"], info["sha"], exact, preference)
            files, _, _ = weights._layout(names, choice, info["sha"], cache)
            folders = {path.parent for path in files}
            references.update(folders)
            if _id(candidate) != row["id"]:
                continue
            _require(not items and len(entries) == 1, _SHARED)
            _require(candidate["complete"], _INCOMPLETE)
            for folder in folders:
                _require(folder.parent == cache and re.fullmatch(r"[a-f0-9]{32}(?:-vision)?", folder.name))
                _directory(folder)
                _require(all(path in files for path in _children(folder, len(files))))
            items = [pin, *sorted(folders)]
    _require(items, _STALE)
    _require(all(references[path] == 1 for path in items[1:]), _SHARED)
    return cache, items


def _assistant(repo: str) -> None:
    status = mlx_support.MLX.snapshot()
    if status["mode"] != "off" and status["model"].lower() == repo.lower():
        raise ProviderError("local_busy", _BUSY, 409)


def _locks(repo: Path, stack: ExitStack | None = None) -> dict:
    # Hub file locks often outlive the download. Hold them, never remove them.
    locks = repo.parent / ".locks" / repo.name
    found = {}
    if not _check(locks.parent, directory=True) or not _check(locks, directory=True):
        return found
    for path in _children(locks, 2048):
        _require(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?\.lock", path.name) and _check(path), _BUSY)
        info = path.lstat()
        _require(not info.st_size, _BUSY)
        found[path.name] = _signature(info)
        if stack is None:
            continue
        try:
            fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            stack.callback(os.close, fd)
            _require(_signature(os.fstat(fd)) == found[path.name], _BUSY)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ProviderError("local_busy", _BUSY, 409) from None
    return found


def _hub(entry) -> tuple[Path, list[Path]]:
    from . import library

    row, hub, folder = entry.row, entry.root, entry.repo_dir
    repo, revision = row["repo"], row["revision"]
    _require(row["source"] == "huggingface" and row["removable"])
    _require(_REPO.fullmatch(repo) and "--" not in repo and ".." not in repo and not repo.lower().endswith(".git"))
    _require(re.fullmatch("[0-9a-f]{40}", revision))
    _require(hub in library.hub_roots() and not Path.home().is_relative_to(hub) and hub != hub.parent)
    _require(folder == hub / ("models--" + repo.replace("/", "--")))
    _directory(hub)
    _directory(folder)
    snapshot = folder / "snapshots" / revision
    for path in (entry.model, entry.projector):
        if path is not None:
            _require(path.is_relative_to(snapshot) and ".." not in path.parts)
    _assistant(repo)
    return hub, [folder]


def _validate_hub_path(parts: tuple[str, ...], directory: bool) -> None:
    area, *tail = parts
    _require(area in ("blobs", "refs", "snapshots", ".no_exist"))
    if not tail:
        _require(directory)
        return
    _require(weights._safe_name(tail[-1]) and not tail[-1].endswith((".lock", ".incomplete", ".part")))
    if area == "blobs":
        _require(len(tail) == 1 and not directory and re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", tail[0]))
    elif area != "refs":
        _require(re.fullmatch("[a-f0-9]{40}", tail[0]))
        if not directory:
            _require(len(tail) > 1)
            name = tail[-1].lower()
            _require(area == ".no_exist" or name in {".gitattributes", "readme.md", "license", "license.txt",
                     "license.md", "notice", "chat_template.jinja", "merges.txt", "vocab.txt"}
                     or name.endswith((".gguf", ".safetensors", ".json", ".model", ".tiktoken", ".jinja", ".bin")))


def _signature(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid


def _snapshot(items: list[Path], hub: bool) -> tuple[str, int, int]:
    # Count physical files, not HF snapshot aliases. Never follow a link, even for sizing.
    digest = hashlib.sha256()
    device = items[0].parent.lstat().st_dev
    size = files = count = 0
    blobs, links = set(), set()
    pending = [(path, ()) for path in items]
    while pending:
        path, parts = pending.pop()
        count += 1
        _require(count <= 16384 and len(parts) <= 12)
        info = path.lstat()
        directory = stat.S_ISDIR(info.st_mode)
        _require(info.st_dev == device)
        if directory and os.name == "posix":
            _require(info.st_uid == os.getuid() and not info.st_mode & 0o022)
        if hub:
            if parts:
                _validate_hub_path(parts, directory)
            else:
                _require(directory)
        else:
            _require(len(parts) <= 1 and directory == (not parts and path.suffix != ".json"))
        # A rename can change ctime on the top-level objects, not on their members.
        record = (path.name, parts, _signature(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns if parts else 0)
        digest.update(json.dumps(record).encode())
        if stat.S_ISLNK(info.st_mode):
            _require(hub and len(parts) > 2 and parts[0] == "snapshots" and info.st_nlink == 1)
            link = Path(os.readlink(path))
            _require(link.parts == ("..",) * (len(parts) - 1) + ("blobs", link.name))
            digest.update(link.name.encode())
            links.add(link.name)
        elif directory:
            _require(_check(path, directory=True))
            remaining = 16384 - count - len(pending)
            pending.extend((child, (*parts, child.name)) for child in _children(path, remaining))
        else:
            _require(_check(path))
            if hub and parts[0] == "blobs":
                blobs.add(path.name)
            if hub and parts[0] == ".no_exist":
                _require(info.st_size == 0)
            # Bind the exact pin and small metadata, without rereading multi-GB tensors.
            with open(path, "rb", opener=download._opener) as stream:
                opened = os.fstat(stream.fileno())
                _require(os.path.samestat(info, opened) and opened.st_nlink == 1)
                if parts:
                    # On Windows only the open handle may report change time instead of birth time.
                    digest.update(str(opened.st_ctime_ns).encode())
                if not parts or info.st_size <= 4096:
                    data = stream.read(min(info.st_size, download._METADATA) + 1)
                    _require(len(data) == info.st_size)
                    digest.update(hashlib.sha256(data).digest())
                    if hub and parts[0] == "refs":
                        _require(re.fullmatch(rb"[a-f0-9]{40}\r?\n?", data))
                else:
                    _require(not hub or parts[0] != "refs")
            size += info.st_size
            files += 1
    _require(links <= blobs and files)
    return digest.hexdigest(), size, files


def _destination(cache: Path) -> Path:
    trash = Path.home() / ".Trash"
    if sys.platform == "darwin":
        try:
            if _directory(trash).st_dev == cache.lstat().st_dev and os.access(trash, os.W_OK | os.X_OK | os.R_OK):
                return trash
        except (OSError, InstallError, ProviderError):
            pass
    return cache


def _preview(row: dict, cache: Path, items: list[Path]) -> tuple[dict, Path, str, str]:
    hub = row["source"] == "huggingface"
    snapshot, size, files = _snapshot(items, hub)
    destination = _destination(cache)
    stamp = hashlib.sha256(json.dumps([str(cache), _signature(cache.lstat()), snapshot,
                                      str(destination), _signature(destination.lstat()),
                                      [path.lstat().st_ctime_ns for path in items]]).encode()).hexdigest()
    name = "Neura-Recovery-" + stamp[:16]
    if hub:
        scope = "Entire Hugging Face repository, including all revisions, variants and blobs shared with other apps."
        scope += f" Location: {row['location']}."
        original = "Hugging Face hub cache"
    else:
        scope = "Selected model, its private projector if present, and download record. No runtime."
        original = row["engine"] + " weights cache"
    where = "Trash" if destination != cache else "the " + original
    scope += (f" Move to {name} in {where}. To undo, quit Neura and move its contents back into the original "
              f"{original} without overwriting files. Space is not freed until you permanently delete the recovery folder.")
    return dict(id=row["id"], source=row["source"], repo=row["repo"], revision=row["revision"],
                bytes=size, files=files, stamp=stamp, scope=scope), destination, name, snapshot


def _handle(stack: ExitStack, path: Path) -> int | None:
    if os.name == "nt":
        _directory(path)
        return None
    # Keep parent directories pinned through the moves, even if their names are replaced.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = None
    for part in path.parts:
        fd = os.open(part, flags, dir_fd=fd)
        stack.callback(os.close, fd)
    _require(_signature(os.fstat(fd)) == _signature(_directory(path)))
    return fd


def _move(cache: Path, items: list[Path], destination: Path, name: str, locks: dict | None, snapshot: str) -> None:
    target = destination / name
    hub = locks is not None
    with ExitStack() as stack:
        source = _handle(stack, cache)
        original = _signature(cache.lstat())
        parent = source if destination == cache else _handle(stack, destination)
        if parent is None:
            target.mkdir(mode=0o700)
        else:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        recovery = _handle(stack, target)
        created = _signature(target.lstat())
        moved = []
        try:
            if hub:
                _require(_locks(items[0]) == locks, _BUSY)
            for item in items:
                if source is None:
                    _require(_signature(_directory(cache)) == original and _signature(_directory(target)) == created)
                    item.rename(target / item.name)
                else:
                    os.rename(item.name, item.name, src_dir_fd=source, dst_dir_fd=recovery)
                moved.append(item)
            _require(_snapshot([target / p.name for p in moved], hub)[0] == snapshot, _STALE)
            if hub:
                _require(_locks(items[0]) == locks, _BUSY)
        except Exception:
            failed = False
            for item in reversed(moved):
                try:
                    if source is None:
                        _require(_signature(_directory(cache)) == original and _signature(_directory(target)) == created)
                        (target / item.name).rename(item)
                    else:
                        try:
                            os.stat(item.name, dir_fd=source, follow_symlinks=False)
                        except FileNotFoundError:
                            os.rename(item.name, item.name, src_dir_fd=recovery, dst_dir_fd=source)
                        else:
                            failed = True
                except (OSError, ProviderError, InstallError):
                    failed = True
            _require(not failed, f"Move interrupted. Check {name} and restore any moved items without overwriting files.")
            # Leave the recovery name available for retry after a full rollback.
            with suppress(OSError, InstallError, ProviderError):
                if parent is None:
                    if _signature(_directory(target)) == created:
                        target.rmdir()
                elif _signature(os.stat(name, dir_fd=parent, follow_symlinks=False)) == created:
                    os.rmdir(name, dir_fd=parent)
            raise


def _lease(stack: ExitStack, root: Path, execute: bool, *, helpers: list[os.stat_result] | None = None) -> None:
    if helpers is not None:
        _require(runtimes._local(root))
    for path in (*reversed(root.parents), root):
        if not _check(path, directory=True):
            if not execute or helpers is not None:
                return
            break
    if helpers is not None:
        info = _directory(root)
        # Different spellings can name the same helper on a case-insensitive volume.
        if any(os.path.samestat(info, other) for other in helpers):
            return
        helpers.append(info)
    if _check(root / "lock") or execute:
        stack.callback(os.close, managed._lease(root))


def _operation(id: str, confirmation: dict | None = None) -> dict:
    _require(isinstance(id, str) and re.fullmatch("[0-9a-f]{32}", id))
    execute = confirmation is not None
    root = settings.config_dir().absolute() / "local-inference"
    with ExitStack() as stack:
        locks = None
        row = next((row for row in managed_inventory(root) if row["id"] == id), None)
        if row:
            _lease(stack, root / row["engine"], execute)
            _assistant(row["repo"])
            cache, items = _managed(root, row)
        else:
            from . import library

            entry = library.resolve(id)
            row = entry.row
            _require(row["id"] == id)
            cache, items = _hub(entry)
            for engine in _ENGINES:
                _lease(stack, root / engine, execute)
            if row["repo"].lower() in {repo.lower() for repo in mlx_worker.MODELS}:
                helpers = []
                for helper in runtimes._helpers():
                    _lease(stack, helper, execute, helpers=helpers)
            _assistant(row["repo"])
            locks = _locks(items[0], stack)
        preview, destination, name, snapshot = _preview(row, cache, items)
        if execute:
            _require(preview == confirmation, _STALE)
            _move(cache, items, destination, name, locks, snapshot)
        return preview


def plan(id: str) -> dict:
    """Resolve only opaque inventory IDs. No paths cross the API boundary."""
    try:
        return _operation(id)
    except _INVALID:
        raise ProviderError("local_removal", _UNSAFE, 409) from None


def remove(plan: dict) -> dict:
    """Called with the server's saved preview once its single-use confirmation is consumed."""
    _require(isinstance(plan, dict))
    try:
        return _operation(plan.get("id"), plan)
    except _INVALID:
        raise ProviderError("local_removal", _UNSAFE, 409) from None
