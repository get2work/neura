"""Removal tests use only synthetic caches inside conftest's isolated home."""

import json
import os
import re
import struct
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from qwen_proxy import mlx_managed, mlx_support, mlx_worker, settings
from qwen_proxy.local import download, library, managed, removal, weights
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_weights import Hub

_REV = "a" * 40
_MODEL = "Small.Q4_K_M.gguf"
_GGUF = struct.pack("<4sIQQ", b"GGUF", 3, 2, 1) + b"fake weights"


@pytest.fixture(autouse=True)
def root(isolated_home, monkeypatch):
    for name in ("XDG_CACHE_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "NEURA_MODEL_DIRS"):
        monkeypatch.delenv(name, raising=False)
    assert settings.config_dir().parent == Path.home() == isolated_home
    return settings.config_dir() / "local-inference"


@pytest.fixture
async def model(root, monkeypatch):
    hub = Hub(root / "llama")
    monkeypatch.setattr(download.aiohttp, "ClientSession", hub)
    hub.config = Config(mode="managed", vision=True)
    hub.add("Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf", _GGUF)
    hub.add("mmproj-BF16.gguf", _GGUF)
    hub.add("Muse-Glimmer-1.5-30B-Q8_0.gguf", _GGUF)
    result = await hub.run()
    pin, = result.model.parent.parent.glob("*.json")
    row, = removal.managed_inventory(root)
    return SimpleNamespace(hub=hub, main=result.model, projector=result.projector, pin=pin, row=row, id=row["id"])


def _hf(repo="owner/Small"):
    folder = Path.home() / ".cache/huggingface/hub" / ("models--" + repo.replace("/", "--"))
    for version in (_REV, "b" * 40):
        snapshot = folder / "snapshots" / version
        snapshot.mkdir(parents=True)
        if repo in mlx_worker.MODELS:
            (snapshot / "config.json").write_bytes(b"{}")
            (snapshot / "tokenizer.json").write_bytes(b"{}")
            (snapshot / "model.safetensors").write_bytes(struct.pack("<Q", 2) + b"{}fake model weights")
        else:
            (snapshot / _MODEL).write_bytes(_GGUF)
    (folder / "refs").mkdir()
    (folder / "refs/main").write_bytes(_REV.encode())
    return folder


def _first():
    first, second = library.inventory()
    assert first["usable"] and second["usable"] and first["revision"] == _REV
    return first["id"]


def _link(path, to):
    try:
        path.symlink_to(os.path.relpath(to, path.parent), target_is_directory=to.is_dir())
    except OSError:
        pytest.skip("No permission to create symbolic links")


def _recovery(parent, plan):
    recovery, = parent.glob("Neura-Recovery-*")
    assert recovery.name in plan["scope"] and "undo" in plan["scope"]
    return recovery


def test_managed_selection_and_recovery(model, root):
    row = model.row
    assert row["source"] == "managed" and row["usable"] and row["removable"]
    assert re.fullmatch("[a-f0-9]{32}", model.id)
    config = Config().updated(row["settings"])
    assert config.vision and config.model_file == model.main.name and config.projector == "bf16"
    assert config.preset == model.hub.config.preset and not config.weights_id
    assert weights.cached(config, "llama", model.hub.root)
    runtime = model.hub.root / "runtime"
    runtime.mkdir()
    (runtime / "keep").touch()
    original = [model.main, model.projector, model.pin]
    data = [path.read_bytes() for path in original]
    plan = removal.plan(model.id)
    assert plan == removal.plan(model.id) and str(root) not in json.dumps(plan)
    assert plan["files"] == 3 and plan["bytes"] == sum(map(len, data))
    assert all(path.exists() for path in original)
    assert removal.remove(plan) == plan
    assert not removal.managed_inventory(root) and (runtime / "keep").is_file()
    recovery = _recovery(model.pin.parent, plan)
    assert [(recovery / path.relative_to(model.pin.parent)).read_bytes() for path in original] == data
    for item in recovery.iterdir():
        item.rename(model.pin.parent / item.name)
    assert weights.cached(config, "llama", model.hub.root)
    assert removal.managed_inventory(root)[0]["id"] == model.id


@pytest.mark.parametrize("engine", ["mlx", "vllm"])
async def test_managed_python(root, monkeypatch, engine):
    hub = Hub(root / engine)
    monkeypatch.setattr(download.aiohttp, "ClientSession", hub)
    hub.add("config.json", {}, git=True)
    hub.add("tokenizer.json", {}, git=True)
    hub.add("model.safetensors", b"test")
    result = await hub.run(engine)
    row, = removal.managed_inventory(root)
    assert weights.cached(Config().updated(row["settings"]), engine, hub.root)
    plan = removal.plan(row["id"])
    removal.remove(plan)
    assert plan["files"] == 4 and not result.model.exists()


@pytest.mark.parametrize("change", ["model", "pin", "extra", "hardlink", "forged", "duplicate"])
def test_changed_managed(model, change):
    plan = removal.plan(model.id)
    if change == "model":
        previous = model.main.stat()
        model.main.write_bytes(b"X" * previous.st_size)
        os.utime(model.main, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    elif change == "pin":
        model.pin.write_bytes(model.pin.read_bytes() + b" ")
    elif change == "extra":
        (model.projector.parent / "private.txt").touch()
    elif change == "hardlink":
        (Path.home() / "outside").hardlink_to(model.main)
    elif change == "forged":
        plan["scope"] = "one file"
    else:
        other = weights._pin(model.hub.root, model.row["repo"], "llama", model.row["quant"].lower(), _REV)
        other.write_bytes(model.pin.read_bytes())
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert model.pin.is_file() and model.projector.is_file() and model.main.is_file()


@pytest.mark.parametrize("change", [{"quant": "Q8_0"}, {"vision": False}])
async def test_new_shared_dependency_blocks_confirmation(model, root, change):
    plan = removal.plan(model.id)
    model.hub.config = replace(model.hub.config, **change)
    await model.hub.run()
    rows = removal.managed_inventory(root)
    assert len(rows) == 2 and all(row["usable"] and not row["removable"] for row in rows)
    with pytest.raises(ProviderError, match="shares"):
        removal.remove(plan)
    assert model.main.exists() and model.projector.exists()


def test_lease_between_steps(model):
    plan = removal.plan(model.id)
    fd = managed._lease(model.hub.root)
    try:
        with pytest.raises(ProviderError) as caught:
            removal.remove(plan)
        assert caught.value.code == "local_busy"
    finally:
        os.close(fd)
    assert model.main.exists()


def test_failure_rolls_back(model, monkeypatch):
    plan = removal.plan(model.id)
    rename = os.rename
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise PermissionError("sensitive path")
        return rename(*args, **kwargs)

    monkeypatch.setattr(os, "rename", fail_second)
    with pytest.raises(ProviderError) as caught:
        removal.remove(plan)
    assert len(calls) == 3 and "sensitive" not in str(caught.value)
    assert model.pin.exists() and model.main.exists() and model.projector.exists()
    assert not list(model.pin.parent.glob("Neura-Recovery-*"))


def test_trash_on_same_volume(model, monkeypatch):
    trash = Path.home() / ".Trash"
    trash.mkdir(mode=0o700)
    monkeypatch.setattr(removal, "sys", SimpleNamespace(platform="darwin"))
    plan = removal.plan(model.id)
    assert "Trash" in plan["scope"]
    removal.remove(plan)
    assert (_recovery(trash, plan) / model.pin.name).is_file()


def test_hub_all_revisions_atomic_and_no_space_claim(monkeypatch):
    folder = _hf()
    (folder / "snapshots" / _REV / "Small.Q8_0.gguf").write_bytes(_GGUF)
    (folder / "snapshots" / _REV / "README.md").write_bytes(b"# Model")
    (folder / "snapshots" / _REV / ".gitattributes").write_bytes(b"line")
    missing = folder / ".no_exist" / _REV / "missing.json"
    missing.parent.mkdir(parents=True)
    missing.touch()
    entries = library.inventory()
    assert len(entries) == 3 and all(entry["removable"] for entry in entries)
    plan = removal.plan(entries[0]["id"])
    assert plan["files"] == 7 and plan["bytes"] == len(_GGUF) * 3 + 40 + 7 + 4
    assert "all revisions" in plan["scope"] and "variants" in plan["scope"] and "not freed" in plan["scope"]
    assert str(Path.home()) not in json.dumps(plan)
    rename = os.rename
    calls = []

    def record(*args, **kwargs):
        calls.append(args)
        return rename(*args, **kwargs)

    monkeypatch.setattr(os, "rename", record)
    removal.remove(plan)
    assert len(calls) == 1 and not folder.exists()
    restored = _recovery(folder.parent, plan) / folder.name
    assert len(list(restored.glob("snapshots/*/*.gguf"))) == 3
    assert not library.inventory()


async def test_duplicate_hub_copies_identified_in_service_preview(monkeypatch):
    from shutil import copytree

    from qwen_proxy.local import service

    default = _hf()
    other = Path.home() / "private-path" / default.name
    copytree(default, other)
    monkeypatch.setenv("HF_HUB_CACHE", str(other.parent))
    monkeypatch.setattr(service, "read_layers", lambda: SimpleNamespace(winner=lambda key: (None, None)))
    settings.set_settings(settings.Settings())
    local = service.LocalService()
    rows = [row for row in library.inventory() if row["revision"] == _REV]
    assert [row["location"] for row in rows] == ["HF_HUB_CACHE", "Default Hub cache"]
    try:
        for row in rows:
            preview = await local.preview_removal(row["id"], "localhost")
            assert row["location"] in preview["scope"]
            assert "private-path" not in str((row, preview)) and str(Path.home()) not in preview["scope"]
        await local.remove(row["id"], "localhost", preview["offer"], confirm=True)
        assert other.is_dir() and not default.exists()
    finally:
        await local.close()


def test_deduplicate_internal_hub_links():
    folder = _hf()
    blob = folder / "blobs" / ("f" * 64)
    blob.parent.mkdir()
    blob.write_bytes(_GGUF)
    for snapshot in (folder / "snapshots").iterdir():
        _link(snapshot / "Small.Q8_0.gguf", blob)
    plan = removal.plan(library.inventory()[0]["id"])
    assert plan["bytes"] == len(_GGUF) * 3 + 40 and plan["files"] == 4
    removal.remove(plan)
    assert not folder.exists()


def test_hub_lock_held_or_stale(monkeypatch):
    folder = _hf()
    lock = folder.parent / ".locks" / folder.name / ("f" * 64 + ".lock")
    lock.parent.mkdir(parents=True)
    lock.touch()
    key = _first()
    plan = removal.plan(key)

    def acquire(fd):
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    with lock.open("r+b") as stream:
        acquire(stream.fileno())
        with pytest.raises(ProviderError):
            removal.plan(key)
        with pytest.raises(ProviderError):
            removal.remove(plan)
    rename = os.rename

    def while_locked(*args, **kwargs):
        with lock.open("r+b") as stream, pytest.raises(OSError):
            acquire(stream.fileno())
        return rename(*args, **kwargs)

    monkeypatch.setattr(os, "rename", while_locked)
    removal.remove(plan)
    assert not folder.exists() and lock.is_file()


@pytest.mark.parametrize("change", ["unexpected", "incomplete", "lock", "other_version", "unsafe_link", "linked_folder"])
def test_unapproved_hub_changes(change):
    folder = _hf()
    plan = removal.plan(_first())
    if change == "unexpected":
        (folder / "snapshots" / _REV / "private.txt").write_bytes(b"personal")
    elif change == "incomplete":
        (folder / "blobs").mkdir()
        (folder / "blobs" / ("f" * 64 + ".incomplete")).touch()
    elif change == "lock":
        locks = folder.parent / ".locks" / folder.name
        locks.mkdir(parents=True)
        (locks / "unknown.lock").touch()
    elif change == "other_version":
        (folder / "snapshots" / ("b" * 40) / _MODEL).write_bytes(_GGUF + b"!")
    else:
        outside = Path.home() / "outside"
        outside.mkdir()
        (outside / "data").write_bytes(_GGUF)
        if change == "unsafe_link":
            _link(folder / "snapshots" / _REV / "Other.gguf", outside / "data")
        else:
            _link(folder / "blobs", outside)
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert folder.is_dir()


def test_hub_rejects_assistant_or_engine_in_use(root, monkeypatch):
    repo = mlx_worker.MODELS[0]
    folder = _hf(repo)
    key = _first()
    plan = removal.plan(key)
    for lease in (mlx_managed._folder(), root / "vllm"):
        fd = managed._lease(lease)
        try:
            with pytest.raises(ProviderError):
                removal.remove(plan)
        finally:
            os.close(fd)
    monkeypatch.setattr(mlx_support.MLX, "snapshot", lambda: dict(mode="managed", state="starting", model=repo))
    with pytest.raises(ProviderError) as caught:
        removal.remove(plan)
    assert caught.value.code == "local_busy" and folder.exists()


@pytest.mark.parametrize("repo", mlx_worker.MODELS)
@pytest.mark.parametrize("active, alternate", [(".neura", ".qwen-proxy"), (".qwen-proxy", ".neura")])
def test_hub_alternate_assistant_lease(repo, active, alternate, monkeypatch):
    monkeypatch.setenv("NEURA_CONFIG", str(Path.home() / active / "config.env"))
    folder = _hf(repo)
    key = _first()
    helper = Path.home() / alternate / "mlx-vlm"
    plan = removal.plan(key)
    assert not helper.parent.exists()
    fd = managed._lease(helper)
    try:
        with pytest.raises(ProviderError) as caught:
            removal.remove(plan)
        assert caught.value.code == "local_busy" and folder.is_dir()
        with pytest.raises(ProviderError) as caught:
            removal.plan(key)
        assert caught.value.code == "local_busy"
    finally:
        os.close(fd)
    removal.remove(plan)
    assert not folder.exists()


def test_hub_helper_leases_held_through_move(monkeypatch):
    folder = _hf(mlx_worker.MODELS[0])
    helpers = [Path.home() / name / "mlx-vlm" for name in (".qwen-proxy", ".neura")]
    for helper in helpers:
        helper.mkdir(parents=True)
    plan = removal.plan(_first())
    assert all(not (helper / "lock").exists() for helper in helpers)
    rename = os.rename

    def while_locked(*args, **kwargs):
        for helper in helpers:
            with pytest.raises(ProviderError) as caught:
                os.close(managed._lease(helper))
            assert caught.value.code == "local_busy"
        return rename(*args, **kwargs)

    monkeypatch.setattr(os, "rename", while_locked)
    removal.remove(plan)
    assert not folder.exists()


def test_hub_skips_absent_alternate_and_rejects_redirect():
    other = Path.home() / ".neura"
    folder = _hf(mlx_worker.MODELS[0])
    removal.remove(removal.plan(_first()))
    assert not folder.exists() and not other.exists()
    folder = _hf(mlx_worker.MODELS[0])
    plan = removal.plan(_first())
    outside = Path.home() / "outside"
    (outside / "mlx-vlm").mkdir(parents=True)
    _link(other, outside)
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert folder.is_dir() and not (outside / "mlx-vlm/lock").exists()


def test_folder_and_path_input_are_never_removable():
    folder = Path.home() / "Models"
    folder.mkdir()
    (folder / _MODEL).write_bytes(_GGUF)
    row, = library.inventory()
    assert row["source"] == "folder" and row["usable"]
    for value in (row["id"], str(folder), "../../Models", "f" * 32, None, {}, 0):
        with pytest.raises(ProviderError):
            removal.plan(value)
        with pytest.raises(ProviderError):
            removal.remove({"id": value, "path": str(folder)})
    assert (folder / _MODEL).read_bytes() == _GGUF


def test_rejects_symlinked_root():
    folder = _hf()
    key = _first()
    hub = folder.parent
    outside = hub.with_name("outside")
    hub.rename(outside)
    _link(hub, outside)
    with pytest.raises(ProviderError):
        removal.plan(key)
    assert (outside / folder.name).is_dir()


def test_collision_does_not_replace_or_merge(model):
    plan = removal.plan(model.id)
    collision = model.pin.parent / ("Neura-Recovery-" + plan["stamp"][:16])
    collision.mkdir()
    (collision / "other").touch()
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert [p.name for p in collision.iterdir()] == ["other"] and model.pin.exists()


def test_recheck_hub_after_rename(monkeypatch):
    folder = _hf()
    plan = removal.plan(_first())
    rename = os.rename
    calls = []

    def change_during_move(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            (folder / "snapshots" / _REV / "README.md").write_bytes(b"new content")
        return rename(*args, **kwargs)

    monkeypatch.setattr(os, "rename", change_during_move)
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert len(calls) == 2 and (folder / "snapshots" / _REV / "README.md").read_bytes() == b"new content"


def test_malformed_pin_and_linked_managed_cache(model):
    plan = removal.plan(model.id)
    pin = model.pin.read_bytes()
    metadata = json.loads(pin)
    metadata["siblings"][0]["rfilename"] = "../../elsewhere.gguf"
    model.pin.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ProviderError):
        removal.remove(plan)
    model.pin.write_bytes(pin)
    plan = removal.plan(model.id)
    cache = model.pin.parent
    outside = Path.home() / "redirected"
    cache.rename(outside)
    _link(cache, outside)
    with pytest.raises(ProviderError):
        removal.remove(plan)
    assert (outside / model.pin.name).read_bytes() == pin


async def test_managed_service_confirm_and_replay(model, monkeypatch):
    from qwen_proxy.local import service

    monkeypatch.setattr(service, "read_layers", lambda: SimpleNamespace(winner=lambda key: (None, None)))
    settings.set_settings(settings.Settings())
    local = service.LocalService()
    preview = await local.preview_removal(model.id, "localhost")
    assert "stamp" not in preview and model.main.is_file()
    await local.remove(model.id, "localhost", preview["offer"], confirm=True)
    assert not model.main.exists() and _recovery(model.pin.parent, preview).is_dir()
    with pytest.raises(ProviderError):
        await local.remove(model.id, "localhost", preview["offer"], confirm=True)
