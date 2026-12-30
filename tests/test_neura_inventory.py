"""Local inventory and removal through the real dashboard. Synthetic cache and worker only."""

from __future__ import annotations

import asyncio
import re
import secrets
import struct
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from qwen_proxy import mlx_support
from qwen_proxy.local import devices, hardware, library, managed, profiles, removal, service, telemetry, weights
from qwen_proxy.local.config import Config
from qwen_proxy.providers.errors import ProviderError
from qwen_proxy.settings import Settings, config_dir, config_file_path, get_settings, set_settings
from test_local_service import API, Worker, page, settled

REMOVE = API + "/remove"
PREVIEW = REMOVE + "/preview"
RUNTIME = "e" * 32
REVISION = "c" * 40


@pytest.fixture
def hub(isolated_home, monkeypatch):
    set_settings(Settings())
    root = isolated_home / "SECRET-cache"
    model = root / "models--example--tiny-GGUF" / "snapshots" / REVISION / "tiny-Q4_K_M.gguf"
    model.parent.mkdir(parents=True)
    model.write_bytes(struct.pack("<4sIQQ", b"GGUF", 3, 1, 1) + b"synthetic")
    monkeypatch.setattr(library, "hub_roots", lambda: [root])
    monkeypatch.setattr(library, "_folders", lambda: [])
    monkeypatch.setattr(telemetry, "sample", lambda: {})
    runtime = dict(id=RUNTIME, engine="llama", version="b13810", usable=True, source="path")
    monkeypatch.setattr(hardware, "detect", lambda: {"platform": "Windows", "arch": "x86_64", "ram_gb": 64,
                                                    "disk_free_gb": 100, "runtimes": [runtime]})
    monkeypatch.setattr(managed, "Managed", Worker)
    return model


async def preview(http, headers, item):
    result = await http.post(PREVIEW, headers=headers, json={"id": item})
    assert result.status_code == 200, result.text
    assert "SECRET" not in result.text
    data = result.json()
    assert set(data) == {"id", "offer", "repo", "source", "revision", "files", "scope", "bytes"}
    assert data["id"] == item and data["files"] >= 1 and data["bytes"] > 0 and data["scope"]
    return {"id": item, "offer": data["offer"], "confirm": True}


async def test_poll_shares_scans_and_detect_refreshes_after_failure(hub, monkeypatch):
    owner = threading.get_ident()
    calls = []
    scan = library.inventory

    def external():
        calls.append(("library", threading.get_ident()))
        return scan()

    def cached(root):
        calls.append((root, threading.get_ident()))
        return [{"source": "managed", "id": "d" * 32}]

    monkeypatch.setattr(library, "inventory", external)
    monkeypatch.setattr(removal, "managed_inventory", cached)
    async with page() as (http, headers, local):
        statuses = await asyncio.gather(*(local.snapshot() for _ in range(5)))
        data = (await http.get(API)).json()
        assert all(status["inventory"] == data["inventory"] for status in statuses)
        assert data["can_remove"] and data["assistant"]["state"] == data["assistant"]["mode"] == "off"
        assert [row["source"] for row in data["inventory"]] == ["managed", "huggingface"]
        assert [call for call, _ in calls] == [config_dir() / "local-inference", "library"]
        assert all(thread != owner for _, thread in calls)
        assert data["hardware"]["runtimes"][0]["id"] == RUNTIME and "library" not in data["hardware"]
        local._scan_expires = 0
        await local.snapshot()
        assert len(calls) == 4

        def broken():
            raise OSError("SECRET")

        monkeypatch.setattr(library, "inventory", broken)
        monkeypatch.setattr(hardware, "detect", broken)
        result = await http.post(API + "/detect", headers=headers, json={})
        assert result.status_code == 200 and "SECRET" not in result.text
        assert result.json()["inventory"] == data["inventory"][:1]
        assert result.json()["hardware"]["runtimes"] == []
        monkeypatch.setattr(library, "inventory", external)
        saved = await http.post(API, headers=headers, json={"settings": {"mode": "off"}})
        assert saved.json()["inventory"] == data["inventory"] and saved.json()["can_remove"]


async def test_removal_requires_exact_offer_rechecks_files_and_returns_fresh_inventory(hub):
    async with page() as (http, headers, local):
        [row] = (await http.get(API)).json()["inventory"]
        item = row["id"]
        for invalid in (None, 1, {}, "../SECRET", "x" * 32, "a" * 33):
            result = await http.post(PREVIEW, headers=headers, json={"id": invalid})
            assert result.status_code == 400 and "SECRET" not in result.text
        accepted = await preview(http, headers, item)
        assert hub.is_file() and accepted["offer"] not in (await http.get(API)).text
        for body, status in ((dict(accepted, confirm=False), 409), (dict(accepted, confirm=1), 400),
                             (dict(accepted, path="SECRET"), 400), (dict(accepted, id="a" * 32), 409)):
            result = await http.post(REMOVE, headers=headers, json=body)
            assert result.status_code == status and "SECRET" not in result.text
        assert (await http.post(REMOVE, headers=headers, json=accepted)).status_code == 409
        accepted = await preview(http, headers, item)
        (hub.parent / "README.md").write_bytes(b"changed scope")
        assert (await http.post(REMOVE, headers=headers, json=accepted)).status_code == 409 and hub.is_file()
        accepted = await preview(http, headers, item)
        results = await asyncio.gather(*(http.post(REMOVE, headers=headers, json=accepted) for _ in range(2)))
        assert sorted(response.status_code for response in results) == [200, 409]
        data = next(response.json() for response in results if response.status_code == 200)
        assert not data["inventory"] and data["can_remove"] and "recovery" in data["message"].lower()
        assert not hub.exists() and len(list(hub.parents[3].glob("Neura-Recovery-*"))) == 1


async def test_offer_bound_to_host_lifetime_and_selection(hub, monkeypatch):
    local = service.LocalService()
    item = library.inventory()[0]["id"]
    for reason in ("host", "timeout", "save"):
        with monkeypatch.context() as patch:
            if reason == "timeout":
                patch.setattr(service, "_OFFER_SECONDS", 0)
            offer = (await local.preview_removal(item, "localhost"))["offer"]
            if reason == "save":
                await local.change("save", settings={"mode": "off"})
            with pytest.raises(ProviderError, match="Preview"):
                await local.remove(item, "other" if reason == "host" else "localhost", offer, confirm=True)
    assert hub.exists()


async def test_wireguard_and_peer_cannot_remove_or_select_installed_files(hub, monkeypatch):
    [row] = library.inventory()
    action = {"method": "POST", "body": {"id": row["id"]}}
    async with page(peer=True) as (http, headers, local):
        assert not (await http.get(API)).json()["can_remove"]
        for route in (PREVIEW, REMOVE):
            assert (await http.post(route, headers=headers, json=action["body"])).status_code == 403
    token = secrets.token_hex(32)
    monkeypatch.setenv("NEURA_LOCAL_PEER_TOKEN", token)
    monkeypatch.setenv("NEURA_LOCAL_PEER_ALLOW", "management")
    async with page() as (http, headers, local):
        async def relay(path, body):
            return await http.post(devices.PEER_PATH, headers={devices.PEER_HEADER: token},
                                   json={"path": path, "method": "POST", "body": body})

        for path in ("/local/remove/preview", "/local/remove"):
            with pytest.raises(ProviderError):
                devices.check_control(dict(action, path=path), management=True)
            assert (await relay(path, action["body"])).status_code == 403
        for extra in ({devices.PEER_HEADER: token}, {"Forwarded": "for=127.0.0.1"}):
            assert (await http.post(PREVIEW, headers={**headers, **extra}, json=action["body"])).status_code == 403
        for key in ("weights_id", "runtime_id"):
            body = {"settings": {"mode": "managed", "engine": "llama", key: row["id"]}, "confirm": True}
            assert (await relay("/local", body)).status_code == 403
        await local.change("save", settings=row["settings"], confirm=True)
        for name in ("start", "update", "restart", "restore", "download", "fallback"):
            body = {"confirm": True}
            if name == "fallback":
                body.update(offer="old", engine="llama", accelerator="cpu", repo=row["repo"])
            assert (await relay("/local/" + name, body)).status_code == 403
        assert (await relay("/local", {"settings": {"mode": "managed"}, "confirm": True})).status_code == 403
        assert local.state == "stopped" and hub.exists()


@pytest.mark.parametrize("busy", ["active", "queued", "_checking", "_state", "_worker", "benchmark", "external"])
async def test_removal_rechecks_for_new_activity(hub, busy):
    local = service.LocalService()
    [row] = library.inventory()
    offer = (await local.preview_removal(row["id"], "here"))["offer"]
    if busy == "external":
        local.config = Config(mode="external", model="other")
    else:
        setattr(local, busy, {"benchmark": SimpleNamespace(busy=True), "_state": "starting"}.get(busy, 1))
    with pytest.raises(ProviderError) as error:
        await local.remove(row["id"], "here", offer, confirm=True)
    assert error.value.code == "local_busy" and hub.exists() and local._removal is None


async def test_current_and_saved_startup_selections_and_assistant_are_protected(hub, monkeypatch):
    local = service.LocalService()
    [row] = library.inventory()
    item = row["id"]
    await local.change("save", settings=row["settings"], confirm=True)
    with pytest.raises(ProviderError):
        await local.preview_removal(item, "here")
    await local.change("save", settings={"mode": "off"})
    offer = (await local.preview_removal(item, "here"))["offer"]
    saved = Config().updated(dict(row["settings"], weights_id="", autostart=True))
    saved.save()
    with pytest.raises(ProviderError):
        await local.remove(item, "here", offer, confirm=True)
    local.config.save()
    original = removal.plan
    repo = mlx_support.weights("4b")
    monkeypatch.setattr(removal, "plan", lambda key: dict(original(key), repo=repo))
    get_settings().mlx_mode = "managed"
    with pytest.raises(ProviderError):
        await local.preview_removal(item, "here")
    get_settings().mlx_mode = "off"
    path = config_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("NEURA_MLX_MODE=managed\n", encoding="utf-8")
    with pytest.raises(ProviderError):
        await local.preview_removal(item, "here")
    path.write_text("NEURA_MLX_MODE=managed\nNEURA_MLX_MODEL=9b\n", encoding="utf-8")
    offer = (await local.preview_removal(item, "here"))["offer"]
    live = dict(mode="managed", state="ready", model=repo, version="1.2", error="SECRET")
    monkeypatch.setattr(mlx_support.MLX, "snapshot", lambda: live)
    with pytest.raises(ProviderError):
        await local.remove(item, "here", offer, confirm=True)
    assistant = (await local.snapshot())["assistant"]
    assert assistant == {"mode": "managed", "state": "ready", "model": repo, "version": "1.2"}
    live.update(mode="external", model="/SECRET/path")
    with pytest.raises(ProviderError):
        await local.preview_removal(item, "here")
    assert "SECRET" not in str(await local.snapshot()) and hub.exists()
    live.update(mode="SECRET")
    assert (await local.snapshot())["assistant"]["mode"] == "external"


async def test_external_assistant_with_standard_preset_holds_other_models(hub, monkeypatch):
    async with page() as (http, headers, local):
        repo = mlx_support.weights("4b")
        live = dict(mode="external", state="ready", model=repo, version="1.2", error="SECRET")
        monkeypatch.setattr(mlx_support.MLX, "snapshot", lambda: live)
        response = await http.get(API)
        assert "SECRET" not in response.text
        data = response.json()
        assert data["assistant"] == {"mode": "external", "state": "ready", "model": repo, "version": "1.2"}
        [row] = data["inventory"]
        assert row["repo"] != repo
        result = await http.post(PREVIEW, headers=headers, json={"id": row["id"]})
        assert result.status_code == 409 and result.json()["error"]["code"] == "local_busy"


async def test_remove_keeps_lock_if_dashboard_disconnects(hub, monkeypatch):
    local = service.LocalService()
    item = library.inventory()[0]["id"]
    offer = (await local.preview_removal(item, "here"))["offer"]
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def hold(plan):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(60)
        return plan

    monkeypatch.setattr(removal, "remove", hold)
    task = asyncio.create_task(local.remove(item, "here", offer, confirm=True))
    try:
        await asyncio.wait_for(entered.wait(), 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        save = asyncio.create_task(local.change("save", settings={"mode": "off"}))
        await asyncio.sleep(0)
        assert local._controls.locked() and not save.done()
    finally:
        release.set()
    await save
    assert not local._controls.locked() and local._removal is None


async def test_removing_blocks_other_dashboard_save_even_after_disconnect(hub, monkeypatch):
    async with page() as (http, headers, local):
        [row] = (await http.get(API)).json()["inventory"]
        other = service.LocalService()
        item = row["id"]
        offer = (await other.preview_removal(item, "here"))["offer"]
        entered, release = asyncio.Event(), threading.Event()
        loop, move = asyncio.get_running_loop(), removal._move

        def paused(*args):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(60)
            move(*args)

        monkeypatch.setattr(removal, "_move", paused)
        task = asyncio.create_task(other.remove(item, "here", offer, confirm=True))
        body = {"settings": dict(row["settings"], autostart=True), "confirm": True}
        try:
            await asyncio.wait_for(entered.wait(), 60)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            result = await http.post(API, headers=headers, json=body)
            assert result.status_code == 409 and result.json()["error"]["code"] == "local_busy"
            assert hub.is_file() and Config.load() == local.config == Config()
        finally:
            release.set()
            await other.close()
        assert not hub.exists()
        result = await http.post(API, headers=headers, json=body)
        assert result.status_code == 409 and result.json()["error"]["code"] == "local_stale"
        assert Config.load() == local.config == Config()


async def test_other_service_cannot_remove_during_cancelled_startup_save(hub, monkeypatch):
    local, other = service.LocalService(), service.LocalService()
    [row] = library.inventory()
    item = row["id"]
    offer = (await local.preview_removal(item, "here"))["offer"]
    entered, release = asyncio.Event(), threading.Event()
    loop, save = asyncio.get_running_loop(), Config.save

    def paused(config):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(60)
        save(config)

    monkeypatch.setattr(Config, "save", paused)
    settings = dict(row["settings"], autostart=True)
    task = asyncio.create_task(other.change("save", settings=settings, confirm=True))
    try:
        await asyncio.wait_for(entered.wait(), 60)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProviderError) as error:
            await local.remove(item, "here", offer, confirm=True)
        assert error.value.code == "local_busy" and local._removal is None
    finally:
        release.set()
        await other.close()
    assert hub.is_file() and Config.load() == Config().updated(settings)
    with pytest.raises(ProviderError) as error:
        await local.preview_removal(item, "here")
    assert error.value.code == "local_busy"


async def test_removal_rechecks_startup_saved_after_eligibility_check(hub, monkeypatch):
    local, other = service.LocalService(), service.LocalService()
    [row] = library.inventory()
    item = row["id"]
    offer = (await local.preview_removal(item, "here"))["offer"]
    check = local._checked_removal

    async def changed(key):
        plan = await check(key)
        await other.change("save", settings=dict(row["settings"], autostart=True), confirm=True)
        return plan

    monkeypatch.setattr(local, "_checked_removal", changed)
    with pytest.raises(ProviderError) as error:
        await local.remove(item, "here", offer, confirm=True)
    assert error.value.code == "local_busy" and hub.is_file() and Config.load().weights_id == item


@pytest.mark.parametrize("changed", ["file", "selection"])
async def test_save_revalidates_weights_before_writing_profile_or_startup(hub, changed):
    local = service.LocalService()
    [row] = await local._inventory()
    settings = dict(row["settings"], autostart=True)
    if changed == "file":
        hub.write_bytes(hub.read_bytes() + b"changed")
    else:
        settings["revision"] = "a" * 40
    with pytest.raises(ProviderError) as error:
        await local.change("save", settings=settings, confirm=True)
    assert error.value.code == "local_stale" and not profiles.saved(Config().updated(settings))
    assert Config.load() == local.config == Config()
    await local.change("save", settings={"mode": "off"})


async def test_planning_ignores_managed_rows_as_external_ids(hub, monkeypatch):
    [row] = library.inventory()
    monkeypatch.setattr(removal, "managed_inventory", lambda _: [dict(row, source="managed")])
    monkeypatch.setattr(library, "inventory", lambda: [])
    local = service.LocalService()
    result = await local.preview(row["settings"])
    assert not any(r["eligible"] for r in result["plan"]["candidates"])
    assert "library" not in result["hardware"]


async def test_stale_installed_approval_cannot_act_on_new_download_settings(hub, monkeypatch):
    async with page() as (http, headers, local):
        [row] = (await http.get(API)).json()["inventory"]
        settings = dict(row["settings"], runtime_id=RUNTIME, accelerator="cpu")
        shown = (await http.post(API, headers=headers, json={"settings": settings, "confirm": True})).json()
        approval = {"confirm": True}
        if "config_stamp" in shown:
            approval["config_stamp"] = shown["config_stamp"]
        other = dict(settings, model="example/other-GGUF", weights_id="", runtime_id="", revision="", model_file="")
        saved = await http.post(API, headers=headers, json={"settings": other, "confirm": True})
        assert saved.status_code == 200, saved.text
        stop, launch = AsyncMock(), Mock()
        monkeypatch.setattr(local, "_stop", stop)
        monkeypatch.setattr(local, "_launch", launch)
        for path, extra in [("/start", {}), ("/restart", {}), ("/update", {}), ("/download", {}), ("/restore", {}),
                            ("", {"settings": settings}), ("/benchmark", {"objective": "generation", "extended": False}),
                            ("/benchmark/apply", {"id": "abc"})]:
            result = await http.post(API + path, headers=headers, json={**approval, **extra})
            assert result.status_code == 409 and result.json()["error"]["code"] == "local_stale", path
            assert "SECRET" not in result.text
        stop.assert_not_called()
        launch.assert_not_called()
        assert Config.load() == local.config and local.config.model == other["model"]
        stamp = saved.json()["config_stamp"]
        assert re.fullmatch("[0-9a-f]{64}", stamp) and stamp == (await http.get(API)).json()["config_stamp"]
        for invalid in (None, "", "A" * 64, stamp + "0", "SECRET", 1, []):
            result = await http.post(API + "/start", headers=headers, json=dict(approval, config_stamp=invalid))
            assert result.status_code == 400 and "SECRET" not in result.text
        result = await http.post(API + "/start", headers=headers, json=dict(approval, config_stamp=stamp))
        assert result.status_code == 200
        stop.assert_awaited_once()
        launch.assert_called_once()


async def test_stamp_covers_both_inventory_ids_and_is_checked_after_waiting_for_controls(hub, monkeypatch):
    async with page() as (http, headers, local):
        [row] = (await http.get(API)).json()["inventory"]
        previous = (await http.get(API)).json()["config_stamp"]
        for selection in ({}, {"weights_id": ""}, {"weights_id": "", "runtime_id": RUNTIME}):
            settings = {**row["settings"], **selection}
            result = await http.post(API, headers=headers, json={"settings": settings, "confirm": True,
                                                               "config_stamp": previous})
            assert result.status_code == 200, result.text
            current = result.json()["config_stamp"]
            assert current != previous
            previous = current

        waiting = asyncio.Event()

        class Controls(asyncio.Lock):
            async def __aenter__(self):
                waiting.set()
                return await super().__aenter__()

        monkeypatch.setattr(local, "_controls", Controls())
        async with local._controls:
            waiting.clear()
            body = {"confirm": True, "config_stamp": current}
            start = asyncio.create_task(http.post(API + "/start", headers=headers, json=body))
            await asyncio.wait_for(waiting.wait(), 60)
            await local._save(local.config.updated({"runtime_id": ""}))
        response = await start
        assert response.status_code == 409 and response.json()["error"]["code"] == "local_stale"
        assert local._starting is None


async def test_installed_selection_requires_consent_no_download_update_or_fallback(hub, monkeypatch):
    worker = Worker()
    worker.revision = REVISION
    monkeypatch.setattr(managed, "Managed", lambda: worker)
    download = AsyncMock(side_effect=AssertionError("download"))
    monkeypatch.setattr(weights, "prepare", download)
    monkeypatch.setattr(managed, "prepare", download)
    async with page() as (http, headers, local):
        [row] = (await http.get(API)).json()["inventory"]
        settings = dict(row["settings"], runtime_id=RUNTIME, accelerator="cpu")
        assert (await http.post(API, headers=headers, json={"settings": settings})).status_code == 409
        payload = {"settings": settings, "confirm": True}
        result = await http.post(API, headers=headers, json=payload)
        assert result.status_code == 200, result.text
        assert result.json()["plan"]["candidates"][0]["eligible"]
        assert local.config.weights_id == row["id"] and Config.load() == local.config
        automatic = {"settings": {"auto_update": True}, "confirm": True}
        assert (await http.post(API, headers=headers, json=automatic)).status_code == 400
        for action in ("update", "download"):
            assert (await http.post(API + "/" + action, headers=headers, json={"confirm": True})).status_code == 409
        worker.failures = ["local_build"]
        await local.change("start", confirm=True)
        failed = await settled(local)
        assert failed["error_code"] == "local_build" and not failed["fallback"]
        started = await http.post(API + "/start", headers=headers, json={"confirm": True})
        assert started.json()["can_remove"] and (await settled(local))["verified"]
        await local.change("stop")
        hub.rename(hub.with_name("missing"))
        await local.change("start", confirm=True)
        missing = await settled(local)
        assert missing["state"] == "error" and not missing["fallback"] and len(worker.starts) == 2
        await local.change("save", settings={"mode": "off"})
        assert profiles.last_working().weights_id == row["id"]
        with pytest.raises(ProviderError):
            await local.change("restore", confirm=True)
        assert local.state == "off" and not download.called
