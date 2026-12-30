"""A private server tree. Never look up or terminate a process by name or port."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

from .evidence import Evidence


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
        if self._queue is not None:
            try:
                event = select.kevent(self._leader.pid, filter=select.KQ_FILTER_PROC,
                                      flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
                self._queue.control([event], 0, 0)
            except Exception:
                self.stop()
                raise
        self._exited = False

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
        if self._queue is not None:
            self._queue.close()
        with suppress(ProcessLookupError):
            os.killpg(self._leader.pid, signal.SIGKILL)
        self._leader.wait(timeout=10)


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
            proc, thread, _, _ = _suspended(argv, cwd, env, output)
            try:
                if not kernel.AssignProcessToJobObject(job, c_void_p(proc)):
                    _winapi.TerminateProcess(proc, 1)
                    raise OSError
                if kernel.ResumeThread(c_void_p(thread)) != 1:
                    raise OSError
                self._handle = proc
            except Exception:
                _winapi.CloseHandle(proc)
                raise
            finally:
                _winapi.CloseHandle(thread)
        except Exception:
            _winapi.CloseHandle(job.value)
            raise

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

        if not self._handle:
            return
        try:
            if not self._kernel.TerminateJobObject(self._job, 1):
                raise OSError
            # Job accounting can reach zero before Windows releases the working directory.
            if _winapi.WaitForSingleObject(self._handle, 10000) != _winapi.WAIT_OBJECT_0:
                raise OSError
            counts = Accounting()
            deadline = time.monotonic() + 10
            while self._kernel.QueryInformationJobObject(self._job, 1, byref(counts), sizeof(counts), None):
                if not counts.active:
                    return
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            raise OSError
        finally:
            _winapi.CloseHandle(self._handle)
            _winapi.CloseHandle(self._job.value)
            self._handle = None


def launch(argv: list[str], cwd: Path, env: dict[str, str], evidence: Evidence) -> _Session | _Job:
    read, write = os.pipe()
    pipe = os.fdopen(read, "rb")
    try:
        reader = threading.Thread(target=evidence.drain, args=(pipe,), daemon=True)
        reader.start()
        child = (_Job if os.name == "nt" else _Session)(argv, cwd, env, write)
        child.reader = reader
        return child
    except Exception:
        if not reader.is_alive():
            pipe.close()
        raise
    finally:
        os.close(write)
