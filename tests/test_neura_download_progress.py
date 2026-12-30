"""Observe real file transfers, hashes and status snapshots with an in-memory Hub and peer."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

import pytest

from qwen_proxy.local import devices, download, service
from test_local_devices import DEVICE, LIST, app, connection, roster, wire  # noqa: F401
from test_local_service import API, MANAGED, page, settled, worker  # noqa: F401
from test_local_weights import Response, hub  # noqa: F401


@pytest.mark.parametrize("resume", [True, False])
async def test_dashboard_transfer_cache_and_resume(hub, worker, monkeypatch, resume):
    first, second = [f"Small.Q4_K_M-{i:05d}-of-00002.gguf" for i in (1, 2)]
    hub.repo = hub.config.resolve("llama")
    hub.add(first, b"x" * 1000)
    hub.add(second)
    waiting = asyncio.Event()
    hub.replies[second] = [Response(b"GGUF", stall=waiting)]
    seen = []
    blocking = download._blocking

    async def observe(work, *args):
        if work in (download._inspect, download._publish, download._open):
            seen.append((await local.snapshot()).get("model_progress"))
        return await blocking(work, *args)

    class Reply(Response):
        async def iter_chunked(self, size):
            seen.append((await local.snapshot()).get("model_progress"))
            yield self.body

    def count(stage, done):
        return {"stage": stage, "done_bytes": done, "total_bytes": 1009}

    monkeypatch.setattr(download, "_blocking", observe)
    async with page() as (http, headers, local):
        await local.change("save", settings=asdict(hub.config), confirm=True)
        assert (await http.post(API + "/download", headers=headers, json={"confirm": True})).status_code == 200
        await asyncio.wait_for(waiting.wait(), 60)
        assert (await http.get(API)).json()["model_progress"] == count("downloading", 1004)
        assert seen == [{"stage": "checking"}, count("downloading", 0), count("verifying", 1000),
                        count("downloading", 1000)]
        stopped = (await http.post(API + "/stop", headers=headers, json={})).json()
        assert stopped["state"] == "stopped" and "model_progress" not in stopped
        hub.requests.clear()
        seen.clear()
        hub.replies[second] = [Reply(b"-data", 206, {"Content-Range": "bytes 4-8/9"}) if resume else Reply(b"GGUF-data")]
        await local.change("download", confirm=True)
        done = await settled(local)
        assert hub.requests[-1] == (second, {"Range": "bytes=4-"}) and first not in dict(hub.requests)
        assert seen == [{"stage": "checking"}, count("downloading", 1004),
                        count("downloading", 1004 if resume else 1000), count("verifying", 1009)]
        assert done["state"] == "stopped" and "model_progress" not in done and not worker.starts


async def test_start_stages_and_unverified_auto_retry(worker, monkeypatch):
    local = service.LocalService()
    await local.change("save", settings=MANAGED, confirm=True)
    worker.options = [("llama", "cuda"), ("vllm", "cuda"), ("llama", "cpu")]
    worker.failures = ["local_accelerator_unverified"]
    start = worker.start
    seen = []

    async def boot(*args, progress, **kwargs):
        seen.append((await local.snapshot()).get("model_progress"))
        for message in ("Downloading llama.cpp: 21% (21 / 100 bytes)", "Verifying cached model files offline",
                        "Starting the engine and loading local weights", "Checking inference with a short local prompt"):
            progress(message)
            seen.append((await local.snapshot()).get("model_progress"))
        await start(*args, progress=lambda _: None, **kwargs)

    monkeypatch.setattr(worker, "start", boot)
    try:
        await local.change("start", confirm=True)
        ready = await settled(local)
        assert worker.accelerators == ["cuda", "cpu"] and ready["verified"] and "model_progress" not in ready
        assert seen == [None, None, {"stage": "checking"}, {"stage": "loading"}, {"stage": "testing"}] * 2
        cuda = ready["plan"]["candidates"][0]
        assert not cuda["verified"] and "cached weights" in cuda["recovery"]
        worker.failed = True
        await local.change("restart", confirm=True)
        error = await settled(local)
        assert error["state"] == "error" and "model_progress" not in error
    finally:
        await local.close()


async def test_read_only_peer_progress(app, wire):
    local = app.state.providers.local
    local.config = local.config.updated(MANAGED)
    local._state = "starting"
    local._progress("Starting the engine and loading local weights")
    roster(DEVICE)
    async with connection(app) as http:
        [row] = (await http.get(LIST)).json()["devices"]
        assert not row["allow_management"] and row["snapshot"]["model_progress"] == {"stage": "loading"}
        assert "message" not in row["snapshot"]


def test_untrusted_progress_is_projected_not_forwarded():
    valid = dict(stage="verifying", done_bytes=0, total_bytes=38_547_331_481)
    data = dict(state="starting", message="SECRET", model_progress={**valid, "detail": {"path": "SECRET"}})
    clean = devices.snapshot(data)
    assert clean == {"state": "starting", "model_progress": valid} and devices.snapshot(clean) == clean
    for bad in ("SECRET", [], {"stage": []}, {"stage": "SECRET"}, dict(valid, done_bytes=True),
                dict(valid, total_bytes="SECRET"), dict(valid, done_bytes=1.0), dict(valid, done_bytes=-1),
                dict(valid, total_bytes=0), dict(valid, total_bytes=2**53), dict(valid, done_bytes=valid["total_bytes"] + 1)):
        assert "model_progress" not in devices.snapshot(dict(data, model_progress=bad))
    for state in ("ready", "stopped", "stopping", "error"):
        assert "model_progress" not in devices.snapshot(dict(data, state=state))
