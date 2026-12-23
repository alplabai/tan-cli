# SPDX-License-Identifier: Apache-2.0
"""Ctrl-C while J-Link writes the MRAM (tan-cli#1712).

tan does not stop at the first one, so it can still read the board and say what it holds. In a
terminal, J-Link gets the Ctrl-C too and can stop on its own; this cannot be prevented here."""
from __future__ import annotations

import contextlib
import signal
import sys
import threading
from collections.abc import Iterator
from typing import Any

from tan.core import flow_d_messages as messages
from tan.core import interrupt_note


@contextlib.contextmanager
def writing(folder: str | None) -> Iterator[None]:
    """Around one write session. `folder`: where the old data is, `None` when nothing was saved."""
    try:
        with _first_one_ignored():
            yield
    except KeyboardInterrupt:
        note = messages.write_interrupted(folder)
        interrupt_note.leave(note)
        _say(note)
        raise


@contextlib.contextmanager
def _first_one_ignored() -> Iterator[None]:
    old = signal.getsignal(signal.SIGINT)
    # Only the main thread can do it. A signal that is ignored already (`nohup`) stays ignored.
    if threading.current_thread() is not threading.main_thread() or not callable(old):
        yield
        return
    seen: list[int] = []

    def handle(number: int, frame: Any) -> None:
        seen.append(number)
        if len(seen) == 1:
            _say(messages.ctrl_c_ignored())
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
