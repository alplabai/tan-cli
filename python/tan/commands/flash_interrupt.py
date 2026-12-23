# SPDX-License-Identifier: Apache-2.0
"""Ctrl-C while J-Link writes the MRAM (tan-cli#1712).

tan does not stop at the first one, so it can still read the board and say what it holds, and it
starts no further entry. At the second one tan stops, but never kills J-Link
(`flash_captured_spawn`). In a terminal, J-Link gets each Ctrl-C too and can stop on its own; this
cannot be prevented here (tan-cli#1731). On Windows, Python sees a Ctrl-C only when the wait for
J-Link is over."""
from __future__ import annotations

import contextlib
import os
import re
import signal
import sys
import threading
from collections.abc import Iterator
from typing import Any

from tan.core import flow_d_messages as messages
from tan.core import interrupt_note

#: Whether tan sees a Ctrl-C while it still waits for J-Link.
_WAITS = os.name != "nt"
_in_write = False


def is_write(script: str) -> bool:
    """Whether this is the write session itself. The probe check before it writes nothing."""
    return _in_write and re.search(r"^loadbin ", script, re.M) is not None


@contextlib.contextmanager
def writing(folder: str | None, entry_id: str, ctrl_c_in: list[str]) -> Iterator[None]:
    """Around one write session. `folder`: where the old data is, `None` when nothing was saved.
    A Ctrl-C adds `entry_id` to `ctrl_c_in`."""
    global _in_write
    _in_write = True
    try:
        with _first_one_ignored(entry_id, ctrl_c_in):
            yield
    except KeyboardInterrupt:
        note = messages.write_interrupted(folder)
        interrupt_note.leave(note)
        _say(note)
        raise
    finally:
        _in_write = False


@contextlib.contextmanager
def _first_one_ignored(entry_id: str, ctrl_c_in: list[str]) -> Iterator[None]:
    old = signal.getsignal(signal.SIGINT)
    # Only the main thread can do it. A signal that is ignored already (`nohup`) stays ignored.
    if threading.current_thread() is not threading.main_thread() or not callable(old):
        yield
        return
    seen: list[int] = []

    def handle(number: int, frame: Any) -> None:
        seen.append(number)
        if len(seen) == 1:
            ctrl_c_in.append(entry_id)
            _say(messages.ctrl_c_ignored(_WAITS))
        else:
            old(number, frame)

    signal.signal(signal.SIGINT, handle)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


def _say(text: str) -> None:
    # A closed stderr, or one that is being written to right now, must not stop the write.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)
