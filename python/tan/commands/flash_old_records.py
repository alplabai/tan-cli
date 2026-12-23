# SPDX-License-Identifier: Apache-2.0
"""What earlier MRAM writes left in the backup store, seen from one new write (tan-cli#1712).

1. `check`, under the lock of the probe and before any J-Link starts: a J-Link of an earlier flash
   may still write. One that runs on this PC always stops the new flash. When tan cannot see it,
   because it ran behind a wrapper or the programs cannot be listed, only the user can know.
2. `fill`, after the board was read: put back data that the board has lost, if the user says so.
   Before that, that read is the compare that an earlier good write still waits for, because its
   program slept (`write_good`).
3. `settle`, only with bytes that a new J-Link session read after the write: close the sectors
   whose saved data is on the board.

A run asks at most one time (`flash_options.OldDataAnswer`). The answer to 1 also counts for 2. A
record of another serial number or another chip ID is never used."""
from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tan.commands import jlink_running
from tan.commands.flash_options import OldData
from tan.commands.flash_placement import mram_window
from tan.core import flash_backup as backup
from tan.core import flash_rerun as rerun
from tan.core import flow_d_messages as messages
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.jlink_probe import canon_serial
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


def _names(records: Sequence[backup.Record]) -> list[tuple[str, str]]:
    """`(folder, time)` of each record, one time."""
    return list(dict.fromkeys((str(r.path), r.created) for r in records))


def _rows(names: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"path": path, "created": created} for path, created in names]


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
    store: Path, regions: Sequence[Region], ours: tuple[str, str], answer: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """For `--dry-run`: the saved data that could be put back, for the plan and for the text. It
    only reads the store."""
    records, damaged = backup.read_store(store)
    found = [
        (places, r) for r in [*records, *backup.unfinished(store)]
        if r.state == backup.OPEN and _can_be(r, ours) and (places := rerun.data_beside(r, regions))]
    if not found and not damaged:
        return None, ""
    count, names = len(set().union(*(p for p, _r in found))), _names([r for _p, r in found])
    block = {
        "bytes": count, "records": _rows(names), "damaged": [str(d.path) for d in damaged]}
    return block, messages.preview_old_data(count, names, answer) if found else ""


class OldRecords:
    """`block`: `report["jlink"]` of the entry."""

    def __init__(
        self, ctx: Any, entry_id: str, store: Path, probe: tuple[str, str],
        jlink_exe: str | None, block: dict[str, Any],
    ) -> None:
        self.ctx, self.entry_id, self.store = ctx, entry_id, store
        self.ours, self.jlink_exe, self.block = probe, jlink_exe, block
        self.open: list[backup.Record] = []
        #: The user has said something about these records, so they can be closed.
        self.answered: str | None = None
        self.read: dict[int, bytes] = {}
        self.from_records: list[tuple[str, str]] = []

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
        seen = jlink_running.running(self.jlink_exe)
        named = _oldest_with_data(marked) or marked[0]
        if seen:
            raise Refused(STILL_RUNNING, messages.jlink_still_running(str(named.path)))
        unknown = marked if seen is None else [r for r in marked if r.wrapper is not False]
        if unknown:
            named = _oldest_with_data(unknown) or unknown[0]
            what = messages.jlink_unknown(str(named.path), named.created, seen is False)
            if self._answer(what, True) is None:
                raise Refused(STILL_RUNNING, messages.no_answer(what, True))
        return {
            r.path: backup.set_jlink_may_run(r, False) for r in marked if _key(r) in ended}

    def _answer(self, what: str, jlink: bool) -> str | None:
        given = self.ctx.old_data
        answer = given.get(self.ours, messages.question(what, jlink))
        if answer is not None:
            self.block["oldData"] = {"answer": answer, "source": given.source}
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
        """Such a record is closed only when every sector holds exactly the planned data. When data
        beside its image is 0xFF on the same probe, treat it like one of an interrupted write.
        Else it stays: it can be of another board."""
        for record in self._waiting():
            if all(hashlib.sha256(self.read.get(s.address, b"")).hexdigest() == s.planned_sha256
                   for s in record.sectors):
                self._replace(backup.mark_done(record))
            elif self._erased(record):
                self._replace(backup.set_write_good(record, False))

    def _erased(self, record: backup.Record) -> bool:
        """The USB port does not count: the same probe can be on another one now."""
        serial = self.ours[0]
        return bool(serial) and _key(record)[0] == serial and any(
            judge_saved_sector(s.address, s.old, self.read[s.address], image) == LOOKS_ERASED
            for s in record.sectors if s.address in self.read for image in record.images
            if s.address in range(*whole_sectors(image)))

    def _replace(self, record: backup.Record) -> None:
        self.open = [record if r.path == record.path else r for r in self.open]

    def fill(
        self, old: Mapping[int, bytes], more: Mapping[int, bytes], regions: Sequence[Region],
    ) -> dict[int, bytes]:
        """`old` is what the board has in the partly covered sectors, `more` in those of
        `also_read`. Returns what to write around the images: `old`, with the lost data in it when
        the user wants that."""
        self.read, self.from_records = {**old, **more}, []
        for key in ("missing", "from", "restored", "checked"):  # of a first try
            self.block.get("oldData", {}).pop(key, None)
        answer = self.ctx.old_data.value if self.ctx.old_data.probe in (None, self.ours) else None
        if answer != OldData.OTHER_BOARD.value:
            self._judge_waiting()
        self.show()  # the ID of the chip is known now
        records = [r for r in self._usable() if not r.write_good]
        found = {base: rerun.find_missing(base, data, regions, records) for base, data in old.items()}
        lost = [m for base in sorted(found) for m in found[base]]
        if lost:
            count, first = sum(len(m.data) for m in lost), hex_addr(lost[0].address)
            names = _names([m.record for m in lost])
            what = messages.data_missing(count, first, names, [
                n for n in _names([r for m in lost for r in m.others]) if n not in names])
            answer = self._answer(what, False)
            if answer is None:
                self.ctx.stopped_by.append((self.entry_id, messages.STOP_QUESTION))
                raise Refused(MISSING, messages.no_answer(what, False))
            self.block["oldData"].update(
                missing={"count": count, "first": first}, **{"from": _rows(names)}, restored=False)
            self.from_records = names if answer == OldData.RESTORE.value else []
        self.answered = answer
        if answer == OldData.KEEP.value:
            touched = rerun.sectors_of(regions)
            self._change({
                r.path: {s.address: backup.KEPT for s in r.sectors if s.address in touched}
                for r in records})
        if answer != OldData.RESTORE.value:
            return dict(old)
        return {base: rerun.fill(base, data, found[base]) for base, data in old.items()}

    # ── after the write ─────────────────────────────────────────────────────

    def written(self, checked: bool) -> None:
        """The write was good, so the old data is on the board. `checked`: a new J-Link session
        read it there."""
        if self.from_records:
            self.block["oldData"].update(restored=True, checked=checked)

    def settle(self, board: Mapping[int, bytes], regions: Sequence[Region]) -> None:
        """After a good write. `board`: every written sector, as a new J-Link session read it."""
        if self.answered == OldData.OTHER_BOARD.value:
            return
        states: dict[Path, dict[int, str]] = {}
        for record in self._usable():
            if not record.sectors and not record.jlink_may_run and _key(record) == self.ours:
                states[record.path] = {}  # it only said that the board may be incomplete
            if not self.answered and (_key(record) != self.ours or self.ours == _UNNAMED):
                continue  # perhaps another probe, so only the user can know
            for sector in record.sectors:
                if sector.state != backup.OPEN or sector.address not in board:
                    continue
                state = rerun.judge_sector(record, sector.address, board[sector.address], regions)
                before = self.read.get(sector.address)
                if before and hashlib.sha256(before).hexdigest() == sector.planned_sha256:
                    state = backup.DONE  # that write was complete, and this one kept its data
                if state != backup.OPEN:
                    states.setdefault(record.path, {})[sector.address] = state
        self._change(states)

    def _change(self, states: Mapping[Path, Mapping[int, str]]) -> None:
        self.open = [
            backup.settle_sectors(r, states[r.path]) if r.path in states else r
            for r in self.open]
        self.show()

    def show(self) -> None:
        """`jlink.openBackups`. A record of another chip is of another board."""
        left = [r for r in self._usable() if r.state == backup.OPEN]
        first = _oldest_with_data([r for r in left if not r.write_good])
        self.block.pop("openBackups", None)
        if left:
            self.block["openBackups"] = {
                "count": len(left), "oldestWithData": str(first.path) if first else None,
                "records": [
                    {"path": str(r.path), "created": r.created, "onlyErased": not _has_data(r),
                     "writeGood": r.write_good}
                    for r in left]}


def note(jlink: Any) -> list[str]:
    """What was put back, as a line of text: `jlink.oldData` says it in the JSON output."""
    data = jlink.get("oldData") or {}
    if not data.get("restored"):
        return []
    names = [(r["path"], r["created"]) for r in data["from"]]
    return [messages.put_back(data["missing"]["count"], names, data["checked"])]
