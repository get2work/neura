"""A private server tree. Never look up or terminate a process by name or port."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from ..providers.errors import ProviderError
from .evidence import Evidence

# Large GPU mappings can outlive the termination request by many seconds.
_EXIT_SECONDS = 75
_STOP = {
    "terminate": "Windows did not confirm the termination request. Server exit is unconfirmed.",
    "leader": "Windows did not confirm the managed server process exited.",
    "query": "The server process exited. Windows could not verify its worker processes exited.",
    "workers": "The server process exited. Windows still reports active worker processes.",
    "handles": "The server and workers exited. Windows handle cleanup is pending.",
    "reader": "The server exited. Output pipe cleanup is pending.",
    "directory": "The server exited. Working directory cleanup is pending.",
    "lease": "The server exited. Engine lock cleanup is pending.",
    "exit": "Could not confirm the managed server and its workers exited.",
}


class StopError(ProviderError):
    def __init__(self, stage: str):
        super().__init__("local_stop", _STOP[stage] + " Try Stop again.", 503)


class LaunchError(Exception):
    # A partially initialized process still belongs to the caller until stop succeeds.
    def __init__(self, child):
        self.child = child


class _Session:
    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str], output: int):
        import select

        # Keep the leader unreaped until killpg, even if it dies before its workers.
        # Python on macOS has kqueue but not waitid(WNOWAIT).
        self._queue = None if hasattr(os, "waitid") else select.kqueue()
        try:
            self._leader = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                                            stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        except Exception:
            if self._queue is not None:
                self._queue.close()
            raise
        self._exited = False
        if self._queue is not None:
            try:
                event = select.kevent(self._leader.pid, filter=select.KQ_FILTER_PROC,
                                      flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
                self._queue.control([event], 0, 0)
            except Exception:
                raise LaunchError(self) from None

    @property
    def running(self) -> bool:
        if self._queue is not None:
            self._exited = self._exited or bool(self._queue.control(None, 1, 0))
            return not self._exited
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, self._leader.pid, flags) is None

    def stop(self) -> None:
        if self._leader.returncode is not None:
            return
        with suppress(ProcessLookupError):
            os.killpg(self._leader.pid, signal.SIGKILL)
        self._leader.wait(timeout=10)
        if self._queue is not None:
            self._queue.close()


def _suspended(argv: list[str], cwd: Path, env: dict[str, str], output: int):
    import _winapi
    import msvcrt

    # As in tray_update._suspended, but with a private, continuously drained output pipe.
    with open(os.devnull, "rb") as sink:
        stdin = msvcrt.get_osfhandle(sink.fileno())
        out = msvcrt.get_osfhandle(output)
        os.set_handle_inheritable(stdin, True)
        os.set_handle_inheritable(out, True)
        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES,
                                         hStdInput=stdin, hStdOutput=out, hStdError=out,
                                         lpAttributeList={"handle_list": [stdin, out]})
        flags = subprocess.CREATE_NO_WINDOW | 0x00000004  # CREATE_SUSPENDED
        return _winapi.CreateProcess(argv[0], subprocess.list2cmdline(argv), None, None, True, flags, env, str(cwd), startup)


class _Job:
    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str], output: int):
        import _winapi
        import ctypes
        from ctypes import byref, c_size_t, c_ulong, c_ulonglong, c_void_p, sizeof

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("times", c_ulonglong * 2), ("flags", c_ulong), ("working_set", c_size_t * 2),
                        ("active", c_ulong), ("affinity", c_size_t), ("priority", c_ulong), ("scheduling", c_ulong),
                        ("io", c_ulonglong * 6), ("memory", c_size_t * 4)]

        self._kernel = kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.restype = c_void_p
        self._job = job = c_void_p(kernel.CreateJobObjectW(None, None))
        if not job:
            raise OSError
        try:
            limits = ExtendedLimits()
            limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(job, 9, byref(limits), sizeof(limits)):
                raise OSError
            # The venv redirector can launch the real interpreter before Popen returns.
            self._handle, self._thread, _, _ = _suspended(argv, cwd, env, output)
        except Exception:
            _winapi.CloseHandle(job.value)
            raise
        self._assigned = self._terminating = self._exited = self._empty = False
        try:
            if not kernel.AssignProcessToJobObject(job, c_void_p(self._handle)):
                raise OSError
            self._assigned = True
            if kernel.ResumeThread(c_void_p(self._thread)) != 1:
                raise OSError
            _winapi.CloseHandle(self._thread)
            self._thread = None
        except Exception:
            raise LaunchError(self) from None

    @property
    def running(self) -> bool:
        import _winapi

        return bool(self._handle) and _winapi.WaitForSingleObject(self._handle, 0) == _winapi.WAIT_TIMEOUT

    def stop(self) -> None:
        import _winapi
        from ctypes import Structure, byref, c_ulong, c_ulonglong, sizeof

        class Accounting(Structure):
            _fields_ = [("times", c_ulonglong * 4), ("faults", c_ulong), ("total", c_ulong),
                        ("active", c_ulong), ("terminated", c_ulong)]

        if not self._job:
            return
        stage = "terminate"
        try:
            if not self._terminating:
                if self._assigned:
                    if not self._kernel.TerminateJobObject(self._job, 1):
                        raise OSError
                else:
                    # Assignment failed: only our still-suspended process exists outside the job.
                    if self.running:
                        _winapi.TerminateProcess(self._handle, 1)
                self._terminating = True
            stage = "leader"
            deadline = time.monotonic() + _EXIT_SECONDS
            if not self._exited:
                if _winapi.WaitForSingleObject(self._handle, _EXIT_SECONDS * 1000) != _winapi.WAIT_OBJECT_0:
                    raise OSError
                self._exited = True
            counts = Accounting()
            delay = 0.05
            while self._assigned and not self._empty:
                stage = "query"
                if not self._kernel.QueryInformationJobObject(self._job, 1, byref(counts), sizeof(counts), None):
                    raise OSError
                if not counts.active:
                    self._empty = True
                    break
                stage = "workers"
                left = deadline - time.monotonic()
                if left <= 0:
                    raise OSError
                time.sleep(min(delay, left))
                delay = min(delay * 2, 1)
            stage = "handles"
            if self._thread:
                _winapi.CloseHandle(self._thread)
                self._thread = None
            if self._handle:
                _winapi.CloseHandle(self._handle)
                self._handle = None
            _winapi.CloseHandle(self._job.value)
            self._job = None
        except Exception:
            raise StopError(stage) from None


def launch(argv: list[str], cwd: Path, env: dict[str, str], evidence: Evidence) -> _Session | _Job:
    read, write = os.pipe()
    child = None
    try:
        try:
            pipe = os.fdopen(read, "rb")
        except Exception:
            os.close(read)
            raise
        try:
            reader = threading.Thread(target=evidence.drain, args=(pipe,), daemon=True)
            reader.start()
        except Exception:
            pipe.close()
            raise
        try:
            child = (_Job if os.name == "nt" else _Session)(argv, cwd, env, write)
        except LaunchError as exc:
            child = exc.child
            child.reader = reader
            raise
        child.reader = reader
        return child
    finally:
        try:
            os.close(write)
        except OSError:
            if child is not None:
                raise LaunchError(child) from None
            raise
