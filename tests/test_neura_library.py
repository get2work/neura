"""Local-only discovery, selection and offline reuse with tiny synthetic checkpoints."""

import hashlib
import json
import os
import re
import struct
from dataclasses import replace

import pytest

from qwen_proxy.local import download, library
from qwen_proxy.local.config import Config
from qwen_proxy.local.download import WeightError
from qwen_proxy.mlx_worker import MODELS

_REV = "a" * 40
_QWEN4 = "mlx-community/Qwen4-35B-A3B-4bit"


def gguf():
    return struct.pack("<4sIQQ", b"GGUF", 3, 1, 1) + bytes(128)


def tensors():
    header = b'{"weight":{"dtype":"F32","shape":[1],"data_offsets":[0,4]}}'.ljust(64)
    return struct.pack("<Q", len(header)) + header + bytes(4)


@pytest.fixture(autouse=True)
def isolated(isolated_home, monkeypatch):
    for key in ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME", "NEURA_MODEL_DIRS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(download.aiohttp, "ClientSession", lambda **kw: pytest.fail("no network"))


def snapshot(hub, repo=MODELS[0], revision=_REV):
    directory = hub / ("models--" + repo.replace("/", "--")) / "snapshots" / revision
    directory.mkdir(parents=True)
    return directory


def symlink(path, target, *, folder=False):
    try:
        path.symlink_to(target, target_is_directory=folder)
    except OSError:
        pytest.skip("Cannot create symbolic links")


def blob(directory, name, data, *, git=False):
    digest = (hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False) if git else hashlib.sha256(data))
    target = directory.parent.parent / "blobs" / digest.hexdigest()
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(data)
    path = directory / name
    path.parent.mkdir(exist_ok=True)
    symlink(path, os.path.relpath(target, path.parent))
    return target


def mlx(directory, *, links=False):
    data = {"config.json": b'{"model_type":"qwen3_5","quantization":{"bits":4}}', "tokenizer.json": b"{}",
            "tokenizer_config.json": b"{}", "chat_template.jinja": b"template", "preprocessor_config.json": b"{}",
            "processor_config.json": b"{}", "video_preprocessor_config.json": b"{}", "vocab.json": b"{}",
            "model.safetensors.index.json": b'{"weight_map":{"weight":"model.safetensors"}}',
            "model.safetensors": tensors(), "README.md": b"docs", ".gitattributes": b"git"}
    for name, body in data.items():
        if links:
            blob(directory, name, body, git=name.endswith(".json"))
        else:
            (directory / name).write_bytes(body)
    return data


@pytest.mark.parametrize("repo", [*MODELS, _QWEN4])
@pytest.mark.parametrize("links", [False, True])
async def test_default_mac_cache_read_only_and_explicit_selection(isolated_home, repo, links):
    hub = isolated_home / ".cache/huggingface/hub"
    assert not library.inventory() and not hub.exists()
    directory = snapshot(hub, repo)
    files = mlx(directory, links=links)
    before = list(hub.rglob("*"))
    row, = library.inventory()
    assert row["complete"] and row["usable"] and row["removable"] and not row["reason"]
    assert row["source"] == "huggingface" and row["engine"] == "mlx" and row["repo"] == repo
    assert row["revision"] == _REV and re.fullmatch("[a-f0-9]{32}", row["id"])
    assert row["bytes"] == sum(len(files[name]) for name in row["files"]) and row["quant"] == "4bit"
    assert "verified" not in row and str(isolated_home) not in str(row)
    assert library.inventory() == [row]
    config = Config().updated(row["settings"])
    assert config.preset == ("qwen4-35b-a3b" if repo == _QWEN4 else "custom")
    assert config.resolve("mlx") == repo and config.weights_id == row["id"]
    entry = library.resolve(config.weights_id)
    assert entry.root == hub and entry.repo_dir == directory.parent.parent
    result = await library.prepare(config, "mlx")
    assert entry.model == result.model == directory and result.projector is None
    assert result.revision == _REV and result.files == tuple(row["files"])
    assert list(hub.rglob("*")) == before


def test_all_cache_roots_deduplicate_and_ignore_invalid(monkeypatch, isolated_home):
    roots = []
    for index, (key, suffix) in enumerate([("HF_HUB_CACHE", ""), ("HUGGINGFACE_HUB_CACHE", ""),
                                           ("HF_HOME", "hub"), ("XDG_CACHE_HOME", "huggingface/hub")]):
        base = isolated_home / str(index)
        monkeypatch.setenv(key, str(base))
        roots.append(base / suffix)
        mlx(snapshot(roots[-1]))
    mlx(snapshot(roots[0], revision="main"))
    mlx(snapshot(roots[0], repo="foo/invalid..name"))
    assert library.hub_roots() == roots
    rows = library.inventory()
    assert len({row["id"] for row in rows}) == 4
    assert [row["location"] for row in rows] == ["HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"]
    monkeypatch.setenv("HUGGINGFACE_HUB_CACHE", str(roots[0]))
    assert [row["location"] for row in library.inventory()] == ["HF_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME"]


async def test_split_gguf_quant_projector_checksums_and_stale(isolated_home):
    repo = "unsloth/Qwen4-35B-A3B-GGUF"
    directory = snapshot(isolated_home / ".cache/huggingface/hub", repo)
    names = [f"UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-{i:05d}-of-00002.gguf" for i in (1, 2)]
    blob(directory, names[0], gguf())
    incomplete, = library.inventory()
    assert not incomplete["complete"] and not incomplete["usable"] and incomplete["reason"]
    with pytest.raises(WeightError):
        await library.prepare(Config().updated(incomplete["settings"]), "llama")
    second = blob(directory, names[1], gguf() + b"second")
    blob(directory, "mmproj-BF16.gguf", gguf() + b"projector")
    blob(directory, "draft-Q8_0.gguf", gguf() + b"draft")
    row, = library.inventory()
    assert row["files"] == [*names, "mmproj-BF16.gguf"] and row["quant"] == "UD-Q4_K_M"
    config = Config().updated(row["settings"])
    assert config.vision and config.projector == "bf16" and config.model_file == names[0]
    result = await library.prepare(config, "llama")
    assert result.model == directory / names[0] and result.projector == directory / "mmproj-BF16.gguf"
    second.write_bytes(gguf() + b"broken")
    with pytest.raises(WeightError):
        await library.prepare(config, "llama")
    changed, = library.inventory()
    assert changed["usable"]  # Only explicit use reads the entire blob.
    with pytest.raises(WeightError, match="checksum"):
        await library.prepare(Config().updated(changed["settings"]), "llama")


@pytest.mark.parametrize("location", ["Models", ".lmstudio/models/owner/model", "admin"])
async def test_folder_is_never_removable_and_cannot_redirect(location, isolated_home, monkeypatch):
    directory = isolated_home / location
    directory.mkdir(parents=True)
    if location == "admin":
        monkeypatch.setenv("NEURA_MODEL_DIRS", os.pathsep.join([str(isolated_home / "other"), str(directory)]))
    file = directory / "Tiny.Q4_K_M.gguf"
    file.write_bytes(gguf())
    row, = library.inventory()
    assert row["source"] == "folder" and row["usable"] and not row["removable"]
    assert row["location"] == {"Models": "Models", ".lmstudio/models/owner/model": "LM Studio",
                               "admin": "NEURA_MODEL_DIRS #2"}[location]
    assert row["quant"] == "Q4_K_M" and re.fullmatch("[a-f0-9]{40}", row["revision"])
    config = Config().updated(row["settings"])
    assert (await library.prepare(config, "llama")).model == file
    for changes in (dict(engine="mlx"), dict(weights_id=""), dict(model="other/model"), dict(quant="Q6_K"),
                    dict(revision="b" * 40), dict(vision=True), dict(projector="bf16"), dict(model_file="other.gguf")):
        altered = replace(config, **changes)
        assert not library.matches(altered, row)
        with pytest.raises(WeightError):
            await library.prepare(altered, "llama")
    with pytest.raises(WeightError):
        await library.prepare(config, "mlx")
    file.write_bytes(gguf() + b"changed")
    for key in (row["id"], str(file), "../model", "", "f" * 32):
        with pytest.raises(WeightError) as caught:
            library.resolve(key)
        assert str(directory) not in str(caught.value)


@pytest.mark.parametrize("extra,body", [
    ("config.json", b'{"text_config":{"auto_map":{"AutoConfig":"custom.py"}}}'),
    ("tokenizer_config.json", b'{"tokenizer_file":"../outside"}'),
    ("model.safetensors.index.json", b'{"weight_map":{"x":"../other"}}'),
    ("tokenizer.json", b""), ("config.json", b"["), ("model.safetensors", b"not a model"),
    ("custom.py", b'raise RuntimeError'), ("pytorch_model.bin", b"unsafe"), ("extra.safetensors", tensors()),
])
async def test_malformed_or_unsafe_never_loads(isolated_home, extra, body):
    directory = snapshot(isolated_home / ".cache/huggingface/hub")
    mlx(directory)
    good, = library.inventory()
    (directory / extra).write_bytes(body)
    assert not any(row["usable"] for row in library.inventory())
    with pytest.raises(WeightError):
        await library.prepare(Config().updated(good["settings"]), "mlx")


@pytest.mark.parametrize("mode", ["outside", "indirect", "hardlink", "folder", "symlink_dir", "dangling"])
def test_reject_links_other_than_direct_blob(isolated_home, mode):
    directory = snapshot(isolated_home / ".cache/huggingface/hub", "owner/Tiny")
    outside = isolated_home / ("a" * 64)
    outside.write_bytes(gguf())
    path = directory / "Tiny-Q8_0.gguf"
    if mode == "indirect":
        target = directory.parent.parent / "blobs" / outside.name
        target.parent.mkdir()
        symlink(target, outside)
        symlink(path, target)
    elif mode == "hardlink":
        os.link(outside, path)
    elif mode == "symlink_dir":
        (isolated_home / "Tiny-Q8_0.gguf").write_bytes(gguf())
        symlink(directory / "Q8_0", isolated_home, folder=True)
    elif mode == "folder":
        models = isolated_home / "Models"
        models.mkdir()
        symlink(models / path.name, outside)
    else:
        symlink(path, outside if mode == "outside" else "../../blobs/" + "f" * 64)
    assert not any(row["usable"] or row["removable"] for row in library.inventory())


async def test_sharded_vllm_and_mlx_folder(isolated_home):
    directory = isolated_home / "Models/owner/Example"
    directory.mkdir(parents=True)
    mlx(directory)
    assert library.inventory()[0]["engine"] == "mlx"
    (directory / "config.json").write_bytes(b'{"model_type":"qwen4_moe"}')
    (directory / "model.safetensors").unlink()
    names = [f"model-{i:05d}-of-00002.safetensors" for i in (1, 2)]
    for name in names:
        (directory / name).write_bytes(tensors())
    assert not library.inventory()[0]["usable"]
    (directory / "model.safetensors.index.json").write_text(json.dumps({"weight_map": dict(enumerate(names))}))
    row, = library.inventory()
    assert row["engine"] == "vllm" and row["usable"]
    assert (await library.prepare(Config().updated(row["settings"]), "vllm")).model == directory


def test_bounded_invalid_header_and_extra_hub_data(isolated_home, monkeypatch):
    directory = snapshot(isolated_home / ".cache/huggingface/hub", "owner/model")
    (directory / "bad.gguf").write_bytes(b"GGUF" + bytes(64))
    (directory / "model-Q4_0.gguf").write_bytes(gguf())
    (directory.parent.parent / "notes.txt").write_text("personal")
    bad, good = library.inventory()
    assert not bad["usable"] and good["usable"] and not good["removable"]
    monkeypatch.setattr(library.weights, "_MAX_SELECTIONS", 1)
    assert library.inventory() == [bad]


def test_mac_negative_cache_and_older_partial_revision(isolated_home):
    hub = isolated_home / ".cache/huggingface/hub"
    current = snapshot(hub)
    mlx(current)
    previous = snapshot(hub, revision="b" * 40)
    (previous / "config.json").write_bytes(b"{}")
    repo = current.parent.parent
    (repo / "refs").mkdir()
    (repo / "refs/main").write_text(_REV)
    markers = repo / ".no_exist" / _REV
    markers.mkdir(parents=True)
    marker = markers / "adapter_config.json"
    marker.touch()
    row, = library.inventory()
    assert row["usable"] and row["removable"]
    marker.write_bytes(b"private data")
    row, = library.inventory()
    assert row["usable"] and not row["removable"]


def test_planner_rejects_inconsistent_row(isolated_home):
    from qwen_proxy.local.planning import selected_weights

    directory = snapshot(isolated_home / ".cache/huggingface/hub", "owner/model")
    (directory / "Small.Q8_0.gguf").write_bytes(gguf())
    row, = library.inventory()
    config = Config().updated(row["settings"])
    assert selected_weights(config, {"library": [row]}) == row
    for altered in (dict(repo="other/model"), dict(quant="Q4_K_M"), dict(revision="f" * 40),
                    dict(projector="bf16"), dict(settings={}), dict(source="managed")):
        assert selected_weights(config, {"library": [dict(row, **altered)]}) is None


async def test_direct_absolute_blob_can_be_read_but_not_moved(isolated_home):
    directory = snapshot(isolated_home / ".cache/huggingface/hub", "owner/model")
    target = directory.parent.parent / "blobs" / hashlib.sha256(gguf()).hexdigest()
    target.parent.mkdir()
    target.write_bytes(gguf())
    name = "Small.Q4_K_M.gguf"
    symlink(directory / name, target)
    row, = library.inventory()
    assert row["usable"] and not row["removable"]
    assert (await library.prepare(Config().updated(row["settings"]), "llama")).model == directory / name
