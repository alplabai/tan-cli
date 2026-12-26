# SPDX-License-Identifier: Apache-2.0
"""J-Link's own stdout file as the sign that it still runs (tan-cli#1731).

tan opens the file in a way that the system keeps until the last process with that stdout has
ended, also when tan itself is long gone:
- Linux, macOS: a `flock`. It belongs to the open file, which the child shares. tan only closes
  its copy; `LOCK_UN` would take the lock from the child too.
- Windows: a handle that lets nobody else open the file for writing."""
from __future__ import annotations

import os
from typing import Any

_GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
_SHARE_READ, _SHARE_DELETE = 1, 4
_CREATE_NEW, _OPEN_EXISTING = 1, 3
_SHARING_VIOLATION = 32


def take(path: str) -> int:
    """Create the file `path` and hold it; its descriptor, which children do not inherit by
    themselves. `OSError` when this file system cannot hold it: then nothing may be started."""
    fd = _take_windows(path) if os.name == "nt" else _take_posix(path)
    if held(path) is not True:
        os.close(fd)
        raise OSError(f"the file system of {path} cannot lock files")
    return fd


def held(path: str) -> bool | None:
    """Whether a process still has it. `None`: tan cannot tell."""
    return _held_windows(path) if os.name == "nt" else _held_posix(path)


def _take_posix(path: str) -> int:
    import fcntl  # noqa: PLC0415 -- not on Windows

    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


def _held_posix(path: str) -> bool | None:
    import fcntl  # noqa: PLC0415 -- not on Windows

    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        # Shared, so that two tans that look at the same time do not see each other.
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)


def _open_windows(path: str, access: int, share: int, how: int) -> tuple[Any, int]:
    """`(handle or None, error code)`. The handle is not inheritable."""
    import ctypes  # noqa: PLC0415

    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateFileW.restype = ctypes.c_void_p
    dll.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_uint32, ctypes.c_void_p]
    handle = dll.CreateFileW(path, access, share, None, how, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        return None, ctypes.get_last_error()
    return handle, 0


def _take_windows(path: str) -> int:
    import ctypes  # noqa: PLC0415
    import msvcrt  # noqa: PLC0415

    handle, error = _open_windows(path, _GENERIC_WRITE, _SHARE_READ, _CREATE_NEW)
    if handle is None:
        raise ctypes.WinError(error)
    return msvcrt.open_osfhandle(handle, 0)


def _held_windows(path: str) -> bool | None:
    import ctypes  # noqa: PLC0415

    # Refused while anybody has the file open for writing. Readers do not matter.
    handle, error = _open_windows(
        path, _GENERIC_READ, _SHARE_READ | _SHARE_DELETE, _OPEN_EXISTING)
    if handle is None:
        return True if error == _SHARING_VIOLATION else None
    ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
    return False
