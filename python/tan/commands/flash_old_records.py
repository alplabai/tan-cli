# SPDX-License-Identifier: Apache-2.0
"""What earlier MRAM writes left in the backup store, seen from one new write (tan-cli#1712).

1. `check`, under the lock of the probe and before the first J-Link, also a listing: a J-Link of an
   earlier flash may still write. The session folder in its record shows whether it runs. Without a clear answer
   from there, any J-Link on this PC stops the new flash. When tan cannot see it, because it ran
   behind a wrapper or the programs cannot be listed, only the user can know. A write that has
   ended is no question, also when a session after it was interrupted (`jlink_notes`).
2. `fill`, after the board was read: put back data that the board has lost, if the user says so.
3. `close`, after a good write: in its sectors, the older records of this probe do not count any
   more. So only the newest record of a sector ever leads to a question, and none does after a write
   that J-Link called good (`write_good`: tan could not compare it, because its program slept).

An answer counts only for the records that its question names (`old_data_question.Question`). The
answer to 1 also counts for 2 when the lost data is only in those records. A record of another
serial number or another chip ID is never used."""
from __future__ import annotations

import contextlib
import os
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_detached, jlink_detached, jlink_notes, jlink_running
from tan.commands.flash_sessions import known_chip
from tan.core import flash_backup as backup
from tan.core import flash_rerun as rerun
from tan.core import flow_d_messages as messages
from tan.core import jlink_lease_messages as lease_messages
from tan.core import old_data_question as questions
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import hex_addr
from tan.core.jlink_output import same_id
from tan.core.old_data_question import KEEP, OTHER_BOARD, RESTORE, Question, Saved
from tan.core.open_flash_record import can_be, newest_open, probe_key, record_key
from tan.core.sector_pad import Region

PROBE_BUSY = "flash.probe-busy"
DAMAGED = "flash.backup-damaged"
STILL_RUNNING = "flash.jlink-still-running"
MISSING = "flash.old-data-missing"

_UNNAMED = ("", "")
#: The first bytes of a program for Linux, Windows and macOS (one CPU, or several).
_PROGRAM_STARTS = (
    b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


class Refused(FlashPlanError):
    """Nothing was written. `code` is the issue code, or `probe_code` one of `jlink_probe`."""

    def __init__(self, code: str | None, message: str, probe_code: str | None = None) -> None:
        super().__init__(message)
        self.code, self.probe_code = code, probe_code


def writes_to_another(
    record: backup.Record, ours: tuple[str, str], attached: Collection[tuple[str, str]],
) -> bool:
    """Two probes can have the same serial number. While its J-Link runs, the probe of `record`
    stays where it is; so when both are on USB now, it is not the one of this run."""
    probe = record_key(record)
    return (probe[0] == ours[0] and "" not in (probe[1], ours[1]) and probe[1] != ours[1]
            and {(path, serial) for serial, path in (probe, ours)} <= {*attached}
            and bool(record.session)
            and jlink_detached.session_runs(record.session) is jlink_detached.Runs.YES)


def _has_data(record: backup.Record, still_open: bool = False) -> bool:
    """`still_open`: only in the sectors that no later flash has written."""
    return any(s.old.count(0xFF) != len(s.old) for s in record.sectors
               if not still_open or s.state == backup.OPEN)


def _oldest_with_data(records: list[backup.Record]) -> backup.Record | None:
    """The records are sorted by time. After an interrupted flash, a later record can hold only
    the 0xFF that the interrupted one left."""
    return next((r for r in records if _has_data(r)), None)


def _saved(records: Sequence[backup.Record]) -> list[Saved]:
    """Each record one time."""
    return list(dict.fromkeys(
        Saved(str(r.path), r.created, r.probe_serial or "", r.usb_path or "") for r in records))


def is_wrapper(jlink_exe: str | None) -> bool | None:
    """The program that tan starts is a script, so J-Link itself can run on another PC, or under
    another name. `None`: tan cannot read it. A compiled wrapper is not seen."""
    try:
        with open(jlink_exe or "", "rb") as fh:
            head = fh.read(4)
    except (OSError, ValueError):
        return None
    return not head.startswith(_PROGRAM_STARTS)


def _script(records: Sequence[backup.Record]) -> str | None:
    """The script that started the J-Link of the first of them that had one; empty without a
    name."""
    for record in records:
        if record.wrapper:
            return (record.session and jlink_detached.program(record.session)) or ""
    return None


def with_open(message: str, serial: str | None, usb_path: str | None) -> str:
    """The message when tan cannot open the probe. An earlier flash of this board can have left an
    incomplete program there, and tan could not look at it."""
    return message + earlier_open(serial, usb_path)


def earlier_open(serial: str | None, usb_path: str | None) -> str:
    """The sentence about the newest flash that did not end well and can be of the board on this probe,
    or `""`."""
    with contextlib.suppress(backup.StoreError, OSError):
        records, _damaged = backup.read_store(backup.default_store(os.environ))
        ours = probe_key(serial, usb_path)
        if (record := newest_open(records, ours)) is not None:
            same = bool(ours[0]) and record_key(record)[0] == ours[0]
            return messages.earlier_open(str(record.path), same)
    return ""


def may_be_open(serial: str | None, usb_path: str | None) -> str:
    """`earlier_open` with the way out, and also a text when tan cannot read a record: it can be of a flash
    of this board that did not end well. Without a serial number and a path: any flash on this PC."""
    if said := earlier_open(serial, usb_path):
        return f"{said} To repair it, run that `tan flash` again."
    try:
        damaged = backup.read_store(backup.default_store(os.environ))[1]
    except (backup.StoreError, OSError) as err:
        why = str(err)
    else:
        if not damaged:
            return ""
        why = f"{damaged[-1].path}: {damaged[-1].reason}"
    return (f" tan cannot read the record of an earlier flash ({why}), so the board may hold an incomplete "
            "program: keep it switched on. A normal `tan flash` to the MRAM says what to do about that, and "
            "writes nothing before.")


class OldRecords:
    """`block`: `report["jlink"]` of the entry. `serial`, `usb_path`: the probe of this run."""

    def __init__(
        self, ctx: Any, entry_id: str, store: Path, serial: str | None, usb_path: str | None,
        jlink_exe: str | None, block: dict[str, Any],
        attached: Collection[tuple[str, str]] = (), said: Mapping[Path, str] | None = None,
    ) -> None:
        self.ctx, self.entry_id, self.store = ctx, entry_id, store
        self.probe, self.ours = (serial or "", usb_path or ""), probe_key(serial, usb_path)
        self.jlink_exe, self.block = jlink_exe, block
        self.open: list[backup.Record] = []
        #: The probes on USB, each with its path and serial number, when tan can see them.
        self.attached = attached
        #: What the user said about each record: to the question about J-Link, and in total.
        self.first_said: dict[Path, str] = dict(said or {})
        self.said: dict[Path, str] = dict(self.first_said)
        #: The partly covered sectors, as the board had them before the write.
        self.read: Mapping[int, bytes] = {}
        #: The same sectors with the lost data in them, when this run puts it back.
        self.put_back: Mapping[int, bytes] = {}
        #: After a good write: the addresses of the programs of an older record that it did not write again.
        self.not_written: dict[Path, list[str]] = {}

    # ── before J-Link starts ────────────────────────────────────────────────

    def check(self) -> None:
        self._adopt()
        records, damaged = backup.read_store(self.store)
        if damaged:
            raise Refused(DAMAGED, messages.backup_damaged(str(damaged[0].path), damaged[0].reason))
        flash_detached.delete_ended(self.store, [r.session for r in records])
        mine = [r for r in records if can_be(r, self.ours) and not writes_to_another(
            r, self.ours, self.attached)]
        marked = [r for r in mine if r.jlink_may_run]
        cleared = {}
        if marked:
            with contextlib.ExitStack() as locks:
                cleared = self._check_marked(marked, self._lock_others(marked, locks))
        self.open = [
            r for r in (cleared.get(r.path, r) for r in mine) if r.state == backup.OPEN]
        self.show()

    def _adopt(self) -> None:
        """Give interrupted records their real name. The lock of their probe shows that no other
        tan is just saving them; without it they stay as they are."""
        for record in backup.unfinished(self.store):
            probe = record_key(record)
            if probe == self.ours:
                backup.adopt(record)
            elif self._may_lock(probe):
                with backup.probe_lock(self.store, probe[0] or None, probe[1] or None) as held:
                    if held and record.path.is_dir():
                        backup.adopt(record)

    def _may_lock(self, probe: tuple[str, str]) -> bool:
        """A run without a name for its probe leaves the locks of named probes alone."""
        return probe == _UNNAMED or bool(self.ours[0] and probe[0] == self.ours[0])

    def _lock_others(
        self, marked: list[backup.Record], locks: contextlib.ExitStack,
    ) -> set[tuple[str, str]]:
        """The probes whose marks this run may clear: it holds their locks, so no other tan uses
        them. Beside the own probe these are runs without a probe, and the same serial number with
        another or no USB path. A run saves its record before its J-Link starts, so without the
        lock this run could clear the mark of one that is alive."""
        held = {self.ours}
        for probe in sorted({record_key(r) for r in marked} - held):
            if not self._may_lock(probe):
                continue
            if not locks.enter_context(
                    backup.probe_lock(self.store, probe[0] or None, probe[1] or None)):
                raise Refused(PROBE_BUSY, lease_messages.busy(
                    None, lease_messages.UNNAMED_PROBE if probe == _UNNAMED
                    else lease_messages.SAME_SERIAL, messages.FLOW_D.wrote_nothing))
            held.add(probe)
        return held

    def _check_marked(
        self, marked: list[backup.Record], ended: set[tuple[str, str]],
    ) -> dict[Path, backup.Record]:
        """Clear the marks of `ended` when no J-Link runs: the changed records by their path."""
        sessions = {
            r.path: jlink_detached.session_runs(r.session) for r in marked if r.session}
        if runs := [r for r in marked if sessions.get(r.path) is jlink_detached.Runs.YES]:
            raise Refused(STILL_RUNNING, messages.session_runs(
                str(runs[0].path), *jlink_detached.left_by(runs[0].session)))
        self._ask_about([
            r for r in marked if sessions.get(r.path) is not jlink_detached.Runs.NO
            and not (r.write_ended and r.session is None) and r.path not in self.first_said], ended)
        cleared = {}
        for record in (r for r in marked if record_key(r) in ended):
            # Before the mark goes: tan can be stopped in between. Without a USB path: the probe can
            # have another one now, and another probe can have the same serial number.
            if not record.write_ended and not (
                    record.session and jlink_detached.ended_well(record.session)):
                jlink_notes.left_early((self.probe[0], None), record.usb_path)
            cleared[record.path] = backup.set_jlink_may_run(record, False)
            if sessions.get(record.path) is jlink_detached.Runs.NO:
                self._keep_output(record)
        return cleared

    def _keep_output(self, record: backup.Record) -> None:
        """The output of a write that no tan waited for, as a transcript of this run
        (`jlink.earlierWrites`). Then its folder can go."""
        out, err = flash_detached.output_of(record.session)
        log = fc._save_session_log(
            self.ctx, record.entry, "interrupted-write", "", fc._Outcome(False, out, err))
        self.block.setdefault("earlierWrites", []).append({"folder": str(record.path), **log})
        if log["transcriptPath"]:
            flash_detached._remove(record.session)

    def _ask_about(self, marked: list[backup.Record], ended: set[tuple[str, str]]) -> None:
        """Their sessions do not show whether J-Link has ended. Returns when none runs, as far as
        tan sees or the user says."""
        if not marked:
            return
        seen = self._look_for_jlink(marked)
        unknown = marked if seen is None else [
            r for r in marked if r.wrapper is not False or r.session]
        if unknown:
            self.first_said |= dict.fromkeys((r.path for r in unknown), self._ask(
                questions.about_jlink(
                    _saved(unknown), any(_has_data(r) for r in unknown), self.probe, seen is False,
                    any(record_key(r) not in ended for r in unknown), _script(unknown)),
                STILL_RUNNING))
            self.said = dict(self.first_said)
            self._look_for_jlink(marked)  # the answer can have taken two minutes

    def _look_for_jlink(self, marked: list[backup.Record]) -> bool | None:
        seen = jlink_running.running(self.jlink_exe)
        if seen:
            named = _oldest_with_data(marked) or marked[0]
            raise Refused(STILL_RUNNING, messages.jlink_still_running(str(named.path)))
        return seen

    def _ask(self, question: Question, code: str) -> str:
        given = self.ctx.old_data
        answer = given.get(question)
        self.block["oldData"] = {**question.block(), "answer": answer}
        if answer is None:
            raise Refused(code, question.refusal(given.unused(), given.left(self.entry_id)))
        self.block["oldData"]["source"] = given.source
        return answer

    # ── the data for the new write ──────────────────────────────────────────

    def _usable(self) -> list[backup.Record]:
        """Without the records of another chip. The ID is not the ID of a board: the same one
        proves nothing."""
        chip = known_chip(self.block) or self.block.get("dpidr")
        return [r for r in self.open if not (chip and r.chip_id and not same_id(r.chip_id, chip))]

    def fill(self, old: Mapping[int, bytes], regions: Sequence[Region]) -> dict[int, bytes]:
        """`old` is what the board has in the partly covered sectors. Returns what to write around
        the images: `old`, with the lost data in it when the user wants that."""
        self.read, self.put_back, self.said = old, {}, dict(self.first_said)
        for key in ("missing", "restored", "restoredFrom", "checked"):  # of a first try
            self.block.get("oldData", {}).pop(key, None)
        self.show()  # the ID of the chip is known now
        # A good write of this probe hides the older records, but it is never a question itself.
        records = [
            r for r in self._usable() if self.said.get(r.path) != OTHER_BOARD
            and (not r.write_good or record_key(r) == self.ours)]
        found = {
            base: [m for m in rerun.find_missing(base, data, regions, records)
                   if not m.record.write_good]
            for base, data in old.items()}
        lost = [m for base in sorted(found) for m in found[base]]
        if not lost:
            return dict(old)
        newer = any(
            rerun.has_newer(base, old[base], regions, records, some)
            for base, some in found.items() if some)
        answer = self._answer_for(lost, newer)
        self.said.update((m.record.path, answer) for m in lost)
        self.block["oldData"].update(restored=False, missing={
            "count": sum(len(m.data) for m in lost), "first": hex_addr(lost[0].address)})
        if answer != RESTORE:
            return dict(old)
        self.block["oldData"]["restoredFrom"] = [
            s.row() for s in _saved([m.record for m in lost])]
        self.put_back = {base: rerun.fill(base, data, found[base]) for base, data in old.items()}
        return dict(self.put_back)

    def _answer_for(self, lost: Sequence[rerun.Missing], newer: bool) -> str:
        """The answer about J-Link counts when its question named all the records of `lost`, but it
        never mixes old and newer data."""
        said = {self.said.get(m.record.path) for m in lost}
        if len(said) == 1 and (first := said.pop()) and not (newer and first == RESTORE):
            return first
        ranges: list[tuple[int, int]] = []
        for m in lost:
            if ranges and sum(ranges[-1]) == m.address:
                ranges[-1] = (ranges[-1][0], ranges[-1][1] + len(m.data))
            else:
                ranges.append((m.address, len(m.data)))
        try:
            return self._ask(questions.about_data(
                ranges, _saved([m.record for m in lost]), self.probe, newer), MISSING)
        except Refused:
            self.ctx.stopped_by.append((self.entry_id, messages.STOP_QUESTION))
            raise

    # ── after the write ─────────────────────────────────────────────────────

    def written(self, checked: bool) -> None:
        """The write was good, so the old data is on the board. `checked`: a new J-Link session
        read it there."""
        if "restoredFrom" in self.block.get("oldData", {}):
            self.block["oldData"].update(restored=True, checked=checked)

    def _superseded(self, record: backup.Record) -> bool:
        """Only the user can know whether a record of another probe is of this board. After a good
        write there is never a question, and `KEPT` loses nothing."""
        said = self.said.get(record.path)
        same = record_key(record)[0] == self.ours[0] if record.write_good else (
            record_key(record) == self.ours != _UNNAMED)
        return said in (RESTORE, KEEP) or said is None and same

    def close(self, regions: Sequence[Region], after: Mapping[int, bytes]) -> None:
        """After a good write of `regions`. `after`: the written sectors, as a new J-Link session
        read them, or nothing. A record is `KEPT`, and never deleted, when its data was not seen on
        the board before or after the write. It stays open while one of its programs may be incomplete
        (`rerun.not_written`): a restart is as dangerous as before, and `tan reset` must ask (tan-cli#1731)."""
        touched = rerun.sectors_of(regions)
        for record in filter(self._superseded, self._usable()):
            states, said = {}, self.said.get(record.path)
            why = questions.SUPERSEDED if said or record.write_good or not _has_data(record) else (
                questions.NOT_SEEN)
            left = [] if record.write_good else rerun.not_written(record, regions)
            for base in (s.address for s in record.sectors if s.address in touched):
                boards = [b[base] for b in (self.read, after) if base in b]
                seen = any(rerun.is_there(record, base, b) for b in boards)
                states[base] = backup.DONE if seen else backup.KEPT
                if record.write_good and boards and rerun.find_missing(
                        base, boards[0], regions, [record]):
                    why = questions.CHANGED_LATER
            if why == questions.NOT_SEEN and all(
                    state == backup.DONE or base in self.put_back and rerun.is_there(
                        record, base, self.put_back[base]) for base, state in states.items()) and not any(
                    s.state == backup.KEPT for s in record.sectors):
                why = questions.SUPERSEDED  # this run has just written the same data
            if not (left or record.write_good):  # behind a shorter new program there is nothing to save
                states.update((s.address, backup.DONE) for s in record.sectors if s.address not in touched
                              and s.state == backup.OPEN and rerun.nothing_beside(record, s.address))
            if said == KEEP:
                why = questions.ANSWERED
            if left:
                self.not_written[record.path] = [hex_addr(i.address) for i in left]
            # Without an open sector: only its programs may be incomplete.
            if states or not any(s.state == backup.OPEN for s in record.sectors):
                self._close(record, states, why, bool(left))
        self.show()

    def _close(
        self, record: backup.Record, states: Mapping[int, str], why: str, incomplete: bool,
    ) -> None:
        """Close these sectors. A record without an open sector is closed, and `jlink.closedBackups` says so.
        Not while one of its programs may be `incomplete`."""
        try:
            after = backup.settle_sectors(record, states, incomplete)
        except backup.StoreError as err:  # for example, the user moved the folder away
            self.block.setdefault("backup", {})["error"] = str(err)
            return
        self.open = [after if r.path == record.path else r for r in self.open]
        if after.state == backup.OPEN:
            return
        self.block.setdefault("closedBackups", []).append({
            **_saved([record])[0].row(), "state": after.state,
            "reason": questions.ON_BOARD if after.state == backup.DONE else why,
            "programNotWritten": []})  # always empty: such a record stays open (`show`)

    def show(self) -> None:
        """`jlink.openBackups`. A record of another chip is of another board."""
        left = [r for r in self._usable() if r.state == backup.OPEN]
        first = next((r for r in left if not r.write_good and _has_data(r, True)), None)
        self.block.pop("openBackups", None)
        if left:
            self.block["openBackups"] = {
                "count": len(left), "oldestWithData": str(first.path) if first else None,
                "records": [
                    {**_saved([r])[0].row(), "onlyErased": not _has_data(r, True),
                     "writeGood": r.write_good, "entry": r.entry,
                     "programNotWritten": self.not_written.get(r.path, [])}
                    for r in left]}


def note(jlink: Mapping[str, Any]) -> list[str]:
    """What tan did with the folders, as lines of text. In the JSON output: `jlink.oldData`,
    `jlink.closedBackups` and `jlink.backup.error`."""
    data, error = jlink.get("oldData") or {}, (jlink.get("backup") or {}).get("error")
    return [
        *([questions.put_back(
            data["missing"]["count"], [r["path"] for r in data["restoredFrom"]], data["checked"])]
          if data.get("restored") else []),
        *(questions.answered_keep(r["path"]) for r in jlink.get("closedBackups", ())
          if r["reason"] == questions.ANSWERED),
        *([questions.not_updated(error)] if error else [])]


def closed_warnings(jlink: Mapping[str, Any]) -> list[str]:
    """What the user must look at after tan has closed a folder."""
    return [text for r in jlink.get("closedBackups", ()) for text in (
        *([questions.changed_later(r["path"])] if r["reason"] == questions.CHANGED_LATER else []),
        *([questions.not_seen(r["path"])] if r["reason"] == questions.NOT_SEEN else []))]
