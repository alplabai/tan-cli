# SPDX-License-Identifier: Apache-2.0
"""A Windows job object for one J-Link process and everything it starts (tan-cli#1693).

Windows ends the processes in the job when the last handle to it closes, so they end with
tan even when tan itself is killed. The process is started suspended (`CREATE_SUSPENDED`)
and runs only once it is in the job, so that no child of it can miss the job."""
from __future__ import annotations

import ctypes
import subprocess
import time
from typing import Any

CREATE_SUSPENDED = 0x4
#: Away from tan's console, whose Ctrl-C and closing end every program attached to it.
#: `CREATE_NO_WINDOW` gives the process a console of its own, without a window;
#: `CREATE_NEW_PROCESS_GROUP` alone would only keep Ctrl-C away.
OWN_CONSOLE = 0x08000000 | 0x200
#: Out of the jobs that tan is in, which may end everything in them. Windows refuses to create the
#: process when a job does not allow it.
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
ERROR_ACCESS_DENIED = 5
_KILL_ON_JOB_CLOSE = 0x2000
_BASIC_ACCOUNTING, _EXTENDED_LIMIT = 1, 9  # JOBOBJECTINFOCLASS


class _Accounting(ctypes.Structure):
    _fields_ = [("times", ctypes.c_int64 * 4), ("faults", ctypes.c_uint32),
                ("total", ctypes.c_uint32), ("active", ctypes.c_uint32),
                ("terminated", ctypes.c_uint32)]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("times", ctypes.c_int64 * 2), ("flags", ctypes.c_uint32),
                ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t),
                ("processes", ctypes.c_uint32), ("affinity", ctypes.c_size_t),
                ("priority", ctypes.c_uint32), ("scheduling", ctypes.c_uint32)]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [("basic", _BasicLimit), ("io", ctypes.c_uint64 * 6),
                ("memory", ctypes.c_size_t * 4)]


def _kernel32() -> Any:
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    dll.CreateJobObjectW.restype = handle
    dll.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    dll.SetInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    dll.QueryInformationJobObject.argtypes = [
        handle, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
    dll.AssignProcessToJobObject.argtypes = [handle, handle]
    dll.TerminateJobObject.argtypes = [handle, ctypes.c_uint32]
    dll.CloseHandle.argtypes = [handle]
    return dll


def outside_every_job(proc: subprocess.Popen) -> bool:
    """`False` also when Windows does not tell."""
    inside = ctypes.c_int(1)
    try:
        dll = ctypes.WinDLL("kernel32")
        dll.IsProcessInJob.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        known = dll.IsProcessInJob(int(proc._handle), None, ctypes.byref(inside))
    except OSError:  # the process runs already, so this must not raise
        return False
    return bool(known) and inside.value == 0


def start_in_job(proc: subprocess.Popen) -> WindowsJob | None:
    """Let a process that was started suspended run, inside a job. `None` when Windows
    refuses the job; the caller then has only taskkill. `OSError` when it cannot run."""
    job = WindowsJob.create(proc)
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [ctypes.c_void_p]
    status = resume(int(proc._handle))
    if status != 0:
        proc.kill()
        if job is not None:
            job.close()
        raise OSError(f"Windows could not resume it (status 0x{status & 0xFFFFFFFF:08X})")
    return job


class WindowsJob:
    def __init__(self, dll: Any, handle: int) -> None:
        self._dll, self._handle = dll, handle

    @classmethod
    def create(cls, proc: subprocess.Popen) -> WindowsJob | None:
        dll = _kernel32()
        handle = dll.CreateJobObjectW(None, None)
        if not handle:
            return None
        limit = _ExtendedLimit()
        limit.basic.flags = _KILL_ON_JOB_CLOSE
        if (dll.SetInformationJobObject(handle, _EXTENDED_LIMIT, ctypes.byref(limit),
                                        ctypes.sizeof(limit))
                and dll.AssignProcessToJobObject(handle, int(proc._handle))):
            return cls(dll, handle)
        dll.CloseHandle(handle)
        return None

    def _active(self) -> int | None:
        info = _Accounting()
        ok = self._dll.QueryInformationJobObject(
            self._handle, _BASIC_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None)
        return info.active if ok else None

    def busy(self) -> bool:
        """Whether a process of the job may still run."""
        return self._active() != 0

    def stop(self, grace_s: float) -> bool:
        """End every process in the job; whether Windows says that none is left."""
        self._dll.TerminateJobObject(self._handle, 1)
        end = time.monotonic() + grace_s
        while self.busy():
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)
        return True

    def close(self) -> None:
        self._dll.CloseHandle(self._handle)
