# SPDX-License-Identifier: Apache-2.0
"""The choice of the probe while one of them restarts (tan-cli#1745).

A J-Link that was stopped makes its probe leave USB for a moment (`jlink_notes`). In that moment "there is
no such probe" would be a wrong answer, and with two boards the only probe that tan sees is the other
board. So tan waits before it chooses when a note names a probe that is missing now and that could change
the choice. It only looks at the USB devices here; `jlink_notes.rest` still waits before any J-Link.

When the probe does not come back, a command that writes, resets or loads does not take the other one. A
clean end of J-Link leaves no note, so boards can be exchanged at any time after it."""
from __future__ import annotations

import math
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tan.commands import jlink_detached, jlink_notes, jlink_runner
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.core import jlink_session as js
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS, CODE_NOT_FOUND, ProbeEnumerationError, ProbeSelection, canon_serial, changes_the_choice,
    resolve_probe_selection,
)

#: As long as `wait_until_stable`, from the end of that J-Link on.
WAIT_S = js.RECOVERY_POLLS * js.RECOVERY_POLL_S


def chosen(
    on_usb: Callable[[], Any], *, cli_serial: str | None = None, cli_usb_path: str | None = None,
    manifest_serial: str | None = None, reads: bool = False,
) -> tuple[ProbeSelection, Any]:
    """The selection, and the probes on USB that it is from (`None`: tan cannot see them). `reads`: the
    command does not write, reset or load, so it may go on with another probe, and says so."""
    found, in_vain = _waited(on_usb, cli_serial, cli_usb_path, manifest_serial)
    selection, probes = found
    if selection.refusal_code is not None or not probes:
        return found
    lost = [n for n in _notes() if (n.serial or n.usb_path) and (n.run_id in in_vain or _unanswered(n) or _recent(n))
            and _changes(found, n)]
    if not lost:
        return found
    note = max(lost, key=lambda n: n.at)
    if reads:
        jlink_notes._say(messages.takes_another(_names(note), (selection.serial or "", selection.usb_path or "")))
        return found
    for n in lost:
        if not n.ended and not n.sought_at:
            _remember(n, stops=True)
    # A missing file has no time either. Then each write stops, because no command can see this one.
    forgets = any(not n.ended and not getattr(jlink_notes._read(n.path), "sought_at", 0) for n in lost)
    return replace(selection, refusal_code=CODE_AMBIGUOUS, missing=_names(note),
                   forgets=str(note.path.parent) if forgets else None), probes


def _notes() -> list[jlink_notes.Note]:
    notes = jlink_notes._all()
    return [*notes, *(w for w in _killed_writes() if w.run_id not in {n.run_id for n in notes})]


def _killed_writes() -> list[jlink_notes.Note]:
    """A write has no note, only its record. When tan is killed together with its J-Link, nobody else knows
    that the probe can restart."""
    try:
        records, _damaged = backup.read_store(backup.default_store(os.environ))
    except backup.StoreError:
        return []
    return [
        jlink_notes.Note(
            (jlink_notes._store() or Path()) / f"{r.path.name}.json", r.path.name, r.probe_serial or "",
            r.usb_path or "", False, True, _created(r), _created(r))
        for r in records if r.jlink_may_run and not r.write_ended
        and not (r.session and jlink_detached.ended_well(r.session))]


def _created(record: backup.Record) -> float:
    return datetime.strptime(record.created, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=UTC).timestamp()


def _names(note: jlink_notes.Note) -> tuple[str, str]:
    return note.serial, note.usb_path or note.last_path


def _unanswered(note: jlink_notes.Note) -> bool:
    """A command has waited in vain, but it only read, so no write has stopped yet."""
    return not note.ended and note.sought == note.at and not note.sought_at


def _recent(note: jlink_notes.Note) -> bool:
    """Without a seen end, the J-Link can have run for a long time. So its start counts, and the first write
    that stopped too. `at` does not: it moves on as long as a program of that J-Link runs."""
    now = jlink_notes.time.time()
    times = (note.at,) if note.ended else (note.since, note.sought_at)
    return any(abs(now - t) <= jlink_notes.FRESH_S for t in times)  # below 0: the clock was changed


def _waited(
    on_usb: Callable[[], Any], cli_serial: str | None, cli_usb_path: str | None, manifest_serial: str | None,
) -> tuple[tuple[ProbeSelection, Any], set[str]]:
    """The choice, and the IDs of the notes for whose probes this command has waited in vain."""

    def look() -> tuple[ProbeSelection, Any]:
        try:
            probes = on_usb()
        except ProbeEnumerationError as err:
            return ProbeSelection(
                None, cli_usb_path, "unpinned", None, refusal_code=CODE_NOT_FOUND,
                refusal=f"cannot read the USB device tree reliably ({err})"), None
        return resolve_probe_selection(
            probes, cli_serial=cli_serial, cli_usb_path=cli_usb_path, manifest_serial=manifest_serial
        ), probes

    found = look()
    if not (missing := _missing(found, _notes())):
        return found, set()
    latest = max(missing, key=_left_s)
    # With a list that cannot be read, tan does not know which one is missing.
    names = _names(latest) if found[1] is not None else ("", "")
    jlink_notes._say(messages.waits_for_missing(*names, latest.broken, math.ceil(_left_s(latest))))
    for _ in range(js.RECOVERY_POLLS):
        jlink_runner._sleep(js.RECOVERY_POLL_S)
        found = look()
        if not (missing := _missing(found, missing)):
            return found, set()
    for note in missing:
        if not note.ended:  # its age says nothing, and it must not make each later command wait
            _remember(note)
    return found, {n.run_id for n in missing}


def _remember(note: jlink_notes.Note, stops: bool = False) -> None:
    """The wait in vain, and that a write `stops` for it. Another command can have changed or removed the note
    during the wait. That one knows more."""
    now = jlink_notes._read(note.path)
    if now is None and note in _killed_writes():
        now = note  # its first file
    if now is not None and (now.run_id, now.at, now.ended) == (note.run_id, note.at, note.ended):
        # The first time stays, so that a note whose `at` moves on does not stop a write for ever.
        jlink_notes._write(replace(
            now, sought=now.at, sought_at=now.sought_at or (jlink_notes.time.time() if stops else 0.0)))


def _left_s(note: jlink_notes.Note) -> float:
    """How long its probe can still take to come back. Without a seen end, that J-Link perhaps ended just
    now, so the whole time, but only once."""
    if not note.ended:
        return 0.0 if note.sought == note.at else WAIT_S
    since = jlink_notes.time.time() - note.at
    return max(0.0, WAIT_S - since) if since >= 0 else WAIT_S if since > -WAIT_S else 0.0


def _missing(found: tuple[ProbeSelection, Any], notes: list[jlink_notes.Note]) -> list[jlink_notes.Note]:
    return [n for n in notes if _left_s(n) > 0 and _changes(found, n)]


def _changes(found: tuple[ProbeSelection, Any], note: jlink_notes.Note) -> bool:
    return changes_the_choice(*found, canon_serial(note.serial), note.usb_path or note.last_path)
