"""Selected installations: inventory snapshots and fake workers, never a real runtime or cache."""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from qwen_proxy.local import hardware, install, library, managed, planning, profiles, results, runtimes, service, weights
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from test_local_benchmark import rig  # noqa: F401
from test_local_managed import fake  # noqa: F401
from test_neura_library import gguf, snapshot
from test_neura_runtimes import host, select, venv, write  # noqa: F401

_RUNTIME = "b" * 32
_MODEL = "c" * 32
_REVISION = "a" * 40
_CONFIG = Config(mode="managed", engine="llama", accelerator="vulkan", runtime_id=_RUNTIME, weights_id=_MODEL,
                 context=4096, concurrency=3, revision=_REVISION, model_file="Muse-UD-Q4_K_XL.gguf")


def _host(**overrides):
    runtime = dict(id=_RUNTIME, source="system", name="llama-server", engine="llama", version="", usable=True, reason="")
    settings = {k: getattr(_CONFIG, k) for k in ("engine", "revision", "model_file", "weights_id", "vision")}
    model = dict(id=_MODEL, source="huggingface", engine="llama", settings=settings, repo=_CONFIG.resolve("llama"),
                 revision=_REVISION, bytes=18 * 2**30, quant=_CONFIG.llama_quant, complete=True, usable=True)
    machine = dict(platform="Linux", arch="x86_64", ram_gb=64, ram_available_gb=58, disk_free_gb=1,
                   vulkan_available=True, vram_gb=12, vram_available_gb=10, runtimes=[runtime], library=[model])
    return dict(machine, **overrides)


@pytest.mark.parametrize("key", ["runtime_id", "weights_id"])
def test_ids_are_opaque_and_require_explicit_engine(key):
    for bad in ("C:/engine", "/model", "..", False, None, [], "f" * 31, "a" * 33, "A" * 32, "g" * 32):
        with pytest.raises(ProviderError):
            _CONFIG.updated({key: bad})
    for change in ({"engine": "auto"}, {"mode": "external", "model": "test"}):
        with pytest.raises(ProviderError):
            Config(mode="managed", engine="llama").updated({key: "1" * 32, **change})
    with pytest.raises(ProviderError):
        _CONFIG.updated({"auto_update": True})


def test_identity_is_scoped_without_invalidating_legacy_profiles_or_benchmarks(monkeypatch):
    legacy = replace(_CONFIG, runtime_id="", weights_id="")
    data = asdict(legacy)
    del data["runtime_id"], data["weights_id"]
    monkeypatch.setattr(profiles, "_read", lambda _: data)
    assert profiles.last_working() == legacy
    assert {"runtime_id", "weights_id"}.isdisjoint(results._runtime(legacy))
    worker = SimpleNamespace(version="b13810", revision=_REVISION)
    current = results.identity(_CONFIG, _host(), "llama", worker)
    row = results.record(current, _CONFIG, "vulkan", _CONFIG, "generation", False, {"generation_tps": 10}, True)
    assert results.candidate(row, _CONFIG, "vulkan", current) == _CONFIG
    for change in (dict(runtime_id="f" * 32), dict(weights_id="f" * 32), dict(runtime_id="", weights_id="")):
        other = _CONFIG.updated(change)
        assert profiles._folder(other) != profiles._folder(_CONFIG)
        assert results.candidate(row, other, "vulkan", current) is None


def test_plan_keeps_selection_separate_from_managed_and_accounts_for_actual_bytes():
    machine = _host(installed_engines={"llama": "b9999"}, engine_status={"llama": "incomplete"}, available=[])
    plan = planning.plan(_CONFIG, machine)
    assert {r["engine"] for r in plan["candidates"]} == {"llama"}
    row = plan["candidates"][0]
    assert row["recommended"] and row["installed"] and not row["installable"] and not row["code"]
    assert row["estimated_gb"] > row["weights_gb"] == 18 and plan["context"]["safe"]
    assert planning.plan(replace(_CONFIG, runtime_id=""), _host())["candidates"][0]["code"] == "local_disk"
    assert planning.plan(replace(_CONFIG, weights_id=""), _host())["candidates"][0]["code"] == "local_disk"
    machine["library"][0]["bytes"] = 100 * 2**30
    assert planning.plan(_CONFIG, machine)["candidates"][0]["code"] == "local_memory"
    native = replace(_CONFIG, memory_override=True, context=1048577)
    assert planning.plan(native, machine)["candidates"][0]["code"] == "local_context"
    assert planning.plan(_CONFIG, _host(arch="i686"))["candidates"][0]["code"] == "local_architecture"
    assert planning.plan(_CONFIG, _host(vulkan_available=False))["candidates"][0]["code"] == "local_accelerator"


@pytest.mark.parametrize("key,changes", [
    ("runtimes", [dict(version="b13368"), dict(usable=False), dict(source="managed"), dict(engine="mlx"), dict(id="")]),
    ("library", [dict(complete=False), dict(usable=False), dict(engine="mlx"), dict(id=""), dict(repo="other/repo"),
                 dict(revision="d" * 40), dict(quant="Q8_0"), dict(settings={"model_file": "other.gguf"}), dict(bytes=0)]),
])
def test_mismatch_never_falls_back_to_private_install_or_cache(key, changes):
    for change in changes:
        machine = _host(installed_engines={"llama": "b15000"}, weights_cached={"llama": True}, disk_free_gb=200)
        machine[key][0].update(change)
        rows = planning.plan(_CONFIG, machine)["candidates"]
        assert not any(r["eligible"] or r["recommended"] for r in rows), change
        assert rows[0]["code"] == ("local_build" if key == "runtimes" else "local_format")


def test_custom_alias_and_unknown_layout_do_not_hide_weight_size():
    machine = _host()
    model, = machine["library"]
    settings = dict(model["settings"], model="example/Test-GGUF", preset="custom", alias="test-gguf", quant="Q4_K_M")
    model.update(repo=settings["model"], settings=settings, quant=settings["quant"])
    config = _CONFIG.updated(settings)
    row = planning.plan(config, machine)["candidates"][0]
    assert row["eligible"] and config.model_id == "local/test-gguf"
    assert row["estimated_gb"] is None and row["weights_gb"] == 18
    model["bytes"] = 100 * 2**30
    assert planning.plan(config, machine)["candidates"][0]["code"] == "local_memory"


@pytest.fixture
def tiny(fake, monkeypatch):
    for name in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "XDG_CACHE_HOME", "NEURA_MODEL_DIRS"):
        monkeypatch.delenv(name, raising=False)
    model = snapshot(fake.cache, "example/Tiny-GGUF") / "Tiny-Q4_K_M.gguf"
    model.write_bytes(gguf())
    row, = library.inventory()
    return model, Config().updated(dict(row["settings"], context=4096, concurrency=3))


@pytest.mark.parametrize("runtime", [False, True])
async def test_runtime_and_weight_choices_are_independent(fake, monkeypatch, tmp_path, runtime, tiny):
    model, config = tiny
    if runtime:
        config = replace(_CONFIG, weights_id="")

    def resolve(key, engine, accelerator):
        assert runtime and key == _RUNTIME
        return install.Installed(tmp_path / "b" / "external", "b13810")

    monkeypatch.setattr(runtimes, "_selection", resolve)
    worker = managed.Managed()
    try:
        await worker.start(config, "llama", progress=fake.progress.append)
        assert worker.verified and len(fake.installs) == int(not runtime)
        call, = fake.calls
        assert call.argv[0].endswith("external" if runtime else "fake")
        assert str(fake.cache if runtime else model) in call.argv
        assert (call.cwd.parent / "current").exists() != runtime
    finally:
        await worker.stop()


@pytest.mark.parametrize("change", ["before", "settings", "provision", "runtime", "retry"])
async def test_changed_selection_stops_before_install_or_boot(fake, monkeypatch, change, tiny):
    model, config = tiny
    provision = managed.provision

    async def install_runtime(*args, **kwargs):
        installed = await provision(*args, **kwargs)
        if change == "provision":
            model.write_bytes(b"changed")
        return installed

    def resolve(*args):
        model.write_bytes(b"changed")
        return install.Installed(fake.cache / "external", "b13810")

    def progress(message):
        if change == "retry" and "previous version" in message:
            model.write_bytes(gguf() + b"changed")

    monkeypatch.setattr(managed, "provision", install_runtime)
    if change == "before":
        model.write_bytes(gguf() + b"changed")
    elif change == "settings":
        config = replace(config, quant="Q6_K")
    elif change == "runtime":
        config = replace(config, runtime_id=_RUNTIME)
        monkeypatch.setattr(runtimes, "_selection", resolve)
    elif change == "retry":
        fake.fail = "smoke"
    worker = managed.Managed()
    try:
        with pytest.raises(ProviderError) as exc:
            await worker.start(config, "llama", update=change != "runtime", progress=progress)
        assert exc.value.code == ("local_format" if change == "settings" else "local_disk")
        assert len(fake.installs) == int(change in ("provision", "retry"))
        assert [call.slot for call in fake.calls] == (["b"] if change == "retry" else [])
        assert not worker.running and not worker.verified and not hasattr(fake, "offline")
    finally:
        await worker.stop()


@pytest.mark.parametrize("change", ["download", "rescan", "startup", "unchanged"])
async def test_selected_runtime_rechecked_before_launch(fake, monkeypatch, tmp_path, tiny, change):
    exe = tmp_path / "external"
    exe.write_bytes(b"original")
    probes = []
    resolve = library.resolve

    def external():
        yield runtimes._runtime("llama", "system", "", exe, exe, evidence=runtimes._stamp(exe))

    def build(path):
        probes.append(path.read_bytes())
        return "b13810"

    def rescan(key):
        if change == "rescan" and probes:
            exe.write_bytes(b"replacement")
        return resolve(key)

    async def download(*args, **kwargs):
        if change == "download":
            exe.write_bytes(b"replacement")
        return weights.Weights(fake.cache, revision=_REVISION)

    def progress(message):
        if change == "startup" and message.startswith("Starting the engine"):
            exe.write_bytes(b"replacement")

    monkeypatch.setattr(install, "_platform", lambda engine: None)
    monkeypatch.setattr(install, "_backend", lambda engine, accelerator: "vulkan")
    monkeypatch.setattr(runtimes, "_external", external)
    monkeypatch.setattr(runtimes, "_build", build)
    monkeypatch.setattr(library, "resolve", rescan)
    monkeypatch.setattr(managed, "prepare", download)
    row, = runtimes.discover({})
    config = tiny[1] if change == "rescan" else replace(_CONFIG, weights_id="")
    config = replace(config, runtime_id=row["id"], accelerator="vulkan")
    worker = managed.Managed()
    try:
        if change == "unchanged":
            await worker.start(config, "llama", progress=progress)
            assert worker.verified and len(fake.calls) == 1
        else:
            with pytest.raises(ProviderError) as exc:
                await worker.start(config, "llama", progress=progress)
            assert exc.value.code == "local_build" and exe.read_bytes() == b"replacement"
            assert not fake.calls and not fake.installs and not worker.verified
        assert probes == [b"original"]
    finally:
        await worker.stop()


async def test_mlx_helper_slot_changed_after_lease_check(fake, host, monkeypatch):
    root = runtimes.mlx_managed._folder()
    write(root / "current", b"a")
    for slot in ("a", "b"):
        write(root / f"{slot}.managed", b"")
        venv(root / slot)
    runtime = select("MLX-VLM")
    config = replace(_CONFIG, engine="mlx", accelerator="metal", model_file="", runtime_id=runtime["id"], weights_id="")
    worker = managed.Managed()
    launched = []

    def progress(message):
        if message.startswith("Starting the engine"):
            assert worker._assistant_lease is not None
            write(root / "current", b"b")

    monkeypatch.setattr(managed.process, "launch", lambda *args: launched.append(True))
    with pytest.raises(ProviderError) as exc:
        await worker.start(config, "mlx", progress=progress)
    assert exc.value.code == "local_build" and (root / "current").read_bytes() == b"b"
    assert not launched and worker._assistant_lease is None
    os.close(managed._lease(root))


@pytest.fixture
def selected(fake, monkeypatch, tmp_path):
    state = SimpleNamespace(resolved=[], prepared=[], version="b13810", revision=_REVISION, helper=None)
    main = threading.get_ident()

    def resolve(key, engine, accelerator):
        assert threading.get_ident() != main
        state.resolved.append((key, engine, accelerator))
        return install.Installed(tmp_path / "b" / "external", state.version)

    async def prepare(config, engine, *, progress):
        state.prepared.append((config.weights_id, engine))
        state.row = dict(_host()["library"][0], engine=engine, repo=config.resolve(engine), settings=vars(config))
        return weights.Weights(tmp_path / "local", revision=state.revision)

    def forbidden(*args, **kwargs):
        pytest.fail("private installer or cache used for selected files")

    monkeypatch.setattr(runtimes, "_selection", resolve)
    monkeypatch.setattr(runtimes, "assistant_root", lambda _: state.helper)
    monkeypatch.setattr(library, "resolve", lambda key: SimpleNamespace(row=state.row))
    monkeypatch.setattr(library, "prepare", prepare)
    monkeypatch.setattr(install, "offline", forbidden)
    monkeypatch.setattr(install.Installed, "commit", forbidden)
    monkeypatch.setattr(managed, "prepare", forbidden)
    return state


@pytest.mark.parametrize("offline", [False, True])
async def test_selected_start_uses_normal_authenticated_smoke_and_verified_limits(selected, fake, offline):
    worker = managed.Managed()
    try:
        await worker.start(_CONFIG, "llama", offline=offline, progress=fake.progress.append)
        assert worker.verified and worker.version == "b13810" and worker.revision == _REVISION
        assert selected.resolved == [(_RUNTIME, "llama", "vulkan")] * 2 and selected.prepared == [(_MODEL, "llama")]
        assert not fake.installs and worker.effective["context"] == 4096 and worker.accelerator == "vulkan"
        call, = fake.calls
        assert call.argv[0].endswith("external") and (call.cwd / "smoked").exists()
        assert call.env["HF_HUB_OFFLINE"] == "1" and worker.api_key == call.key
    finally:
        await worker.stop()


@pytest.mark.parametrize("failure,code", [("open", "local_validation"), ("smoke", "local_validation"),
                                          ("capped", "local_validation"), ("cpu", "local_accelerator"),
                                          ("unknown", "local_accelerator_unverified"), ("old", "local_build"),
                                          ("revision", "local_format"), ("update", "invalid_settings")])
async def test_failed_selection_never_activates_or_provisions(selected, fake, failure, code):
    fake.fail = failure
    if failure == "old":
        selected.version = "b13368"
    if failure == "revision":
        selected.revision = "d" * 40
    worker = managed.Managed()
    with pytest.raises(ProviderError) as exc:
        await worker.start(_CONFIG, "llama", update=failure == "update", progress=fake.progress.append)
    assert exc.value.code == code and not worker.verified and not worker.running and not fake.installs
    assert len(fake.calls) == (0 if failure in ("old", "revision", "update") else 1)
    if failure == "update":
        assert not selected.resolved and not selected.prepared


async def test_mlx_helper_rechecked_under_lease_and_held_until_shutdown(selected, fake, tmp_path):
    config = replace(_CONFIG, engine="mlx", accelerator="metal", model_file="")
    selected.version = "0.8.6"
    root = selected.helper = tmp_path / "assistant" / "mlx-vlm"
    lease = managed._lease(root)
    try:
        with pytest.raises(ProviderError, match="assistant"):
            await managed.Managed().start(config, "mlx", progress=fake.progress.append)
        assert not fake.calls
    finally:
        os.close(lease)
    selected.resolved.clear()
    worker = managed.Managed()
    try:
        await worker.start(config, "mlx", progress=fake.progress.append)
        assert worker.verified and selected.resolved == [(_RUNTIME, "mlx", "metal")] * 3
        assert "-B" in fake.calls[0].argv
        with pytest.raises(ProviderError):
            managed._lease(root)
    finally:
        await worker.stop()
    os.close(managed._lease(root))


async def test_service_fails_closed_on_unusable_runtime(selected, fake, monkeypatch):
    machine = _host(installed_engines={"llama": "b15000"})
    machine["runtimes"][0].update(usable=False)
    monkeypatch.setattr(hardware, "detect", lambda: machine)
    monkeypatch.setattr(service, "_inventory", lambda: machine["library"])
    local = service.LocalService()
    local.config = _CONFIG
    try:
        await local.change("start", confirm=True)
        await asyncio.wait_for(local._starting, 60)
        assert local.state == "error" and local._error_code == "local_build" and local._fallback is None
        assert not fake.installs and not fake.calls and not selected.resolved
    finally:
        await local.close()


async def test_benchmark_restarts_exact_selection_offline_and_excludes_changed_cache(rig, monkeypatch):
    machine = _host()
    rig.host.update(machine)
    monkeypatch.setattr(service, "_inventory", lambda: machine["library"])
    monkeypatch.setattr(weights, "cached", lambda *_: pytest.fail("private cache lookup"))
    rig.original = rig.runtime = _CONFIG
    local = rig.service = service.LocalService()
    local.config = _CONFIG
    await local._attempt(dict(engine="llama", accelerator="vulkan", repo=_CONFIG.resolve("llama")),
                         update=False, offline=True)
    result = await rig.run("throughput")
    assert result["state"] == "complete" and result["best_id"], result["message"]
    assert len(rig.trials) > 1 and all(c.runtime_id == _RUNTIME and c.weights_id == _MODEL for c in rig.trials)
    assert all(offline and not update for _, _, _, offline, update in rig.starts)
    rig.host["installed_engines"].clear()
    assert local.benchmark.snapshot()["best_id"]
    machine["library"].clear()
    assert not local.benchmark.snapshot()["best_id"]
