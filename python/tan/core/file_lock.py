# SPDX-License-Identifier: Apache-2.0
"""A non-blocking, process-exclusive advisory lock on a file.

The OS drops the lock when the holder exits, however it exits (SIGKILL, power
loss aside), so a lock file left on disk never blocks a later run: holding it
is the proof, not the file existing. `fcntl.flock` on POSIX, `msvcrt.locking`
on one byte on Windows.

Per host only, in practice: on NFS, `flock` may be local to each client (it
depends on the kernel and mount), so two machines sharing a store over NFS
may not be serialised by it.
"""
from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path


@contextlib.contextmanager
def exclusive_lock(path: Path) -> Iterator[bool]:
    """Yield `True` while holding the lock on `path`, `False` when another
    process holds it (never waits). Raises `OSError` only when `path` cannot
    be opened at all."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        held = _try_lock(fd)
        try:
            yield held
        finally:
            if held:
                _unlock(fd)
    finally:
        os.close(fd)


def _try_lock(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt  # noqa: PLC0415

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt  # noqa: PLC0415

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # noqa: PLC0415

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
