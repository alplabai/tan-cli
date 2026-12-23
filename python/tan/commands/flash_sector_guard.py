# SPDX-License-Identifier: Apache-2.0
"""One Flow D write that keeps the data beside its images (tan-cli#1712).

The order of one write, each step in its own J-Link process:

1. The probe lock, the backup store, and the older records of this probe (`open_guard`).
2. Halt the core and read the partly covered sectors. Save them as an `open` record.
3. Check that they are still the same, then write whole sectors. If they are not the same,
   nothing was written: steps 2 and 3 run once more, unless data became 0xFF in between.
4. Compare all written sectors in a new session. Only a good compare closes the record.

The mark "J-Link may still run" of the record goes only when no session of this entry is left
without a proven end (`ctx.stopped_by`). If tan is killed, the mark stays. While it stays, the
files of the sessions stay too, because that J-Link may still read them."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_interrupt
from tan.commands import flash_read_session as read_session
from tan.commands import flash_write_guard as write_guard
from tan.commands import jlink_running
from tan.commands.flash_halted_read import read_board, session_facts
from tan.commands.flash_placement import OUTSIDE_MRAM, mram_window
from tan.commands.flash_ram import silicon_for
from tan.core import flash_backup as backup
from tan.core import flow_d_messages as messages
from tan.core import flow_d_running as running
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flow_d_halt import Verdict
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.flow_d_sectors import (
    Swap, compare_script, debug_access_answered, whole_sector_script,
)
from tan.core.jlink_crash import status_text
from tan.core.jlink_probe import canon_serial
from tan.core.ram_run import E8_SILICON
from tan.core.sector_pad import (
    LOOKS_ERASED, Difference, Region, SectorImage, build_sector_image, compare_sectors,
    edge_sectors, judge_saved_sector, whole_sectors,
)
from tan.envelope import Issue

STORE_UNUSABLE = "flash.backup-store-unusable"
PROBE_BUSY = "flash.probe-busy"
DAMAGED = "flash.backup-damaged"
STILL_RUNNING = "flash.jlink-still-running"
UNREAD = "flash.sector-read-failed"
CHANGED = "flash.old-data-changed"
UNMEASURED = "flash.sector-size-unmeasured"
NO_WINDOW = "flash.mram-window-unknown"
IGNORES_HALT = "flash.jlink-ignores-failed-halt"


class Refused(FlashPlanError):
    """Nothing was written. `code` is the issue code."""

    def __init__(self, code: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Attempt:
    """What the write session was and what it said. `inline` belongs to `--readback`."""

    plan: FlashPlan
    outcome: Any
    verdict: Verdict
    inline: Any


def _regions(writes: list[dict[str, Any]]) -> list[Region]:
    return [Region(w["name"], int(w["address"], 16), w["size"]) for w in writes]


def _swaps(writes: list[dict[str, Any]], folder: str) -> list[Swap]:
    return [
        Swap(w["path"], w["address"], r, _file(folder, "new", whole_sectors(r)[0]))
        for w, r in zip(writes, _regions(writes))
    ]


def _file(folder: str, kind: str, address: int) -> str:
    return os.path.join(folder, f"{kind}-{address:08X}.bin")


def preview(script: str, writes: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """The write script and the whole sectors for `plan`, without any file or J-Link. The file
    names are placeholders. Unchanged when an image cannot be read yet."""
    if not writes or not all(w.get("size") for w in writes):
        return script, []
    regions, sectors = _regions(writes), []
    try:
        old = [(base, _file("tan-sectors", "old", base)) for base in edge_sectors(regions)]
        padded = whole_sector_script(script, _swaps(writes, "tan-sectors"), old)
    except FlashPlanError:  # the real run refuses it
        return script, []
    for region in regions:
        low, high = whole_sectors(region)
        sectors.append({
            "name": region.name, "first": hex_addr(low), "end": hex_addr(high),
            "keptBytes": high - low - region.size})
    return padded, sectors


def preview_note(plan_block: dict[str, Any]) -> str:
    rows = plan_block.get("wholeSectors") or ()
    ranges = [f"{r['first']}-{r['end']}" for r in rows]
    return messages.keeps_old_data(ranges) if ranges else ""


def size_measured(ctx: Any) -> bool:
    """Is 16 KiB known to be what J-Link rewrites on this chip? It was measured only on the E8. The
    chip comes from the manifest or the metadata of the SDK; one that is not known was not
    measured."""
    silicon = ctx.silicon or silicon_for(ctx.sdk_root, ctx.sku)
    return (silicon or "").lower() == E8_SILICON


def jlink_may_run(ctx: Any) -> bool:
    """A J-Link session of this run has no proven end."""
    return any(why in (messages.STOP_JLINK, messages.STOP_CHECK) for _e, why in ctx.stopped_by)


def open_guard(
    ctx: Any, entry_id: str, probe: Any, jlink_exe: str | None, report: dict[str, Any],
    stack: contextlib.ExitStack, images: int,
) -> SectorGuard:
    """Take the lock until `stack` closes, and look at what older runs left. Raises `Refused`."""
    if not size_measured(ctx):
        report.setdefault("jlink", {})["sectorSizeMeasured"] = False
    if mram_window(ctx) is None:
        report.setdefault("jlink", {})["mramWindowKnown"] = False
    serial = usb_path = None
    if probe is not None:
        serial = probe.serial_seen or probe.selection.serial
        usb_path = probe.selection.usb_path
    guard = SectorGuard(ctx, entry_id, probe, jlink_exe, report, stack, serial, usb_path)
    try:
        backup.prepare_store(guard.store, 2 * images * SECTOR_BYTES)
        if not stack.enter_context(backup.probe_lock(guard.store, serial, usb_path)):
            raise Refused(PROBE_BUSY, messages.probe_busy())
        guard.check_old_records()
    except backup.StoreError as err:
        raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
    return guard


def _has_data(record: backup.Record) -> bool:
    return any(s.old.count(0xFF) != len(s.old) for s in record.sectors)


def _oldest_with_data(records: list[backup.Record]) -> backup.Record | None:
    """The records are sorted by time. After an interrupted flash, a later record can hold only
    the 0xFF that the interrupted one left."""
    return next((r for r in records if _has_data(r)), None)


class SectorGuard:
    def __init__(
        self, ctx: Any, entry_id: str, probe: Any, jlink_exe: str | None, report: dict[str, Any],
        stack: contextlib.ExitStack, serial: str | None, usb_path: str | None,
    ) -> None:
        self.ctx, self.entry_id, self.probe, self.jlink_exe = ctx, entry_id, probe, jlink_exe
        self.report, self.stack, self.serial, self.usb_path = report, stack, serial, usb_path
        try:
            self.store = backup.default_store(os.environ)
        except backup.StoreError as err:
            raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
        self.record: backup.Record | None = None
        #: `open` records of earlier runs that can be of this board.
        self.left_open: list[backup.Record] = []
        self.planned: list[tuple[SectorImage, dict[str, Any]]] = []
        self.good = False

    # ── older records ───────────────────────────────────────────────────────

    def _can_be_mine(self, record: backup.Record) -> bool:
        """Only another serial number shows another probe: the same probe can be on another USB
        port now, and a record without a probe can be of any."""
        theirs, ours = self._probe_of(record)[0], self._our_probe()[0]
        return not theirs or not ours or theirs == ours

    def _our_probe(self) -> tuple[str, str]:
        return canon_serial(self.serial or ""), self.usb_path or ""

    @staticmethod
    def _probe_of(record: backup.Record) -> tuple[str, str]:
        return canon_serial(record.probe_serial or ""), record.usb_path or ""

    def _adopt(self) -> None:
        """Give interrupted records their real name. The lock of their probe shows that no other
        tan is just saving them; without it they stay as they are."""
        ours = self._our_probe()
        for record in backup.unfinished(self.store):
            probe = self._probe_of(record)
            if probe == ours:
                backup.adopt(record)
            elif probe == ("", "") or (ours[0] and probe[0] == ours[0]):
                with backup.probe_lock(self.store, probe[0] or None, probe[1] or None) as held:
                    if held and record.path.is_dir():
                        backup.adopt(record)

    def check_old_records(self) -> None:
        self._adopt()
        records, damaged = backup.read_store(self.store)
        if damaged:
            raise Refused(DAMAGED, messages.backup_damaged(str(damaged[0].path), damaged[0].reason))
        ours = [r for r in records if self._can_be_mine(r)]
        marked = [r for r in ours if r.jlink_may_run]
        if marked:
            with contextlib.ExitStack() as locks:
                cleared = self._check_marked(marked, self._lock_others(marked, locks))
            ours = [cleared.get(r.path, r) for r in ours]
        self.left_open = [r for r in ours if r.state == backup.OPEN]
        self._show_open()

    def _show_open(self) -> None:
        """`jlink.openBackups`. A record of another chip is of another board."""
        left = [r for r in self.left_open if not self._other_chip(r)]
        first = _oldest_with_data([r for r in left if not r.write_good])
        self._block().pop("openBackups", None)
        if left:
            self._block()["openBackups"] = {
                "count": len(left), "oldestWithData": str(first.path) if first else None,
                "records": [
                    {"path": str(r.path), "created": r.created, "onlyErased": not _has_data(r),
                     "writeGood": r.write_good}
                    for r in left]}

    def _other_chip(self, record: backup.Record) -> bool:
        chip = (self._block().get("dpidr") or "").lower()
        return bool(chip and record.chip_id and record.chip_id.lower() != chip)

    def _waiting(self, record: backup.Record) -> bool:
        """An earlier good write that was never compared, because its program slept."""
        return record.write_good and not record.jlink_may_run and not self._other_chip(record)

    def _also_read(self, edges: list[int]) -> list[int]:
        """The sectors that such a write still waits for and this one does not touch. Only inside
        the known MRAM: the record can be of another board."""
        window = mram_window(self.ctx)
        if window is None:
            return []
        return sorted({
            s.address for r in self.left_open if self._waiting(r) for s in r.sectors
            if window[0] <= s.address and s.address + SECTOR_BYTES <= window[1]} - set(edges))

    def _judge_unread(self, old: dict[int, bytes]) -> None:
        """`old`: what a new J-Link session has just read, before the write. It is the compare that
        an earlier good write is still waiting for. Its record is closed only when every sector
        holds exactly the planned data. When data beside its image is 0xFF on the same probe, treat
        it like one of an interrupted write. Else it stays: it can be of another board."""
        left = []
        for record in self.left_open:
            if self._waiting(record):
                if all(s.address in old and hashlib.sha256(old[s.address]).hexdigest()
                       == s.planned_sha256 for s in record.sectors):
                    backup.mark_done(record)
                    continue
                if self._erased(record, old):
                    record = backup.set_write_good(record, False)
            left.append(record)
        self.left_open = left
        self._show_open()

    def _erased(self, record: backup.Record, old: dict[int, bytes]) -> bool:
        """The USB port does not count: the same probe can be on another one now."""
        serial = self._our_probe()[0]
        return bool(serial) and self._probe_of(record)[0] == serial and any(
            judge_saved_sector(s.address, s.old, old[s.address], image) == LOOKS_ERASED
            for s in record.sectors if s.address in old for image in record.images
            if s.address in range(*whole_sectors(image)))

    def _lock_others(
        self, marked: list[backup.Record], locks: contextlib.ExitStack,
    ) -> set[tuple[str, str]]:
        """The probes whose marks this run may clear: it holds their locks, so no other tan uses
        them. Beside the own probe these are runs without a probe, and the same serial number with
        another or no USB path. A run saves its record before its J-Link starts, so without the
        lock this run could clear the mark of one that is alive."""
        ours = self._our_probe()
        held = {ours}
        for probe in sorted({self._probe_of(r) for r in marked} - held):
            named = probe != ("", "")
            if named and (not ours[0] or probe[0] != ours[0]):
                continue
            if not locks.enter_context(
                    backup.probe_lock(self.store, probe[0] or None, probe[1] or None)):
                raise Refused(PROBE_BUSY, messages.probe_busy(
                    messages.SAME_SERIAL if named else messages.UNNAMED_PROBE))
            held.add(probe)
        return held

    def _check_marked(
        self, marked: list[backup.Record], ended: set[tuple[str, str]],
    ) -> dict[Path, backup.Record]:
        """The records without the mark, by folder."""
        seen = jlink_running.running(self.jlink_exe)
        if seen is not False:
            named = _oldest_with_data(marked) or marked[0]
            raise Refused(
                STILL_RUNNING, messages.jlink_still_running(str(named.path), seen is True))
        return {
            r.path: backup.set_jlink_may_run(r, False)
            for r in marked if self._probe_of(r) in ended}

    # ── read, save, write ───────────────────────────────────────────────────

    def write(
        self, plan: FlashPlan, writes: list[dict[str, Any]],
        inline_for: Callable[[FlashPlan], Any],
    ) -> Attempt:
        """Raises `Refused` when no write session was started, with the text of the probe guard
        when that one refused. After a Ctrl-C there is no second write session."""
        attempt = self._attempt(plan, writes, inline_for)
        if attempt.verdict.old_data_changed and not self.ctx.ctrl_c_in:
            self._first_failed(attempt)
            attempt = self._attempt(plan, writes, inline_for, attempt)
        return attempt

    def _prepare(
        self, plan: FlashPlan, writes: list[dict[str, Any]], inline_for: Callable[[FlashPlan], Any],
        first: Attempt | None,
    ) -> tuple[FlashPlan, Any]:
        """Read the old sectors, build the files, and save the record: `(plan, inline)`."""
        images = [(r, Path(w["path"]).read_bytes()) for r, w in zip(_regions(writes), writes)]
        folder = self._folder()
        edges = edge_sectors([r for r, _ in images])
        old_files = [(base, _file(folder, "old", base)) for base in edges]
        more = [(base, _file(folder, "old", base)) for base in self._also_read(edges)]
        refusal = write_guard.check_halt(
            plan, self.ctx, self.probe, self.jlink_exe, self.entry_id, self.report,
            messages.FLOW_D, old_files, more)
        check = self._block().get("haltCheck", {})
        if refusal is not None:
            raise Refused(UNREAD if check.get("unreadSectors") else None, refusal)
        old = {base: Path(path).read_bytes() for base, path in old_files + (
            more if check.get("oldRecordsRead") else [])}
        self._judge_unread(old)
        before = self.planned
        self.planned = [
            (build_sector_image(region, data, old), w) for (region, data), w in zip(images, writes)]
        if first is not None:
            self._check_second_read(first, before)
        for image, _w in self.planned:
            Path(_file(folder, "new", image.address)).write_bytes(image.data)
        padded = replace(plan, jlink_script=whole_sector_script(
            plan.jlink_script or "", _swaps(writes, folder), old_files))
        inline = inline_for(padded)
        if inline is not None:
            self.stack.callback(self._remove, inline.tmp)
            padded = replace(padded, jlink_script=inline.script)
        self.record = backup.save_record(
            self.store, self.entry_id, images, old,
            chip_id=self._block().get("dpidr"), probe_serial=self.serial, usb_path=self.usb_path)
        self._show_record()
        return padded, inline

    def _attempt(
        self, plan: FlashPlan, writes: list[dict[str, Any]], inline_for: Callable[[FlashPlan], Any],
        first: Attempt | None = None,
    ) -> Attempt:
        try:
            padded, inline = self._prepare(plan, writes, inline_for, first)
        except Refused:
            raise
        except backup.StoreError as err:
            raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
        except (OSError, FlashPlanError) as err:
            raise Refused(None, messages.cannot_prepare(str(err))) from err
        with flash_interrupt.writing(
                str(self.record.path) if self.record else None, self.entry_id, self.ctx.ctrl_c_in):
            outcome = fc._execute(
                padded, self.ctx.capture, self.ctx.venv_bin, self.ctx.workspace, self.probe,
                jlink_exe=self.jlink_exe)
        if not outcome.success and self.probe is not None and self.probe.tripped:
            self.good = True  # the write session was never started
            self.settle()
            raise Refused(None, self.probe.tripped)
        verdict = write_guard.judge_write(padded, outcome)
        # Nothing was written, so there is nothing that the record must bring back. After the first
        # failed check of the old data, the second read decides.
        self.good = verdict.facts.get("written") == "nothing" and not (
            verdict.old_data_changed and first is None)
        return Attempt(padded, outcome, verdict, inline)

    def _check_second_read(
        self, first: Attempt, before: list[tuple[SectorImage, dict[str, Any]]],
    ) -> None:
        """The data was read again after the first check had failed. Data that became 0xFF is no
        change by a program: J-Link may have started a write that its output does not show."""
        erased = Difference()
        for (was, _w), (now, _v) in zip(before, self.planned):
            erased += compare_sectors(was, now.data).erased
        if erased.first is None or self.record is None:
            self.good = True
            self.settle()  # closes the first record
            return
        self.ctx.stopped_by.append((self.entry_id, messages.STOP_INCOMPLETE))
        self._block()["haltBeforeWrite"] = {**first.verdict.facts, "written": "unknown"}
        raise Refused(CHANGED, messages.old_data_erased(
            erased.count, hex_addr(erased.first), str(self.record.path)))

    def _first_failed(self, attempt: Attempt) -> None:
        """The old data changed after tan had read it. The record stays open until the second
        read."""
        self._block()["oldDataRetry"] = fc._save_session_log(
            self.ctx, self.entry_id, "old-data-changed", attempt.plan.jlink_script or "",
            attempt.outcome)
        self.settle()

    def _folder(self) -> str:
        folder = tempfile.mkdtemp(prefix="tan-sectors-")
        self.stack.callback(self._remove, folder)
        return folder

    def _remove(self, folder: str) -> None:
        """At the end of the entry. A J-Link that may still run needs its files."""
        if jlink_may_run(self.ctx) or (self.record is not None and self.record.jlink_may_run):
            self._block().setdefault("keptFolders", []).append(folder)
        else:
            shutil.rmtree(folder, ignore_errors=True)

    # ── compare ─────────────────────────────────────────────────────────────

    def read_back(
        self, plan: FlashPlan, scratch: dict[str, Any], after_good_write: bool,
    ) -> tuple[str, str] | None:
        """Read all written sectors in a new session, and again with the core halted when that
        matters (`flash_halted_read`). `None` when the images are there and
        nothing beside them was erased; else `(issue code, message)`. Fills `scratch` like
        `flash_cmd._flow_d_readback`."""
        failure = read_board(
            lambda halted, out: self._read_once(plan, out, after_good_write, halted),
            scratch, self.ctx, self._block().get("backup", {}).get("path"), self._block())
        # A second read without a proven halt decides nothing, also when it found no difference.
        self.good = self.good and failure is None
        return failure

    def _read_once(
        self, plan: FlashPlan, scratch: dict[str, Any], after_good_write: bool, halted: bool,
    ) -> tuple[str, str] | None:
        self.good = False  # only the read that counts decides
        folder = self._folder()
        reads = [
            (i.address, len(i.data), _file(folder, "now", i.address)) for i, _w in self.planned]
        script = compare_script(plan.jlink_script or "", reads, halted)
        outcome = read_session.execute(
            plan, script, read_session.READ_BACK, self.ctx, self.probe, self.jlink_exe,
            self.entry_id, self._block())

        def unread(why: str, message: str | None = None) -> tuple[str, str]:
            scratch["readback"] = {"performed": False, "reason": why}
            if message:
                scratch["readback"]["message"] = message
            return "flash.readback-failed", why

        if self.probe is not None and self.probe.tripped:
            return unread(self.probe.tripped)
        done = write_guard.ended(
            outcome, self.ctx, self.entry_id,
            messages.STOP_CHECK if after_good_write else messages.STOP_JLINK)
        scratch["readbackSession"] = fc._save_session_log(
            self.ctx, self.entry_id, "readback-halted" if halted else "readback", script, outcome)
        text = f"{outcome.stdout}\n{outcome.stderr}"
        scratch.update(session_facts(text, halted, done))
        if not done:
            return unread(write_guard.no_end(outcome, "read-back"))
        if not scratch["halted"]:
            if read_session.crashed(outcome):
                return unread(
                    f"J-Link crashed two times (exit status {status_text(outcome.returncode)})",
                    messages.new_session_unreadable(self.ctx.readback, True))
            if not outcome.success:
                return unread(fc._capture_tail(outcome) or "session failed")
            if not debug_access_answered(text):
                return unread("debug access did not answer")
        return self._judge_reads(reads, scratch, unread, after_good_write)

    def _judge_reads(
        self, reads: list[tuple[int, int, str]], scratch: dict[str, Any],
        unread: Callable[[str], tuple[str, str]], after_good_write: bool,
    ) -> tuple[str, str] | None:
        rows, wrong, short = [], [], []
        erased = other = Difference()
        for (image, w), (address, size, path) in zip(self.planned, reads):
            region = image.region
            row = {"address": w["address"], "size": region.size, "match": False}
            rows.append(row)
            try:
                board = Path(path).read_bytes()
            except OSError:
                board = b""
            if len(board) != size:
                short.append(hex_addr(address))
                row["sha256Actual"] = f"short-read:{len(board)}" if board else "missing"
                continue
            at = region.address - address
            for key, data in (("sha256Expected", image.data), ("sha256Actual", board)):
                row[key] = hashlib.sha256(data[at : at + region.size]).hexdigest()
            compare = compare_sectors(image, board)
            row["match"] = not compare.image.count
            if compare.image.count:
                wrong.append(w["address"])
            erased, other = erased + compare.erased, other + compare.other
        beside = {
            name: {"count": d.count, "first": hex_addr(d.first)}
            for name, d in (("erased", erased), ("changed", other)) if d.first is not None}
        found: dict[str, Any] = {"performed": True, "ok": False, "regions": rows, "beside": beside}
        if erased.first is not None:
            message = messages.neighbours_erased(
                erased.count, hex_addr(erased.first), self._block().get("backup", {}).get("path"),
                wrong, after_good_write)
            scratch["readback"] = {**found, "message": message}
            return "flash.readback-mismatch", message
        if wrong:
            scratch["readback"] = found
            return "flash.readback-mismatch", ", ".join(wrong)
        if short:
            result = unread(f"J-Link did not read {', '.join(short)} completely")
            scratch["readback"]["regions"] = rows
            return result
        scratch["readback"] = {**found, "ok": True}
        # After a failed write, J-Link can have changed the other data. Then the record stays open.
        self.good = after_good_write or other.first is None
        return None

    def confirm(self, plan: FlashPlan) -> tuple[str, str] | None:
        """The compare after a write that J-Link calls good: `None`, or the failure. A board that
        cannot be read is no failure; then the record stays open. Other data is one, also when the
        core was not proven to be halted for the second read. `jlink.freshReadback`."""
        block, scratch = self._block(), {}
        try:
            failure = self.read_back(plan, scratch, True)
        except OSError as err:  # no room for the read data
            failure = ("flash.readback-failed", str(err))
            scratch["readback"] = {"reason": str(err)}
        found = scratch["readback"]
        info: dict[str, Any] = {
            "transcript": scratch.get("readbackSession", {}).get("transcriptPath")}
        block["freshReadback"] = info
        if found.get("regions"):
            info["regions"] = found["regions"]
        if found.get("beside"):
            info["beside"] = found["beside"]
        if scratch.get("haltedRead"):
            info["haltedRead"] = scratch["haltedRead"]
        if failure is None:
            info["state"] = "verified"
            block["verification"] = fc.VERIFICATION_READBACK
            block["verificationNote"] = fc.VERIFICATION_READBACK_NOTE
            if self.ctx.no_reset:
                block["resetNote"] = messages.no_reset_note(True, compared=True)
            return None
        if info.get("haltedRead", {}).get("unconfirmed"):
            info.update(state="unconfirmed", reason=found["reason"])
            return failure[0], found["message"]
        if failure[0] != "flash.readback-mismatch":
            info.update(
                state="unreachable", reason=found["reason"],
                message=found.get("message") or (
                    messages.readback_unfinished() if self.ctx.stopped_by
                    else messages.new_session_unreadable(self.ctx.readback, False)))
            return None
        info["state"] = "differs"
        return failure[0], found.get("message") or messages.new_session_differs(
            fc._other_data_at(found["regions"]), self.ctx.no_reset,
            block.get("backup", {}).get("path"))

    # ── the end ─────────────────────────────────────────────────────────────

    def settle(self, wrote: bool = False) -> None:
        """Clear the mark when every session has ended, and close the record when the board is
        known to be good. `wrote`: J-Link reported a good write and nothing speaks against it. A
        record that cannot be changed is left as it is: the next run sees it."""
        if self.record is None:
            return
        try:
            if wrote and not self.good:
                self.record = backup.set_write_good(self.record, True)
            if not jlink_may_run(self.ctx):
                self.record = backup.set_jlink_may_run(self.record, False)
                if self.good:
                    self.record = backup.mark_done(self.record)
        except backup.StoreError as err:
            self._block().setdefault("backup", {})["error"] = str(err)
        self._show_record()

    def with_folder(self, message: str) -> str:
        """The message of a failure. While the record of this flash is open, it names the folder."""
        if self.record is None or self.record.state != backup.OPEN or (
                str(self.record.path) in message):
            return message
        return message + messages.data_folder(str(self.record.path))

    def _show_record(self) -> None:
        record = self.record
        if record is not None:
            self._block().setdefault("backup", {}).update(
                path=str(record.path), state=record.state, jlinkMayRun=record.jlink_may_run,
                writeGood=record.write_good,
                sectors=[hex_addr(s.address) for s in record.sectors])

    def _block(self) -> dict[str, Any]:
        return self.report.setdefault("jlink", {})


# ── the issues of an entry ──────────────────────────────────────────────────


def refusal_issue(code: str | None, message: str) -> Issue | None:
    """Literal `Issue(...)` calls, for the gate of the issue codes."""
    if code == STORE_UNUSABLE:
        return Issue("flash.backup-store-unusable", "error", message)
    if code == PROBE_BUSY:
        return Issue("flash.probe-busy", "error", message)
    if code == DAMAGED:
        return Issue("flash.backup-damaged", "error", message)
    if code == STILL_RUNNING:
        return Issue("flash.jlink-still-running", "error", message)
    if code == UNREAD:
        return Issue("flash.sector-read-failed", "error", message)
    if code == CHANGED:
        return Issue("flash.old-data-changed", "error", message)
    if code == OUTSIDE_MRAM:
        return Issue("flash.write-outside-mram", "error", message)
    return None


def files_note(entry: Any) -> list[str]:
    """A line of text only: `jlink.keptFolders` says it in the JSON output."""
    kept = entry.extra.get("jlink", {}).get("keptFolders")
    return [messages.files_kept(kept)] if kept else []


def notes(entry: Any, before: list[Issue]) -> list[Issue]:
    """What a user must know beside the result of the entry. `before`: the issues of the run so
    far."""
    jlink, setools = entry.extra.get("jlink", {}), entry.extra.get("setools", {})
    out = []
    # `flash_ram_sessions.retried_warning` tells those of a RAM run, which has no read-back.
    retries = jlink.get("sessionRetries", ()) if entry.method != "ram_run" else ()
    crashed = [(r["session"], r["exitStatus"]) for r in retries if "reason" not in r]
    if retries:
        out.append(Issue("flash.session-retried", "warning", f"{entry.id}: " + " ".join([
            *([messages.session_retried(crashed)] if crashed else []),
            *([messages.halt_retried(n)] if (n := len(retries) - len(crashed)) else [])])))
    if (jlink.get("coreState") == "locked-up" and running.compared(entry.extra)
            and jlink.get("runningProgram") != running.OTHER):  # that has its own warning
        out.append(Issue(
            "flash.program-crashed", "warning", f"{entry.id}: {messages.program_crashed()}"))
    if setools.get("scratch") and not setools.get("scratchRemoved"):
        out.append(Issue(
            "flash.setools-scratch-left", "warning", messages.scratch_left(setools["scratch"])))
    if jlink.get("sectorSizeMeasured") is False and all(i.code != UNMEASURED for i in before):
        out.append(Issue(
            "flash.sector-size-unmeasured", "warning", messages.sector_size_unmeasured()))
    if jlink.get("mramWindowKnown") is False and all(i.code != NO_WINDOW for i in before):
        out.append(Issue("flash.mram-window-unknown", "warning", messages.mram_window_unknown()))
    version = (jlink.get("haltCheck") or {}).get("ignoresFailedHalt")
    if version and all(i.code != IGNORES_HALT for i in before):
        out.append(Issue(
            "flash.jlink-ignores-failed-halt", "warning", messages.ignores_failed_halt(version)))
    lost = [
        r for r in (jlink.get("openBackups") or {}).get("records", ())
        if not r["onlyErased"] and not r["writeGood"]]
    if lost:
        out.append(Issue(
            "flash.backup-open", "warning", f"{entry.id}: " + messages.backup_open(
                [(r["path"], r["created"]) for r in reversed(lost)])))
    folder = (jlink.get("backup") or {}).get("path")
    changed = (jlink.get("freshReadback") or {}).get("beside", {}).get("changed")
    after_failure = (jlink.get("failedWrite") or {}).get("beside", {}).get("changed")
    if changed or after_failure:
        said = messages.neighbours_changed(
            changed["count"], changed["first"], folder) if changed else (
            messages.neighbours_changed_failed(
                after_failure["count"], after_failure["first"], folder))
        out.append(Issue("flash.neighbour-changed", "warning", f"{entry.id}: {said}"))
    return out
