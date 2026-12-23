# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says when a signal ends it (tan-cli#1731).

During the write session, `flash_detached` handles the signals. This is for the time before and
after it: tan ends at once, as without this module, and says in a few words what happened to the
flash. It says so only for the ways to flash that tell it about their write: Flow D and `--raw`. An
entry of any other kind calls `cannot_tell`."""
from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import Any

from tan.core import flow_d_messages as messages
from tan.core import interrupt_note
from tan.envelope import Issue

#: What the run has done so far: `None` when this module does not know it.
_written: bool | None = None


def write_starts() -> None:
    """The write session of Flow D or `--raw` starts now."""
    global _written
    _written = None if _written is None else True


def cannot_tell() -> None:
    """A write starts whose state this module does not follow."""
    global _written
    _written = None


def run(what: Callable[..., Any], **options: Any) -> Any:
    """`what(**options)`, the whole run. A signal that ends it leaves its text on stderr, and
    Ctrl-C also in the JSON output."""
    global _written
    _written = None if options.get("ram") or options.get("dry_run") else False
    try:
        with _told():
            return what(**options)
    except KeyboardInterrupt:
        if not interrupt_note.is_left() and (note := _note()):
            interrupt_note.leave(note)
            _say(note)
        raise
    finally:
        _written = None


def _note() -> str | None:
    return None if _written is None else messages.stopped(_written)


@contextlib.contextmanager
def _told() -> Iterator[None]:
    """SIGTERM and SIGHUP still end tan at once and do not stop a J-Link that only reads. An
    ignored one stays ignored."""
    old: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for number in (getattr(signal, n, None) for n in ("SIGTERM", "SIGHUP")):
            if number is not None and signal.getsignal(number) is signal.SIG_DFL:
                old[number] = signal.signal(number, _end)
    try:
        yield
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def _end(number: int, _frame: Any) -> None:
    if note := _note():
        _say(note)
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)


def _say(text: str) -> None:
    # The terminal may be closed.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)


# ── a run that a signal ended after its write ───────────────────────────────


def end_of_run(
    entries: Iterable[Mapping[str, Any]], data: dict[str, Any], lines: list[str],
    issues: list[Issue],
) -> bool:
    """Say that a signal ended the run (`data.interrupted`). Then the run has failed."""
    name = next((
        s["signal"] for e in entries
        if "signal" in (s := (e.get("jlink") or {}).get("session") or {})), None)
    if name is None:
        return False
    data["interrupted"] = name
    message = messages.told_to_end(name)
    issues.append(Issue("cli.interrupted", "error", message))
    lines.append(f"flash: {message}")
    return True


def exit_status(data: Mapping[str, Any], json_mode: bool, code: int) -> int:
    """In text mode the usual 128 + signal, as for Ctrl-C. The JSON output has only 0 to 5."""
    name = data.get("interrupted")
    return code if json_mode or name is None else 128 + int(signal.Signals[name])
