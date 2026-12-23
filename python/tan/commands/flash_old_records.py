# SPDX-License-Identifier: Apache-2.0
"""What earlier MRAM writes left in the backup store, seen from one new write (tan-cli#1712).

1. `check`, under the lock of the probe and before any J-Link starts: a J-Link of an earlier flash
   may still write. One that runs on this PC always stops the new flash. When tan cannot see it,
   because it ran behind a wrapper or the programs cannot be listed, only the user can know.
2. `fill`, after the board was read: put back data that the board has lost, if the user says so.
   Before that, that read is the compare that an earlier good write still waits for, because its
   program slept (`write_good`). tan never asks about such a write.
3. After a good write: `settle` closes the sectors whose saved data a new J-Link session read on the
   board, and `close_judged` those that 2 has decided.

An answer counts only for the records that its question names (`old_data_question.Question`). The
answer to 1 also counts for 2 when the lost data is only in those records. A record of another
serial number or another chip ID is never used."""
from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tan.commands import jlink_running
from tan.commands.flash_placement import mram_window
from tan.core import flash_backup as backup
from tan.core import flash_rerun as rerun
from tan.core import flow_d_messages as messages
from tan.core import old_data_question as questions
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.jlink_probe import canon_serial
from tan.core.old_data_question import KEEP, OTHER_BOARD, RESTORE, Question, Saved
from tan.core.sector_pad import LOOKS_ERASED, Region, judge_saved_sector, whole_sectors

PROBE_BUSY = "flash.probe-busy"
DAMAGED = "flash.backup-damaged"
STILL_RUNNING = "flash.jlink-still-running"
MISSING = "flash.old-data-missing"

_UNNAMED = ("", "")
#: The first bytes of a program for Linux, Windows and macOS (one CPU, or several).
_PROGRAM_STARTS = (
    b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe")


class Refused(FlashPlanError):
    """Nothing was written. `code` is the issue code."""

    def __init__(self, code: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code


def probe_key(serial: str | None, usb_path: str | None) -> tuple[str, str]:
    return canon_serial(serial or ""), usb_path or ""


def _key(record: backup.Record) -> tuple[str, str]:
    return probe_key(record.probe_serial, record.usb_path)


def _can_be(record: backup.Record, ours: tuple[str, str]) -> bool:
    """Only another serial number shows another probe: the same probe can be on another USB port
    now, and a record without a probe can be of any."""
    return not _key(record)[0] or not ours[0] or _key(record)[0] == ours[0]


def _has_data(record: backup.Record) -> bool:
    return any(s.old.count(0xFF) != len(s.old) for s in record.sectors)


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


def preview(
    store: Path, regions: Sequence[Region], ours: tuple[str, str],
) -> tuple[dict[str, Any] | None, str]:
    """For `--dry-run`: the saved data that could be put back, for the plan and for the text. It
    only reads the store."""
    records, damaged = backup.read_store(store)
    found = [
        (places, r) for r in [*records, *backup.unfinished(store)]
        if r.state == backup.OPEN and _can_be(r, ours) and (places := rerun.data_beside(r, regions))]
    if not found and not damaged:
        return None, ""
    count, names = len(set().union(*(p for p, _r in found))), _saved([r for _p, r in found])
    block = {
        "bytes": count, "records": [s.row() for s in names],
        "damaged": [str(d.path) for d in damaged]}
    return block, questions.preview(count, names) if found else ""


class OldRecords:
    """`block`: `report["jlink"]` of the entry. `serial`, `usb_path`: the probe of this run."""

    def __init__(
        self, ctx: Any, entry_id: str, store: Path, serial: str | None, usb_path: str | None,
        jlink_exe: str | None, block: dict[str, Any],
    ) -> None:
        self.ctx, self.entry_id, self.store = ctx, entry_id, store
        self.probe, self.ours = (serial or "", usb_path or ""), probe_key(serial, usb_path)
        self.jlink_exe, self.block = jlink_exe, block
        self.open: list[backup.Record] = []
        #: What the user said about each record: to the question about J-Link, and in total.
        self.first_said: dict[Path, str] = {}
        self.said: dict[Path, str] = {}
        self.read: dict[int, bytes] = {}
        #: `(record, its new sector states, why)`, for after the write.
        self.judged: list[tuple[backup.Record, dict[int, str], str]] = []

    # ── before J-Link starts ────────────────────────────────────────────────

    def check(self) -> None:
        self._adopt()
        records, damaged = backup.read_store(self.store)
        if damaged:
            raise Refused(DAMAGED, messages.backup_damaged(str(damaged[0].path), damaged[0].reason))
        mine = [r for r in records if _can_be(r, self.ours)]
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
            probe = _key(record)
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
        for probe in sorted({_key(r) for r in marked} - held):
            if not self._may_lock(probe):
                continue
            if not locks.enter_context(
                    backup.probe_lock(self.store, probe[0] or None, probe[1] or None)):
                raise Refused(PROBE_BUSY, messages.probe_busy(
                    messages.UNNAMED_PROBE if probe == _UNNAMED else messages.SAME_SERIAL))
            held.add(probe)
        return held

    def _check_marked(
        self, marked: list[backup.Record], ended: set[tuple[str, str]],
    ) -> dict[Path, backup.Record]:
        """Clear the marks of `ended` when no J-Link runs: the changed records by their path."""
        seen = self._look_for_jlink(marked)
        unknown = marked if seen is None else [r for r in marked if r.wrapper is not False]
        if unknown:
            self.first_said = dict.fromkeys((r.path for r in unknown), self._ask(
                questions.about_jlink(
                    _saved(unknown), any(_has_data(r) for r in unknown), self.probe, seen is False,
                    any(_key(r) not in ended for r in unknown)), STILL_RUNNING))
            self._look_for_jlink(marked)  # the answer can have taken two minutes
        return {
            r.path: backup.set_jlink_may_run(r, False) for r in marked if _key(r) in ended}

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
            raise Refused(code, question.refusal(given.option))
        self.block["oldData"]["source"] = given.source
        return answer

    # ── the data for the new write ──────────────────────────────────────────

    def _usable(self) -> list[backup.Record]:
        """Without the records of another chip. The ID is not the ID of a board: the same one
        proves nothing."""
        chip = (self.block.get("dpidr") or "").lower()
        return [r for r in self.open if not (chip and r.chip_id and r.chip_id.lower() != chip)]

    def _waiting(self) -> list[backup.Record]:
        """Earlier good writes that were never compared, because their program slept."""
        return [r for r in self._usable() if r.write_good and not r.jlink_may_run]

    def also_read(self, edges: Sequence[int]) -> list[int]:
        """The sectors that such a write still waits for and this one does not touch. Only inside
        the known MRAM: the record can be of another board."""
        window = mram_window(self.ctx)
        if window is None:
            return []
        return sorted({
            s.address for r in self._waiting() for s in r.sectors
            if window[0] <= s.address and s.address + SECTOR_BYTES <= window[1]} - set(edges))

    def _judge_waiting(self) -> None:
        """Such a record is `DONE` when every sector holds exactly the planned data. When data beside
        its image is 0xFF on the same probe, the board keeps that: J-Link reported a good write, so
        probably its program did it. Else the record stays: it can be of another board."""
        for record in self._waiting():
            if self.said.get(record.path) == OTHER_BOARD:
                continue
            if all(hashlib.sha256(self.read.get(s.address, b"")).hexdigest() == s.planned_sha256
                   for s in record.sectors):
                self._judge(record, backup.DONE, questions.ON_BOARD)
            elif self._erased(record):
                self._judge(record, backup.KEPT, questions.CHANGED_LATER)

    def _judge(
        self, record: backup.Record, state: str, why: str, touched: set[int] | None = None,
    ) -> None:
        self.judged.append((record, {
            s.address: state for s in record.sectors if touched is None or s.address in touched},
            why))

    def _erased(self, record: backup.Record) -> bool:
        """The USB port does not count: the same probe can be on another one now."""
        serial = self.ours[0]
        return bool(serial) and _key(record)[0] == serial and any(
            judge_saved_sector(s.address, s.old, self.read[s.address], image) == LOOKS_ERASED
            for s in record.sectors if s.address in self.read for image in record.images
            if s.address in range(*whole_sectors(image)))

    def fill(
        self, old: Mapping[int, bytes], more: Mapping[int, bytes], regions: Sequence[Region],
    ) -> dict[int, bytes]:
        """`old` is what the board has in the partly covered sectors, `more` in those of
        `also_read`. Returns what to write around the images: `old`, with the lost data in it when
        the user wants that."""
        self.read, self.judged, self.said = {**old, **more}, [], dict(self.first_said)
        for key in ("missing", "restored", "restoredFrom", "checked"):  # of a first try
            self.block.get("oldData", {}).pop(key, None)
        self._judge_waiting()
        self.show()  # the ID of the chip is known now
        records = [
            r for r in self._usable()
            if not r.write_good and self.said.get(r.path) != OTHER_BOARD]
        found = {base: rerun.find_missing(base, data, regions, records) for base, data in old.items()}
        lost = [m for base in sorted(found) for m in found[base]]
        if not lost:
            return dict(old)
        newer = any(
            rerun.has_newer(base, old[base], regions, records, some)
            for base, some in found.items() if some)
        named = [*(m.record for m in lost), *(r for m in lost for r in m.others)]
        answer = self._answer_for(lost, named, newer)
        self.said.update(dict.fromkeys((r.path for r in named), answer))
        self.block["oldData"].update(restored=False, missing={
            "count": sum(len(m.data) for m in lost), "first": hex_addr(lost[0].address)})
        if answer == KEEP:
            for record in {r.path: r for r in named}.values():
                self._judge(record, backup.KEPT, questions.ANSWERED, rerun.sectors_of(regions))
        if answer != RESTORE:
            return dict(old)
        self.block["oldData"]["restoredFrom"] = [
            s.row() for s in _saved([m.record for m in lost])]
        return {base: rerun.fill(base, data, found[base]) for base, data in old.items()}

    def _answer_for(
        self, lost: Sequence[rerun.Missing], named: Sequence[backup.Record], newer: bool,
    ) -> str:
        """`named`: the records with data for `lost`. The answer about J-Link counts when its
        question named all of them, but it never mixes old and newer data."""
        said = {self.said.get(r.path) for r in named}
        if len(said) == 1 and (first := said.pop()) and not (newer and first == RESTORE):
            return first
        sources = _saved([m.record for m in lost])
        ranges: list[tuple[int, int]] = []
        for m in lost:
            if ranges and sum(ranges[-1]) == m.address:
                ranges[-1] = (ranges[-1][0], ranges[-1][1] + len(m.data))
            else:
                ranges.append((m.address, len(m.data)))
        try:
            return self._ask(questions.about_data(
                ranges, sources, [s for s in _saved(named) if s not in sources], self.probe, newer,
            ), MISSING)
        except Refused:
            self.ctx.stopped_by.append((self.entry_id, messages.STOP_QUESTION))
            raise

    # ── after the write ─────────────────────────────────────────────────────

    def written(self, checked: bool) -> None:
        """The write was good, so the old data is on the board. `checked`: a new J-Link session
        read it there."""
        if "restoredFrom" in self.block.get("oldData", {}):
            self.block["oldData"].update(restored=True, checked=checked)

    def settle(self, board: Mapping[int, bytes], regions: Sequence[Region]) -> None:
        """After a good write. `board`: every written sector, as a new J-Link session read it."""
        for record in self._usable():
            said = self.said.get(record.path, self.first_said.get(record.path))
            if said == OTHER_BOARD or not said and (
                    _key(record) != self.ours or self.ours == _UNNAMED):
                continue  # perhaps another probe, so only the user can know
            states = {}
            for sector in record.sectors:
                if sector.state != backup.OPEN or sector.address not in board:
                    continue
                state = rerun.judge_sector(record, sector.address, board[sector.address], regions)
                before = self.read.get(sector.address)
                if before and hashlib.sha256(before).hexdigest() == sector.planned_sha256:
                    state = backup.DONE  # that write was complete, and this one kept its data
                if state != backup.OPEN:
                    states[sector.address] = state
            if states or not record.sectors:  # without sectors: J-Link was only killed there
                self._close(record, states, questions.COVERED, regions)
        self.show()

    def close_judged(self, regions: Sequence[Region]) -> None:
        """After a good write, also when tan could not compare the board: what `fill` decided."""
        for record, states, why in self.judged:
            self._close(record, states, why, regions)
        self.show()

    def _close(
        self, record: backup.Record, states: Mapping[int, str], why: str,
        regions: Sequence[Region],
    ) -> None:
        """Close these sectors. A record without an open sector is closed, and `jlink.closedBackups`
        says so. `why`: the reason when tan did not find all its data on the board."""
        after = backup.settle_sectors(record, states)
        self.open = [after if r.path == record.path else r for r in self.open]
        if after.state == backup.OPEN or any(
                r["path"] == str(record.path) for r in self.block.get("closedBackups", ())):
            return
        if after.state == backup.DONE:
            why = questions.ON_BOARD if record.sectors else questions.NO_DATA
        left = rerun.sectors_of(record.images) - rerun.sectors_of(regions)
        self.block.setdefault("closedBackups", []).append({
            **_saved([record])[0].row(), "state": after.state, "reason": why,
            # A failed write can have left these incomplete, and this one did not write them.
            "programNotWritten": [] if record.write_good else [hex_addr(a) for a in sorted(left)]})

    def show(self) -> None:
        """`jlink.openBackups`. A record of another chip is of another board."""
        left = [r for r in self._usable() if r.state == backup.OPEN]
        first = _oldest_with_data([r for r in left if not r.write_good])
        self.block.pop("openBackups", None)
        if left:
            self.block["openBackups"] = {
                "count": len(left), "oldestWithData": str(first.path) if first else None,
                "records": [
                    {**_saved([r])[0].row(), "onlyErased": not _has_data(r),
                     "writeGood": r.write_good}
                    for r in left]}


def _of(row: Mapping[str, Any]) -> Saved:
    return Saved(row["path"], row["created"], row["probeSerial"] or "", row["usbPath"] or "")


def note(jlink: Mapping[str, Any]) -> list[str]:
    """What tan did with the folders, as lines of text. In the JSON output: `jlink.oldData`,
    `jlink.closedBackups` and `jlink.backup.error`."""
    data, error = jlink.get("oldData") or {}, (jlink.get("backup") or {}).get("error")
    return [
        *([questions.put_back(
            data["missing"]["count"], [_of(r) for r in data["restoredFrom"]], data["checked"])]
          if data.get("restored") else []),
        *(questions.closed(_of(r), r["state"], r["reason"]) for r in jlink.get("closedBackups", ())
          if r["reason"] != questions.CHANGED_LATER),  # that is a warning
        *([questions.not_updated(error)] if error else [])]


def closed_warnings(jlink: Mapping[str, Any]) -> list[str]:
    """What the user must look at after tan has closed a folder."""
    return [text for r in jlink.get("closedBackups", ()) for text in (
        *([questions.changed_later(_of(r))] if r["reason"] == questions.CHANGED_LATER else []),
        *([questions.program_not_written(_of(r), r["programNotWritten"])]
          if r["programNotWritten"] else []))]
