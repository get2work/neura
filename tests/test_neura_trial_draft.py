"""Benchmark drafts through the host dashboard, using synthetic measurements and inventory."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qwen_proxy.local import download, profiles, quality, removal, results, runtimes, service, weights
from qwen_proxy.local.config import Config
from test_local_devices import AUTH, GET, PEER, app, connection, incoming, page, ready  # noqa: F401
from test_local_service import API
from test_local_weights import Hub
from test_neura_optimize_api import APPLY, BENCH, _model

DRAFT = BENCH + "/draft"
TRIAL = Config(mode="managed", engine="llama", accelerator="vulkan", preset="qwen4-35b-a3b", quant="Q8_0",
               context=1048576, gpu_layers=42, tuning=dict(flash_attention="on", kv_offload="on", kv_k="q8_0",
                                                           kv_v="q4_0", batch=512, ubatch=128, threads=8, threads_batch=12))


@pytest.fixture(autouse=True)
def inventory(monkeypatch):
    rows = []
    monkeypatch.setattr(service, "_inventory", rows.copy)
    monkeypatch.setattr(runtimes, "discover", lambda versions: [])
    return rows


def measured(trial=TRIAL, objective="optimize", **changes):
    worker = SimpleNamespace(version="b13368", revision=trial.revision or "a" * 40)
    identity = results.identity(trial, {"cpu": "previous"}, trial.engine, worker)
    metrics = dict(generation_tps=25, total_ms=125, parallel=1, repetitions=1, retained=None, verified_context=None)
    count = trial.context - 128
    metadata = None
    if objective == "optimize":
        checks = dict.fromkeys(quality.CHECKS, True)
        checks[quality.CHECKS[0]] = False
        metrics.update(quality_checks=checks, quality_passed=3, quality_total=4, quality_version=quality.VERSION,
                       context_prompt_tokens=count, verified_context=count, repetitions=3, retained=True,
                       observed_gpu_layers=42, tune_kv=True)
        metadata = dict(run_id="b" * 32, model_index=1, baseline=True, reason="", target_context=trial.context,
                        find_fit=False)
    elif objective == "context":
        metrics.update(verified_context=count, retained=True, prompt_tokens=count)
    row = results.record(identity, trial, trial.accelerator, trial, objective, bool(metadata), metrics, True,
                         optimization=metadata)
    if not changes:
        return row
    row.update(changes)
    row["key"] = results._digest({k: v for k, v in row.items() if k not in ("id", "key", "metrics", "at", "validated")})
    row["id"] = results._digest({k: v for k, v in row.items() if k != "id"})
    return row


def store(local, row):
    local.benchmark._rows = results.save([], row)
    return dict(id=row["id"], config_stamp=results._digest(asdict(local.config)))


async def test_load_stale_full_trial_not_apply_or_save(app, ready, monkeypatch):
    local, calls = ready
    original = local.config = local.config.updated(dict(auto_update=True, autostart=True, memory_override=True,
                                                      download_timeout=4567, runtime_id="", url="http://localhost:7890"))
    original.save()
    body = store(local, measured())
    before = results._path().read_bytes()
    async with connection(app) as http:
        headers = await page(http)
        snapshot = (await http.get(API)).json()
        assert snapshot["config_stamp"] == body["config_stamp"]
        assert snapshot["benchmark"]["results"][0]["stale"] and not snapshot["benchmark"]["best_id"]
        with monkeypatch.context() as patch:
            patch.setattr(local, "change", AsyncMock(side_effect=AssertionError("not a control")))
            patch.setattr(service, "_detect", Mock(side_effect=AssertionError("no hardware probes")))
            response = await http.post(DRAFT, json=body, headers=headers)
        assert response.status_code == 200, response.text
        settings = asdict(TRIAL.updated({"revision": "a" * 40, "download_timeout": 4567}))
        del settings["url"]
        assert response.json() == dict(body, settings=settings)
        assert local.state == "ready" and local.config == Config.load() == original and not calls
        assert results._path().read_bytes() == before and local.benchmark.snapshot() == snapshot["benchmark"]
        assert (await http.post(APPLY, json=dict(body, confirm=True), headers=headers)).status_code == 409


@pytest.mark.parametrize("preset", ["qwen4-35b-uncensored", "custom", "qwen4-35b-a3b"])
async def test_historical_qwen4_preset_custom_or_override(app, ready, preset):
    local, _ = ready
    revision = "15a106ab34b68be0f4198355b9292c4d92fa9a3b"
    trial = TRIAL.updated(dict(preset=preset, alias="my-qwen", quant="AD-Q4_K_M", revision=revision,
                               model="AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF",
                               tuning=dict(TRIAL.tuning, kv_v="q8_0")))
    body = store(local, measured(trial))
    async with connection(app) as http:
        headers = await page(http)
        if preset != "qwen4-35b-uncensored":
            assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
            profiles.record_models(trial, local.config)
        response = await http.post(DRAFT, json=body, headers=headers)
        assert response.status_code == 200, response.text
        config = Config().updated(response.json()["settings"])
        assert config.revision == revision and config.model_id == trial.model_id
        assert results._runtime(config) == results._runtime(trial)


@pytest.mark.parametrize("trial", [
    TRIAL.updated(dict(model="AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF", quant="AD-Q4_K_M",
                       model_file="Qwen4-35B-A3B-Uncensored-AD-Q4_K_M.gguf")),
    TRIAL.updated(dict(preset="custom", model="Example/Small-GGUF", alias="small", quant="q4_k_m",
                       model_file="Small-Q4_K_M.gguf", context=8192)),
], ids=["pre-upgrade-override", "saved-lowercase-quant"])
async def test_exact_file_draft_from_managed_cache(app, ready, inventory, tmp_path, monkeypatch, trial):
    local, _ = ready
    hub = Hub(tmp_path / "llama")
    trial = hub.config = trial.updated(dict(revision=hub.sha))
    hub.add(trial.model_file)
    with monkeypatch.context() as patch:
        patch.setattr(download.aiohttp, "ClientSession", hub)
        await hub.run()
    assert weights.cached(trial, "llama", hub.root)
    item, = removal.managed_inventory(tmp_path)
    assert item["complete"] and item["usable"] and item["quant"] == trial.quant.upper()
    if trial.preset == "custom":
        profiles.record_models(trial, local.config)
    body = store(local, measured(trial))
    async with connection(app) as http:
        headers = await page(http)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        inventory.append(item)
        response = await http.post(DRAFT, json=body, headers=headers)
        assert response.status_code == 200, response.text
        config = Config().updated(response.json()["settings"])
        assert config.model_id == trial.model_id and results._runtime(config) == results._runtime(trial)
        for bad in (dict(complete=False), dict(usable=False), dict(revision="d" * 40), dict(quant="Q8_0"),
                    dict(repo="example/wrong"), dict(files=["wrong.gguf"])):
            inventory[:] = [dict(item, **bad)]
            assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409, bad
        inventory[:] = [item, item]
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409


async def test_only_local_dashboard_can_read_choices_or_draft(app, incoming, monkeypatch):
    local = app.state.providers.local
    async with connection(app) as http:
        headers = await page(http)
        assert (await http.get(API)).json()["model_configs"] == []
        local.config = TRIAL
        body = store(local, measured())
        direct = (await http.get(API, headers={"Sec-Fetch-Site": "same-origin"})).json()
        assert direct["model_configs"] == profiles.model_configs(TRIAL)
        assert direct["model_configs"] and "url" not in direct["model_configs"][0]
        assert "model_configs" not in await local.snapshot()
        monkeypatch.setattr(profiles, "model_configs", Mock(side_effect=AssertionError("not direct")))
        assert (await http.post(DRAFT, json=body)).status_code == 403
        for extra in (AUTH, {"Via": "gateway"}, {"X-Forwarded-For": "127.0.0.1"}, {"X_Real_IP": "127.0.0.1"}):
            assert "model_configs" not in (await http.get(API, headers=extra)).json()
            assert (await http.post(DRAFT, json=body, headers={**headers, **extra})).status_code == 403
        assert "model_configs" not in (await http.get(API + "?peer=yes")).json()
        assert (await http.post(DRAFT + "?peer=yes", json=body, headers=headers)).status_code == 403
        peer = await http.post(PEER, headers=AUTH, json=GET)
        assert peer.status_code == 200 and "model_configs" not in peer.json()
        action = dict(method="POST", path="/local/benchmark/draft", body=body)
        assert (await http.post(PEER, headers=AUTH, json=action)).status_code == 403
        monkeypatch.setattr(local, "snapshot", AsyncMock(return_value={"state": "ready"}))
        assert "model_configs" not in (await http.get(API)).json()


async def test_request_and_host_history_rechecked(app, ready, monkeypatch):
    local, _ = ready
    row = measured()
    body = store(local, row)
    async with connection(app) as http:
        headers = await page(http)
        for payload in ({}, {"id": row["id"]}, dict(body, settings={}), dict(body, confirm=True), dict(body, id=42),
                        dict(body, id="A" * 64), dict(body, config_stamp="0" * 63)):
            assert (await http.post(DRAFT, json=payload, headers=headers)).status_code == 400
        for payload in (dict(body, config_stamp="a" * 64), dict(body, id="1" * 64)):
            assert (await http.post(DRAFT, json=payload, headers=headers)).status_code == 409
        local.benchmark._rows.append(row)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        local.benchmark._rows.pop()
        local.benchmark._rows[0] = dict(row, context=2000)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        local.benchmark._rows[0] = row
        results.save([], dict(row, context=2000))
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        store(local, row)
        local._closed = True
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        local._closed = False
        load = results.load

        def changed():
            local.config = TRIAL
            return load()

        monkeypatch.setattr(results, "load", changed)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409


async def test_reject_incomplete_or_contradictory_trials(app, ready):
    local, _ = ready
    row = measured()
    metrics, settings = row["metrics"], row["settings"]
    async with connection(app) as http:
        headers = await page(http)
        mcp = store(local, measured(objective="mcp"))
        assert (await http.post(DRAFT, json=mcp, headers=headers)).status_code == 409
        for bad in (dict(validated=False), dict(reason="skipped"), dict(context=8192),
                    dict(metrics=dict(metrics, screening=True, quick_context=32768)), dict(metrics=dict(metrics, retained=False)),
                    dict(metrics=dict(metrics, verified_context=500)), dict(metrics=dict(metrics, repetitions=1)),
                    dict(quant="Q4_K_M"), dict(repo="other/repo"), dict(revision="main"), dict(engine="vllm"),
                    dict(settings=dict(settings, alias="injected")), dict(settings=dict(settings, revision="b" * 40)),
                    dict(settings=dict(settings, tuning={"threads": True})), dict(accelerator="cpu"),
                    dict(settings=dict(settings, accelerator="cpu"), accelerator="cpu"), dict(model_index=True)):
            body = store(local, measured(**bad))
            assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409, bad


async def test_saved_custom_alias_exact_match_and_ambiguity(app, ready):
    local, _ = ready
    trial = TRIAL.updated(dict(preset="custom", model="example/other-GGUF", alias="previous", memory_override=True))
    other = trial.updated(dict(alias="other", quant="Q4_K_M"))
    profiles.record_models(other, local.config)
    async with connection(app) as http:
        headers = await page(http)
        for objective in ("generation", "context"):
            body = store(local, measured(trial, objective))
            if objective == "generation":
                assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
                profiles.record_models(trial, local.config)
            result = (await http.post(DRAFT, json=body, headers=headers)).json()["settings"]
            assert result["alias"] == "previous" and not result["memory_override"] and result["model"] == trial.model
        profiles.record_models(trial.updated({"alias": "ambiguous"}), local.config)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409


@pytest.mark.parametrize("source", ["managed", "folder"])
async def test_queued_model_needs_exact_inventory_and_runtime(app, ready, inventory, monkeypatch, source):
    local, _ = ready
    item = _model("c", source)
    trial = TRIAL.updated(dict(item["settings"], runtime_id="a" * 32))
    body = store(local, measured(trial, model_index=2))
    inventory.append(item)
    async with connection(app) as http:
        headers = await page(http)
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        runtime = dict(engine="llama", id=trial.runtime_id, source="system", usable=True, version="b13368")
        monkeypatch.setattr(runtimes, "discover", lambda versions: [runtime])
        response = await http.post(DRAFT, json=body, headers=headers)
        assert response.status_code == 200, response.text
        assert Config().updated(response.json()["settings"]) == trial
        for bad in (dict(usable=False), dict(revision="d" * 40), dict(files=["wrong.gguf"]),
                    dict(settings=dict(item["settings"], model="example/wrong"))):
            inventory[:] = [dict(item, **bad)]
            assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        inventory[:] = [item, item]
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
        inventory.clear()
        assert (await http.post(DRAFT, json=body, headers=headers)).status_code == 409
