# SPDX-License-Identifier: Apache-2.0
"""When did the program with this number start (tan-cli#1731)? A number is given to another program
once its first one has ended, so only the number and the start time together name one program."""
from __future__ import annotations

import os
import subprocess
import sys

from tan.commands import jlink_proc_tree as pt
from tan.core.subprocess_env import spawn_env

_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def started_at(pid: int) -> str | None:
    """The start time of a program that runs, in a form that only this system knows. `None`: it does
    not run, or the system does not tell."""
    try:
        if sys.platform.startswith("linux"):
            return pt.start_time(pid)
        return _windows(pid) if os.name == "nt" else _macos(pid)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _macos(pid: int) -> str | None:
    # The same language each time: the text is compared.
    done = subprocess.run(  # noqa: S603
        ["/bin/ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True,
        stdin=subprocess.DEVNULL, timeout=30, check=False, env=spawn_env({"LC_ALL": "C"}))
    state, _, start = done.stdout.decode("utf-8", "replace").strip().partition(" ")
    return start.strip() or None if not state.startswith("Z") else None


def _windows(pid: int) -> str | None:
    import ctypes  # noqa: PLC0415 -- only here

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.OpenProcess.restype = handle_type = ctypes.c_void_p
    dll.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    dll.GetExitCodeProcess.argtypes = [handle_type, ctypes.c_void_p]
    dll.GetProcessTimes.argtypes = [handle_type, *[ctypes.c_void_p] * 4]
    dll.CloseHandle.argtypes = [handle_type]
    handle = dll.OpenProcess(_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return None
    try:
        # An ended program is still there while somebody has it open.
        code, times = ctypes.c_uint32(), [ctypes.c_uint64() for _ in range(4)]
        if not dll.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != _STILL_ACTIVE:
            return None
        ok = dll.GetProcessTimes(handle, *map(ctypes.byref, times))
        return str(times[0].value) if ok else None
    finally:
        dll.CloseHandle(handle)
