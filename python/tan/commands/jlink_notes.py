# SPDX-License-Identifier: Apache-2.0
"""What the next session must know about a J-Link that did not end by itself (tan-cli#1731).

A J-Link that was stopped or crashed makes the probe leave USB about 3 s later, for 1 to 2 s, and
the chip can restart then. A write in that moment would be cut off. And when tan is killed, its
J-Link goes on. The write has its own record (`flash_detached`); this is for every other session of
`tan flash`, which only reads.

Each session has a note in the state folder, which goes when it ends normally. The marker in the
note finds the programs of the session (Linux). A note is a help, not a proof: when it cannot be
written, tan goes on and says nothing.

Behind a wrapper, J-Link can run on another PC, where tan cannot list it. tan goes on then, after
the wait for the probe. A session that reads can harm the board only by holding the probe or by
making it restart. For the first, the checks before the write need the probe too. The second passes
while tan waits. A refusal would never end, because nothing on this PC could ever answer it."""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_runner, jlink_running
from tan.core import flash_backup as backup
from tan.core import flow_d_messages as messages
from tan.core.atomic_write import atomic_write_bytes
from tan.core.jlink_crash import crashed
from tan.core.jlink_ending import session_end
from tan.core.jlink_probe import canon_serial

_FOLDER = "jlink-notes"
#: A line of a script that writes the flash.
WRITES = re.compile(r"^\s*load(bin|file)\b", re.M | re.I)
#: After this many seconds the probe has restarted long ago.
FRESH_S = 180.0
#: How long tan waits for an earlier J-Link that still reads. The whole read of a check takes less.
LEFT_POLLS, LEFT_POLL_S = 40, 0.25
_sleep = time.sleep


@dataclass(frozen=True)
class Note:
    path: Path
    run_id: str
    serial: str
    usb_path: str
    #: tan saw the end of the program that it started
    ended: bool
    #: its script does not write the flash
    reads: bool
    #: when the note was written: at the start, and again at the end
    at: float

    @property
    def fresh(self) -> bool:
        """`False` also for a time in the future: the clock was changed."""
        return 0 <= time.time() - self.at <= FRESH_S


def probe_names(guard: Any) -> tuple[str | None, str | None]:
    """The serial number and the USB path of the probe, as far as they are known."""
    if guard is None:
        return None, None
    return guard.serial_seen or guard.selection.serial, guard.selection.usb_path


def _store() -> Path | None:
    try:
        return backup.default_store(os.environ).parent / _FOLDER
    except backup.StoreError:
        return None


def _write(run_id: str, guard: Any, ended: bool, reads: bool = True) -> None:
    folder = _store()
    if folder is None:
        return
    serial, usb_path = probe_names(guard)
    data = {"runId": run_id, "serial": serial or "", "usbPath": usb_path or "", "ended": ended,
            "reads": reads, "at": time.time()}
    with contextlib.suppress(OSError):
        os.makedirs(folder, mode=0o700, exist_ok=True)
        atomic_write_bytes(str(folder / f"{run_id}.json"), json.dumps(data).encode())


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def _read(path: Path) -> Note | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return Note(path, str(raw["runId"]), str(raw["serial"]), str(raw["usbPath"]),
                    raw["ended"] is True, raw["reads"] is True, float(raw["at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _of(guard: Any) -> list[Note]:
    """The notes that can be about this probe. Only another serial number shows another one."""
    folder, ours = _store(), canon_serial(probe_names(guard)[0] or "")
    paths = []
    with contextlib.suppress(OSError):
        paths = sorted(folder.glob("*.json")) if folder is not None else []
    return [note for path in paths if (note := _read(path)) is not None
            and (not ours or not note.serial or canon_serial(note.serial) == ours)]


# ── around one session ──────────────────────────────────────────────────────


def left_early(guard: Any) -> None:
    """The J-Link of this probe has just crashed or was stopped."""
    _write(uuid.uuid4().hex, guard, True)


def noted(guard: Any, script: str, start: Callable[[dict[str, str]], Any]) -> Any:
    """The outcome of `start(marker)`, one J-Link session that tan waits for. `marker`: for its
    environment."""
    marker = pt.new_marker()
    (run_id,) = marker.values()
    reads = not WRITES.search(script)
    _write(run_id, guard, False, reads)
    normal = False
    try:
        outcome = start(marker)
        normal = not crashed(outcome.returncode) and session_end(
            outcome.stdout, outcome.stderr, outcome.returncode, started=outcome.started,
            timed_out=outcome.timed_out).ended
        return outcome
    finally:
        if normal and (folder := _store()) is not None:
            _remove(folder / f"{run_id}.json")
        elif not normal:
            _write(run_id, guard, True, reads)


# ── before the next one ─────────────────────────────────────────────────────


def _runs(note: Note, jlink_exe: str | None) -> list[str] | None:
    """The programs of this session that run, for a message; `None`: no one does, or tan cannot
    tell."""
    pids = pt.marked_pids(note.run_id) if sys.platform.startswith("linux") else None
    if pids is not None:
        return pt.named(pids) or None
    if not note.ended and jlink_running.running(jlink_exe):
        return ["a J-Link that tan cannot name"]
    return None


def still_run(guard: Any, jlink_exe: str | None) -> str | None:
    """The refusal when a program of an earlier session still runs after a short wait."""
    found: list[str] = []
    notes = _of(guard)
    for n in range(LEFT_POLLS + 1):
        found = [name for note in notes for name in _runs(note, jlink_exe) or ()]
        if not found:
            return None
        if n == 0:
            _say(messages.waits_for_earlier(found))
        if n < LEFT_POLLS:
            _sleep(LEFT_POLL_S)
    return messages.earlier_runs(found, all(n.reads for n in notes))


def rest(guard: Any) -> bool:
    """After a J-Link that was stopped or crashed: wait until the probe stays on USB. `False`: it
    did not. Without a fresh note there is no wait."""
    notes = _of(guard)
    if any(note.fresh for note in notes):
        _say(messages.WAITS_FOR_PROBE)
        if not jlink_runner.wait_until_stable(guard):
            return False
    for note in notes:
        _remove(note.path)
    return True


def _say(text: str) -> None:
    # The terminal may be closed.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)
