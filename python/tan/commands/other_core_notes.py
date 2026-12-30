# SPDX-License-Identifier: Apache-2.0
"""The note that tan halts the other M55 of a board (tan-cli#1825), beside those of `jlink_notes`.

It is there before HOLD, so also when tan is killed, and goes when the core goes on or the board has restarted.
The next tan command with this probe says it. It is about the probe: tan cannot know whether another board is
connected to it now. So it never stops anything, and only DHCSR says whether the core is halted."""
from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from tan.commands import jlink_notes
from tan.commands.flash_old_records import may_be_open
from tan.core import flash_backup as backup
from tan.core import other_core_messages as messages
from tan.core.jlink_probe import canon_serial

_FOLDER = "other-core-notes"
#: The files of this run, which tells its user about them itself.
_own: set[str] = set()


@dataclass(frozen=True)
class Note:
    path: Path
    serial: str
    usb_path: str
    core: str
    at: float
    #: a reset of the board was sent after it, but nobody saw the board restart
    reset_sent: bool = False


def _folder() -> Path | None:
    try:
        return backup.default_store(os.environ).parent / _FOLDER
    except backup.StoreError:
        return None


def _save(note: Note) -> None:
    """Without the note, the flash goes on: the warnings of this run do not need it."""
    part = note.path.with_name(f"{uuid.uuid4().hex}.tan-tmp")
    with contextlib.suppress(OSError):
        os.makedirs(note.path.parent, mode=0o700, exist_ok=True)
        part.write_text(json.dumps({
            "serial": note.serial, "usbPath": note.usb_path, "core": note.core, "at": note.at,
            "resetSent": note.reset_sent}), encoding="ascii")
        os.replace(part, note.path)


def _read(path: Path) -> Note | None:
    try:
        raw = json.loads(path.read_bytes())
        return Note(path, str(raw["serial"]), str(raw["usbPath"]), str(raw["core"]), float(raw["at"]),
                    raw.get("resetSent") is True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return None


def of(names: jlink_notes.Names) -> list[Note]:
    """Those that can be about this probe, by the rule of `jlink_notes`: another serial number or another
    USB path is another probe."""
    serial, usb_path, folder = canon_serial(names[0] or ""), names[1], _folder()
    with contextlib.suppress(OSError):
        found = [_read(path) for path in sorted(folder.glob("*.json"))] if folder is not None else []
        return [n for n in found if n is not None
                and (not serial or not n.serial or canon_serial(n.serial) == serial)
                and (not usb_path or not n.usb_path or n.usb_path == usb_path)]
    return []


def halted(names: jlink_notes.Names, core: str) -> None:
    """Before HOLD."""
    clear(names)
    if (folder := _folder()) is not None:
        _own.add(name := f"{uuid.uuid4().hex}.json")
        _save(Note(folder / name, names[0] or "", names[1] or "", core, time.time()))


def clear(names: jlink_notes.Names) -> None:
    for note in of(names):
        with contextlib.suppress(OSError):
            note.path.unlink()


def reset_sent(names: jlink_notes.Names, seen: bool) -> None:
    """After `tan reset`. `seen`: the board was seen to restart."""
    if seen:
        clear(names)
        return
    for note in of(names):
        _save(replace(note, reset_sent=True))


def say(names: jlink_notes.Names) -> None:
    """The next command with this probe."""
    for note in of(names)[-1:]:
        if not note.reset_sent and note.path.name not in _own:
            at = time.strftime("%Y-%m-%d %H:%M", time.localtime(note.at))
            jlink_notes._say(messages.held_by_earlier(note.core, at, may_be_open(*names)))
