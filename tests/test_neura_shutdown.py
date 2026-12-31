"""Windows shutdown budgets, partial exits, and ownership through Stop retries."""

import asyncio
import ctypes
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qwen_proxy.local import hardware, managed, planning, process
from qwen_proxy.local.service import LocalService
from qwen_proxy.providers.errors import ProviderError
from test_local_managed import _CONFIG, _until, fake  # noqa: F401


class Windows:
    WAIT_TIMEOUT = 258
    WAIT_OBJECT_0 = 0
    now = 0
    leader_exit = 18
    workers_exit = 42
    fail = ""

    def __init__(self):
        self.CreateJobObjectW = Mock(return_value=101)
        self.SetInformationJobObject = Mock(return_value=True)
        self.AssignProcessToJobObject = Mock(return_value=True)
        self.ResumeThread = Mock(return_value=1)
        self.TerminateProcess = Mock()
        self.TerminateJobObject = Mock(return_value=True)
        self.waits = []
        self.closed = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert 0 < seconds <= 1
        self.now += seconds

    def WaitForSingleObject(self, handle, ms):
        assert handle == 102 and handle not in self.closed
        self.waits.append(ms)
        self.now = max(self.now, min(self.now + ms / 1000, self.leader_exit))
        return self.WAIT_TIMEOUT if self.now < self.leader_exit else self.WAIT_OBJECT_0

    def QueryInformationJobObject(self, job, kind, pointer, size, _):
        assert job.value == 101 and 101 not in self.closed and kind == 1
        pointer._obj.active = int(self.now < self.workers_exit)
        return self.fail != "query"

    def CloseHandle(self, handle):
        assert handle not in self.closed
        if self.fail == str(handle):
            raise OSError("SECRET")
        self.closed.append(handle)


@pytest.fixture
def windows(monkeypatch):
    kernel = Windows()
    monkeypatch.setattr(process, "time", kernel)
    monkeypatch.setitem(sys.modules, "_winapi", kernel)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    monkeypatch.setattr(process, "_suspended", lambda *a: (102, 103, None, None))
    return kernel


def test_long_windows_unload_still_confirms_the_entire_tree(windows):
    job = process._Job([], None, {}, -1)
    job.stop()
    job.stop()
    assert windows.workers_exit <= windows.now <= windows.workers_exit + 1
    assert windows.closed == [103, 102, 101] and not job.running
    windows.TerminateJobObject.assert_called_once()
    windows.TerminateProcess.assert_not_called()


@pytest.mark.parametrize("stage,text", [("terminate", "termination request"), ("leader", "server process exited"),
                                       ("workers", "active worker"), ("query", "could not verify"),
                                       ("101", "handle cleanup"), ("102", "handle cleanup")])
def test_windows_stop_resumes_without_reusing_closed_handles(windows, stage, text):
    job = process._Job([], None, {}, -1)
    windows.fail = stage
    if stage == "terminate":
        windows.TerminateJobObject.return_value = False
    if stage == "leader":
        windows.leader_exit = 1000
    if stage == "workers":
        windows.workers_exit = 1000
    with pytest.raises(ProviderError) as failure:
        job.stop()
    assert failure.value.code == "local_stop" and text in str(failure.value) and "SECRET" not in str(failure.value)
    assert windows.now <= process._EXIT_SECONDS < 120
    assert windows.closed == ([103, 102] if stage == "101" else [103])
    windows.fail = ""
    windows.TerminateJobObject.return_value = True
    windows.leader_exit = windows.workers_exit = 0
    job.stop()
    assert windows.closed == [103, 102, 101]
    assert windows.TerminateJobObject.call_count == (2 if stage == "terminate" else 1)
    assert len(windows.waits) == (2 if stage == "leader" else 1)


@pytest.mark.parametrize("assigned", [False, True])
def test_failed_suspended_launch_keeps_its_own_handles(windows, assigned):
    windows.AssignProcessToJobObject.return_value = assigned
    windows.ResumeThread.return_value = -1
    with pytest.raises(process.LaunchError) as failure:
        process._Job([], None, {}, -1)
    child = failure.value.child
    windows.leader_exit = 1000
    with pytest.raises(process.StopError):
        child.stop()
    assert not windows.closed
    windows.leader_exit = 0
    child.stop()
    assert windows.closed == [103, 102, 101]
    if assigned:
        windows.TerminateJobObject.assert_called_once()
        windows.TerminateProcess.assert_not_called()
    else:
        windows.TerminateProcess.assert_called_once_with(102, 1)
        windows.TerminateJobObject.assert_not_called()


def test_slow_windows_directory_release(monkeypatch, tmp_path):
    clock = Windows()
    real = managed.shutil.rmtree

    def remove(path):
        if clock.now < 8:
            error = OSError("SECRET")
            error.winerror = 32
            raise error
        real(path)

    path = tmp_path / "private"
    path.mkdir()
    monkeypatch.setattr(managed, "time", clock)
    monkeypatch.setattr(managed, "_DIRECTORY_SECONDS", 20)
    monkeypatch.setattr(managed, "shutil", SimpleNamespace(rmtree=remove))
    managed._remove_work(path)
    assert 8 <= clock.now <= 9 and not path.exists()


def _held(root):
    with pytest.raises(ProviderError, match="lock"):
        os.close(managed._lease(root))


@pytest.mark.skipif(os.name != "nt", reason="Windows sharing violation")
async def test_real_worker_exited_but_directory_locked(fake, monkeypatch):
    worker = managed.Managed()
    monkeypatch.setattr(managed, "_DIRECTORY_SECONDS", 0)
    try:
        await worker.start(_CONFIG, "llama", accelerator="vulkan", progress=fake.progress.append)
        call, = fake.calls
        with (call.cwd / "SECRET").open("wb"):
            with pytest.raises(ProviderError) as failure:
                await worker.stop()
            assert "server exited" in str(failure.value) and "directory cleanup" in str(failure.value)
            assert "SECRET" not in str(failure.value) and str(call.cwd) not in str(failure.value)
            assert not call.child.running and not call.child.reader.is_alive() and worker._child is None
            assert worker.stop_pending and worker._work == call.cwd and not worker.verified and not worker.api_key
            _held(call.cwd.parent)
        await worker.stop()
        assert not worker.stop_pending and not call.cwd.exists()
        os.close(managed._lease(call.cwd.parent))
    finally:
        await worker.stop()


@pytest.mark.parametrize("phase", ["restart", "upgrade", "cancel"])
async def test_failed_stop_prevents_replacement_until_explicit_retry(fake, monkeypatch, phase):
    monkeypatch.setattr(hardware, "detect", lambda: {})
    option = dict(engine="llama", accelerator="vulkan", repo=_CONFIG.resolve("llama"), eligible=True, compatible=True)
    monkeypatch.setattr(planning, "plan", lambda *a: {"candidates": [option]})
    local = LocalService()
    local.config = _CONFIG
    fake.fail = {"upgrade": "smoke", "cancel": "smoke-stall", "restart": ""}[phase]
    spawn = process.launch
    stop = Mock(side_effect=process.StopError("workers"))

    def launch(*args):
        child = spawn(*args)
        stop.real = child.stop
        child.stop = stop
        return child

    monkeypatch.setattr(process, "launch", launch)
    try:
        await local.change("update" if phase == "upgrade" else "start", confirm=True)
        if phase == "cancel":
            await _until(lambda: fake.calls and (fake.calls[0].cwd / "smoked").exists())
        else:
            await _until(lambda: local.state != "starting")
        if phase != "upgrade":
            with pytest.raises(ProviderError, match="active worker"):
                await local.change("restart" if phase == "restart" else "stop", confirm=True)
        call, = fake.calls
        stop.assert_called_once()
        assert local.state == "error" and local._error_code == "local_stop" and "active worker" in local._message
        assert call.cwd.exists() and local._worker._child is call.child and local._worker.stop_pending
        assert not local.cards() and not local.api_key
        _held(call.cwd.parent)
        stop.side_effect = stop.real
        await local.change("stop")
        assert stop.call_count == 2 and local._worker is None and local.state == "stopped"
        assert not call.cwd.exists() and not call.child.running
        os.close(managed._lease(call.cwd.parent))
    finally:
        stop.side_effect = stop.real
        await local.close()


async def test_repeated_cancel_during_failed_stop_keeps_both_leases(tmp_path):
    worker = managed.Managed()
    first, second = tmp_path / "engine", tmp_path / "assistant"
    worker._lease, worker._assistant_lease = managed._lease(first), managed._lease(second)
    started, release = threading.Event(), threading.Event()

    def stall():
        started.set()
        release.wait(60)
        raise OSError("SECRET")

    child = worker._child = SimpleNamespace(stop=stall, reader=Mock())
    child.reader.is_alive.return_value = False
    operation = asyncio.create_task(worker.stop())
    try:
        await _until(started.is_set)
        for _ in range(2):
            operation.cancel()
            await asyncio.sleep(0)
        assert not operation.done()
        release.set()
        with pytest.raises(ProviderError, match="Try Stop again") as failure:
            await operation
        assert "SECRET" not in str(failure.value) and worker.stop_message == str(failure.value)
        assert worker._child is child and worker.stop_pending
        _held(first)
        _held(second)
        child.stop = Mock()
        child.reader.is_alive.return_value = True
        with pytest.raises(ProviderError, match="pipe cleanup"):
            await worker.stop()
        _held(first)
        _held(second)
        child.reader.is_alive.return_value = False
        await worker.stop()
        child.stop.assert_called_once()
        assert not worker.stop_pending and not worker.stop_message
        for root in (first, second):
            os.close(managed._lease(root))
    finally:
        release.set()
        child.stop = Mock()
        child.reader.is_alive.return_value = False
        await worker.stop()


async def test_stop_during_start_spends_only_one_stop_budget(monkeypatch):
    worker = managed.Managed()
    started = asyncio.Event()
    child = SimpleNamespace(stop=Mock(side_effect=process.StopError("leader")), reader=Mock())
    child.reader.is_alive.return_value = False

    async def starting(*args):
        worker._child = child
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_start", starting)
    task = asyncio.create_task(worker.start(_CONFIG, "llama", progress=lambda _: None))
    await asyncio.wait_for(started.wait(), 60)
    with pytest.raises(ProviderError, match="server process exited"):
        await worker.stop()
    with pytest.raises(ProviderError, match="server process exited"):
        await task
    child.stop.assert_called_once()
    assert worker._child is child and worker.stop_pending
    child.stop.side_effect = None
    await worker.stop()
    assert child.stop.call_count == 2 and not worker.stop_pending


async def test_pipe_close_error_after_launch_keeps_child_for_retry(fake, monkeypatch):
    def close(fd):
        os.close(fd)
        raise OSError("SECRET")

    child = SimpleNamespace(stop=Mock(side_effect=OSError("SECRET")), running=True)
    monkeypatch.setattr(process, "os", SimpleNamespace(name=os.name, pipe=os.pipe, fdopen=os.fdopen, close=close))
    monkeypatch.setattr(process, "_Job" if os.name == "nt" else "_Session", lambda *args: child)
    worker = managed.Managed()
    try:
        with pytest.raises(ProviderError) as error:
            await worker.start(_CONFIG, "llama", progress=fake.progress.append)
        assert error.value.code == "local_stop" and "SECRET" not in str(error.value)
        assert worker.stop_pending and worker._child is child
        _held(worker._work.parent)
    finally:
        child.stop.side_effect = None
        await worker.stop()
    assert child.stop.call_count == 2 and not child.reader.is_alive()
