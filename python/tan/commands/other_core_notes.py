# SPDX-License-Identifier: Apache-2.0
"""The note that tan halts the other M55 of a board (tan-cli#1825), beside those of `jlink_notes`.

It is there before HOLD, so also when tan is killed, and goes only when tan has seen that the core goes on. The
next tan command with this probe says it, also when it stops before its first J-Link. It is about the probe: tan
cannot know whether another board is connected to it now. So it stops no write and no reset, and only DHCSR says
whether the core is halted. It stops only a `tan probe` that would connect to the halted core (`refuses`)."""
from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from tan.commands import jlink_notes
from tan.commands.flash_old_records import may_be_open
from tan.core import flash_backup as backup
from tan.core import other_core_messages as messages
from tan.core.jlink_probe import canon_serial
from tan.core.other_core_plan import writes_with
from tan.core.ram_run import E8_SILICON, PROVEN_PORTS

_FOLDER = "other-core-notes"
#: The files of this run, which tells its user about them itself.
_own: set[str] = set()
#: The files that this run has told its user about.
_told: set[str] = set()


@dataclass(frozen=True)
class Note:
    path: Path
    serial: str
    usb_path: str
    core: str
    at: float
    #: a reset of the board was sent after it, but nobody saw that this core runs
    reset_sent: bool = False
    #: the core was halted already, and no active note said that tan did it. So this note never tells tan that it
    #: may release the core. The notes from before stay beside it.
    halted_before: bool = False


def _folder() -> Path | None:
    try:
        return backup.default_store(os.environ).parent / _FOLDER
    except backup.StoreError:
        return None


def _save(note: Note) -> bool:
    """Is it there? Without it the flash goes on: the warnings of this run do not need it."""
    part = note.path.with_name(f"{uuid.uuid4().hex}.tan-tmp")
    try:
        os.makedirs(note.path.parent, mode=0o700, exist_ok=True)
        part.write_text(json.dumps({
            "serial": note.serial, "usbPath": note.usb_path, "core": note.core, "at": note.at,
            "resetSent": note.reset_sent, "haltedBefore": note.halted_before}), encoding="ascii")
        os.replace(part, note.path)
    except OSError:
        with contextlib.suppress(OSError):
            part.unlink()
        return False
    return True


def _read(path: Path) -> Note | None:
    try:
        raw = json.loads(path.read_bytes())
        return Note(path, str(raw["serial"]), str(raw["usbPath"]), str(raw["core"]), float(raw["at"]),
                    raw.get("resetSent") is True, raw.get("haltedBefore") is True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return None


def of(names: jlink_notes.Names) -> list[Note]:
    """Those that can be about this probe, by the rule of `jlink_notes`: another serial number or another
    USB path is another probe. Only for what tan says, and to refuse a session: see `sure`."""
    serial, usb_path, folder = canon_serial(names[0] or ""), names[1], _folder()
    with contextlib.suppress(OSError):
        found = [_read(path) for path in sorted(folder.glob("*.json"))] if folder is not None else []
        return [n for n in found if n is not None
                and (not serial or not n.serial or canon_serial(n.serial) == serial)
                and (not usb_path or not n.usb_path or n.usb_path == usb_path)]
    return []


def sure(names: jlink_notes.Names, own: Path | None = None) -> list[Note]:
    """Those that are about this very probe: the same serial number, or the same USB path when neither has a
    serial number, or no name at all on both sides. `own`: the note of this entry, also when it was saved
    before tan knew the probe. Only these tell tan what it may do, and only these are removed."""
    serial, usb_path = canon_serial(names[0] or ""), names[1] or ""
    return [n for n in of(names) if n.path == own or canon_serial(n.serial) == serial and (
        bool(serial) or n.usb_path == usb_path)]


def by_tan(names: jlink_notes.Names, core: str, after_reset: bool = False) -> bool:
    """An earlier tan has halted `core`, and it was not halted before. `after_reset`: a reset of the board was
    sent since then, so a debugger can have halted it, too."""
    return any(n.core == core and n.reset_sent is after_reset and not n.halted_before for n in sure(names))


def halted(
    names: jlink_notes.Names, core: str, own: Path | None = None, before: bool = False,
) -> Path | None:
    """Before HOLD. The older notes of this probe go only when the new one is there. `None`: it is not, and
    tan has said so. `before`: `Note.halted_before`; then only `own` goes, and `put_back` can follow."""
    if (folder := _folder()) is not None:
        path = folder / f"{uuid.uuid4().hex}.json"
        _own.add(path.name)
        older = [n for n in sure(names, own) if not before or n.path == own]
        if _save(Note(path, names[0] or "", names[1] or "", core, time.time(), halted_before=before)):
            _remove(older)
            return path
    jlink_notes._say(messages.no_note(core))
    return None


def _remove(notes: list[Note]) -> None:
    for note in notes:
        with contextlib.suppress(OSError):
            note.path.unlink()


def clear(names: jlink_notes.Names, own: Path | None = None) -> None:
    _remove(sure(names, own))


def put_back(names: jlink_notes.Names, own: Path | None, may_be_open: bool, good: bool) -> None:
    """At the end of the entry, only for notes `halted_before`. `may_be_open`: this write or an earlier one. Then
    the own note stays, and takes the place of the older ones. Else it goes, and what was there before counts
    again; after a `good` write also those go that failed writes left."""
    notes = [n for n in sure(names, own) if n.halted_before]
    if not may_be_open:
        _remove([n for n in notes if good or n.path == own])
    elif any(n.path == own for n in notes):  # not when tan could not save it
        _remove([n for n in notes if n.path != own])


def reset_sent(names: jlink_notes.Names, own: Path | None = None) -> None:
    """After `tan reset`, or after a good flash whose core does not answer, before or after the write: the note
    stays, but it blocks nothing and tan does not say it any more. Also when the console showed a restart: that
    is only one core. That a reset starts the halted one, too, was measured on one module (`other_core_board`)."""
    for note in sure(names, own):
        _save(replace(note, reset_sent=True))


def refuses(names: jlink_notes.Names, address: int | None, source: Callable[[str], str | None]) -> str | None:
    """Why `tan probe` must not connect: a core of this board is halted, and tan did not give J-Link the
    port of the other one. `address`: the one that it gave, `None` when J-Link chooses. `source`: how tan
    would get the port of a core (`probe_plan.ap_pin`)."""
    for note in of(names):
        other = writes_with(note.core)
        if not note.reset_sent and address != PROVEN_PORTS[E8_SILICON][other]:
            return messages.probe_refused(
                note.core, other, source(other), str(note.path), may_be_open(*names), note in sure(names))
    return None


def say(names: jlink_notes.Names, *, refused: bool = False, flash: bool = False) -> None:
    """The next command with this probe: the newest note that is not marked `reset_sent`, first of the `sure`
    ones, once in a run. The caller has the lock of the probe, else the note can be of a tan that works now. Only
    where tan could not take a lock, and saw no other flash, a lease goes on without it. `refused`: the command
    stops now. Then a J-Link may still write, and the refusal has the next step. `flash`: a `tan flash` starts,
    also one with `west`: its J-Link writes soon. Neither gets a way out here, above all no restart."""
    active, ours = [note for note in of(names) if not note.reset_sent], sure(names)
    if not active or any(note.path.name in _own for note in active):
        return
    note = max(active, key=lambda n: (n in ours, n.at))
    if note.path.name in _told:
        return
    _told.add(note.path.name)
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(note.at))
    said = messages.held_by_earlier(note.core, at, None if note in ours else str(note.path), refused)
    way_out = "" if refused or flash else may_be_open(*names) or f" {messages.RESET}"
    jlink_notes._say(f"{said}{way_out}")
