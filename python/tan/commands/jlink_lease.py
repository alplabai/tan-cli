# SPDX-License-Identifier: Apache-2.0
"""Who may start J-Link now (tan-cli#1731)? Two J-Links on one probe can cut off a write. J-Link's list
of the probes opens each probe that it sees; whether that disturbs a write was not measured. So each
command takes the lock of its probe before its first J-Link and keeps it to its last one: `tan flash` in `SectorGuard`, all others with a `Lease`, which
`jlink_runner` holds. When another command has the lock, tan waits a moment and then refuses.

A `Lease` also looks for the J-Link of an earlier tan that was killed: a write has a record
(`flash_backup`), every other session a note (`jlink_notes`). It never changes a record; only
`tan flash` asks about one and closes it.

It covers one user with one state folder. Another user, also root with `sudo`, and another
`XDG_STATE_HOME` have their own locks."""
from __future__ import annotations

import contextlib
import os
import random
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.commands import flash_old_records as old_records
from tan.commands import flash_detached, jlink_detached, jlink_notes, jlink_program, jlink_running
from tan.commands import other_core_notes
from tan.commands.jlink_runner import STILL_RUNNING
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.core.jlink_probe import CODE_VERIFY_FAILED, canon_serial

#: So long tan waits for another command, and after so long it says that.
WAIT_S, SAY_AFTER_S = 10.0, 1.0
#: The ends of the codes `flash.probe-busy` and `flash.jlink-still-running` (`jlink_runner.refusal`).
CODE_BUSY, CODE_STILL_RUNNING = "busy", STILL_RUNNING
_sleep, _clock = time.sleep, time.monotonic


class Busy(Exception):
    """Another command has the probe."""

    def __init__(self, holder: backup.Holder | None, how: str) -> None:
        super().__init__(how)
        self.holder, self.how = holder, how


def me(command: str) -> backup.Holder:
    return backup.Holder(command, os.getpid(), jlink_program.started_at(os.getpid()) or "")


def _works(path: Path) -> backup.Holder | None:
    """The tan that has this lock, when it said so and still runs."""
    holder = backup.holder_of(path)
    known = holder is not None and holder.start and (
        jlink_program.started_at(holder.pid) == holder.start)
    return holder if known else None


def lock(
    locks: contextlib.ExitStack, store: Path, names: jlink_notes.Names, holder: backup.Holder,
    first: bool = True,
) -> None:
    """Take the lock of the probe `names` until `locks` closes, or raise `Busy`. `first`: no other
    command may use this probe under another name either; with a lock already held, the others have
    looked at that one. A `tan flash` does not wait for another one: that would write a second
    program over the first one without a word."""
    start, said = _clock(), False
    own = backup.lock_path(store, *names)
    while True:
        # Not kept while tan waits, or two commands could wait for each other.
        with contextlib.ExitStack() as mine:
            path: Path | None = own
            if mine.enter_context(backup.probe_lock(store, *names, holder)):
                path = backup.other_run_can_be_it(store, *names) if first else None
            if path is None:
                locks.push(mine.pop_all())
                return
        other, waited = _works(path), _clock() - start
        if waited >= WAIT_S or (
                other is not None and other.command == holder.command == backup.FLASH):
            raise Busy(other, _how(store, path, own))
        if waited >= SAY_AFTER_S and not said:
            said = True
            jlink_notes._say(messages.waits(other, WAIT_S))
        _sleep(random.uniform(0.1, 0.4))  # not in step with the other one


def _how(store: Path, path: Path, own: Path) -> str:
    unnamed = backup.lock_path(store, None, None)
    return (messages.SAME_PROBE if path == own else messages.UNNAMED_PROBE if path == unnamed
            else messages.WE_UNNAMED if own == unnamed else messages.SAME_SERIAL)


@dataclass(frozen=True)
class Refusal:
    #: the end of the issue code
    code: str
    message: str


class Lease:
    """The right of one command to start J-Link on its probe."""

    def __init__(self, command: str, guard: Any, jlink_exe: str) -> None:
        self.guard, self.jlink_exe, self.holder = guard, jlink_exe, me(command)
        self._locks = contextlib.ExitStack()
        self._key: tuple[str, str] | None = None
        self._paths: list[Path] = []
        #: why tan cannot see everything, and what it has said
        self._blind, self._said = "", set[str]()

    def take(self, names: jlink_notes.Names) -> Refusal | None:
        """Before each J-Link; it costs only something when tan has learned the name of the probe."""
        key, look = old_records.probe_key(*names), self._key is None
        if key == self._key:
            return None
        locks, paths = contextlib.ExitStack(), []
        try:
            store = backup.default_store(os.environ)
            try:
                lock(locks, store, names, self.holder, look)
                paths = [backup.lock_path(store, *names)]
            except backup.StoreError as err:
                # Reading must stay possible, also with a home folder that is full or read-only. A
                # write that tan can see without the lock stops it all the same.
                if (path := _writer(store, names)) is not None:
                    raise Busy(_works(path), _how(store, path, backup.lock_path(store, *names))) from err
                self._blind = str(err)
                look = True
            refused = self._look(store, names) if look else None
        except Busy as busy:
            return Refusal(CODE_BUSY, messages.busy(busy.holder, busy.how))
        except backup.StoreError as err:  # there is no folder at all
            self._blind = str(err)
            refused = None
        except BaseException:
            locks.close()
            raise
        if refused is not None:
            if paths:  # with the lock; also for `tan reset`, which does not reach the board now
                other_core_notes.say(names, refused=True)
            locks.close()
            return refused
        self._key = key
        if paths:  # else the lock under the name before is better than none
            self._locks.close()
            self._locks, self._paths = locks, paths
        if self._blind:
            self._say_once("no lock", messages.no_lock(self._blind))
        return None

    def _say_once(self, about: str, text: str) -> None:
        if about not in self._said:
            self._said.add(about)
            jlink_notes._say(text)

    def _look(self, store: Path, names: jlink_notes.Names) -> Refusal | None:
        """What an earlier tan left. After that, wait for a probe that can restart."""
        try:
            write = self._earlier_write(store, names)
        except backup.StoreError as err:
            self._blind = str(err)
            write = None
        if write is not None:
            return Refusal(CODE_STILL_RUNNING, write)
        if (text := jlink_notes.still_run(self.guard, self.jlink_exe)) is not None:
            return Refusal(CODE_STILL_RUNNING, messages.for_a_reader(text))
        if not jlink_notes.rest(self.guard, self.jlink_exe):
            return Refusal(CODE_VERIFY_FAILED, messages.for_a_reader(
                jlink_notes.messages.probe_not_stable()))
        if self.holder.command != "tan reset":  # what the note advises; it marks the note itself
            # `west flash` starts its J-Link at once, and that must end before a restart.
            other_core_notes.say(names, flash=self.holder.command == backup.FLASH)
        return None

    def _earlier_write(self, store: Path, names: jlink_notes.Names) -> str | None:
        """The refusal while the J-Link of a write whose tan has gone runs, or can run."""
        records, damaged = backup.read_store(store)
        ours = old_records.probe_key(*names)
        attached = getattr(self.guard, "snapshot", None) or ()
        for record in reversed(records):
            if not record.jlink_may_run or not old_records.can_be(record, ours) or (
                    old_records.writes_to_another(record, ours, attached)):
                continue
            runs = record.session and jlink_detached.session_runs(record.session)
            theirs = record.probe_serial if not ours[0] else None
            if runs is jlink_detached.Runs.YES:
                return runs_text(record.path, record.session or "", theirs)
            if runs is jlink_detached.Runs.NO or record.write_ended and not record.session:
                continue
            listed = jlink_running.running(self.jlink_exe)
            if listed is False and record.wrapper is False and not record.session:
                continue
            if listed:
                return messages.write_perhaps_runs(str(record.path), theirs)
            command = jlink_notes.way_out(names, [record.path.name], self.jlink_exe)
            return messages.write_unknown(str(record.path), command, theirs)
        unread = []
        for found, serial, sessions in _damaged_ones(store, records, damaged):
            if ours[0] and serial and serial != ours[0]:
                continue
            for session in sessions:
                if jlink_detached.session_runs(session) is jlink_detached.Runs.YES:
                    return runs_text(found.path, session, None if ours[0] else serial)
            unread.append((str(found.path), found.reason))
        if unread:
            self._say_once("damaged", messages.damaged(unread))
        return None

    def only_reads(self) -> None:
        """Tell the others that this command does not change the board any more."""
        self.holder = replace(self.holder, only_reads=True)
        for path in self._paths:
            backup.set_holder(path, self.holder)

    def close(self) -> None:
        self._locks.close()
        self._key, self._paths = None, []


def _writer(store: Path, names: jlink_notes.Names) -> Path | None:
    """The lock of a `tan flash` that works now and can mean this probe, without taking a lock."""
    for path in backup.locks_that_can_be_it(store, *names):
        if (holder := _works(path)) is not None and holder.command == backup.FLASH:
            return path
    return None


def runs_text(record: Path, session: str, serial: str | None) -> str:
    programs, log, over = jlink_detached.left_by(session)
    return messages.write_runs(str(record), programs, log, over, serial)


def _damaged_ones(
    store: Path, records: list[backup.Record], damaged: list[backup.Damaged],
) -> Iterator[tuple[backup.Damaged, str | None, list[str]]]:
    """Each with the serial number of its probe and its session, as far as they can be read, also from
    the format of a newer tan. Without its session, every session that no good record names counts."""
    for found in damaged:
        raw = backup.raw_manifest(found.path)
        serial, session = raw.get("probeSerial"), raw.get("session")
        if isinstance(session, str) and session:
            sessions = [session]
        elif "session" in raw or not raw:
            known = {os.path.normcase(r.session) for r in records if r.session}
            sessions = [f for f in flash_detached.folders(store) if os.path.normcase(f) not in known]
        else:
            sessions = []
        yield found, canon_serial(serial) if isinstance(serial, str) and serial else None, sessions


def write_runs(jlink_exe: str | None = None) -> str | None:
    """Why J-Link can write the flash through any probe of this PC now, for a command that must not
    wait. One look, which takes no lock."""
    try:
        store = backup.default_store(os.environ)
        for path in backup.lock_files(store):
            if (holder := _works(path)) is not None and holder.command == backup.FLASH:
                return messages.works_now(holder)
        records, damaged = backup.read_store(store)
        marked = [r for r in records if r.jlink_may_run and r.session]
        sessions = [r.session for r in marked]
        sure = len(sessions)
        for *_, more in _damaged_ones(store, records, damaged):
            sessions += more
        for n, session in enumerate(sessions):
            runs = jlink_detached.session_runs(session)
            if runs is jlink_detached.Runs.YES and not jlink_detached.left_by(session)[2]:
                return messages.EARLIER_RUNS
            if runs is jlink_detached.Runs.UNKNOWN and n < sure:
                return messages.earlier_unknown(jlink_notes.way_out(
                    (marked[n].probe_serial, None if marked[n].probe_serial else marked[n].usb_path),
                    [marked[n].path.name], jlink_exe))
        if (note := jlink_notes.west_runs()) is not None:
            return messages.EARLIER_RUNS if not note.unproven else messages.earlier_unknown(
                jlink_notes.way_out((note.serial, note.usb_path), [note.run_id], jlink_exe))
    except (backup.StoreError, OSError):
        pass  # then nobody can have written its name there either
    return None
