# SPDX-License-Identifier: Apache-2.0
"""One Flow D write that keeps the data beside its images (tan-cli#1712).

The order of one write, each step in its own J-Link process:

1. The probe lock, the backup store, and the older records of this probe (`open_guard`).
2. Halt the core and read the partly covered sectors. Save them as an `open` record.
3. Check that they are still the same, then write whole sectors. If they are not the same,
   nothing was written: steps 2 and 3 run once more.
4. Compare all written sectors in a new session. Only a good compare closes the record.

The mark "J-Link may still run" of the record goes only when no session of this entry is left
without a proven end (`ctx.stopped_by`). If tan is killed, the mark stays."""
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
from tan.commands import flash_write_guard as write_guard
from tan.commands import jlink_running
from tan.core import flash_backup as backup
from tan.core import flow_d_messages as messages
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flow_d_halt import Verdict
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.flow_d_sectors import (
    Swap, compare_script, debug_access_answered, whole_sector_script,
)
from tan.core.jlink_probe import canon_serial
from tan.core.sector_pad import (
    Difference, Region, SectorImage, build_sector_image, compare_sectors, edge_sectors,
    whole_sectors,
)
from tan.envelope import Issue

STORE_UNUSABLE = "flash.backup-store-unusable"
PROBE_BUSY = "flash.probe-busy"
DAMAGED = "flash.backup-damaged"
STILL_RUNNING = "flash.jlink-still-running"
UNREAD = "flash.sector-read-failed"
CHANGED = "flash.old-data-changed"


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


def open_guard(
    ctx: Any, entry_id: str, probe: Any, jlink_exe: str | None, report: dict[str, Any],
    stack: contextlib.ExitStack, images: int,
) -> SectorGuard:
    """Take the lock until `stack` closes, and look at what older runs left. Raises `Refused`."""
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
        self.planned: list[tuple[SectorImage, dict[str, Any]]] = []
        self.good = False

    # ── older records ───────────────────────────────────────────────────────

    def _is_mine(self, record: backup.Record) -> bool | None:
        """`True`: this probe, or a record without a probe, which can be any. `False`: another
        probe. `None`: not known, because one side has no serial number or no USB path."""
        if record.probe_serial is None and record.usb_path is None:
            return True
        unknown = False
        for theirs, ours in (
            (canon_serial(record.probe_serial or ""), canon_serial(self.serial or "")),
            (record.usb_path or "", self.usb_path or ""),
        ):
            if theirs and ours and theirs != ours:
                return False
            unknown = unknown or bool(theirs) != bool(ours)
        return None if unknown else True

    def check_old_records(self) -> None:
        records, damaged = backup.read_store(self.store)
        if damaged:
            raise Refused(DAMAGED, messages.backup_damaged(str(damaged[0].path), damaged[0].reason))
        ours = [(r, self._is_mine(r)) for r in records]
        marked = [(r, mine) for r, mine in ours if mine is not False and r.jlink_may_run]
        if marked:
            seen = jlink_running.running(self.jlink_exe)
            if seen is not False:
                raise Refused(STILL_RUNNING, messages.jlink_still_running(
                    str(marked[-1][0].path), seen is True))
            for record, mine in marked:
                if mine:
                    backup.set_jlink_may_run(record, False)
        left_open = [r for r, mine in ours if mine is not False and r.state == backup.OPEN]
        if left_open:
            self._block()["openBackups"] = {
                "count": len(left_open), "newest": str(left_open[-1].path)}

    # ── read, save, write ───────────────────────────────────────────────────

    def write(
        self, plan: FlashPlan, writes: list[dict[str, Any]],
        inline_for: Callable[[FlashPlan], Any],
    ) -> Attempt:
        """Raises `Refused` when no write session was started, with the text of the probe guard
        when that one refused."""
        attempt = self._attempt(plan, writes, inline_for)
        if attempt.verdict.old_data_changed:
            self._first_failed(attempt)
            attempt = self._attempt(plan, writes, inline_for)
        return attempt

    def _prepare(
        self, plan: FlashPlan, writes: list[dict[str, Any]], inline_for: Callable[[FlashPlan], Any],
    ) -> tuple[FlashPlan, Any]:
        """Read the old sectors, build the files, and save the record: `(plan, inline)`."""
        images = [(r, Path(w["path"]).read_bytes()) for r, w in zip(_regions(writes), writes)]
        folder = self._folder()
        edges = edge_sectors([r for r, _ in images])
        old_files = [(base, _file(folder, "old", base)) for base in edges]
        refusal = write_guard.check_halt(
            plan, self.ctx, self.probe, self.jlink_exe, self.entry_id, self.report,
            messages.FLOW_D, old_files)
        if refusal is not None:
            unread = self._block().get("haltCheck", {}).get("unreadSectors")
            raise Refused(UNREAD if unread else None, refusal)
        old = {base: Path(path).read_bytes() for base, path in old_files}
        self.planned = [
            (build_sector_image(region, data, old), w) for (region, data), w in zip(images, writes)]
        for image, _w in self.planned:
            Path(_file(folder, "new", image.address)).write_bytes(image.data)
        padded = replace(plan, jlink_script=whole_sector_script(
            plan.jlink_script or "", _swaps(writes, folder), old_files))
        inline = inline_for(padded)
        if inline is not None:
            self.stack.callback(shutil.rmtree, inline.tmp, ignore_errors=True)
            padded = replace(padded, jlink_script=inline.script)
        self.record = backup.save_record(
            self.store, self.entry_id, images, old,
            chip_id=self._block().get("dpidr"), probe_serial=self.serial, usb_path=self.usb_path)
        self._show_record()
        return padded, inline

    def _attempt(
        self, plan: FlashPlan, writes: list[dict[str, Any]], inline_for: Callable[[FlashPlan], Any],
    ) -> Attempt:
        try:
            padded, inline = self._prepare(plan, writes, inline_for)
        except Refused:
            raise
        except backup.StoreError as err:
            raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
        except (OSError, FlashPlanError) as err:
            raise Refused(None, messages.cannot_prepare(str(err))) from err
        outcome = fc._execute(
            padded, self.ctx.capture, self.ctx.venv_bin, self.ctx.workspace, self.probe,
            jlink_exe=self.jlink_exe)
        if not outcome.success and self.probe is not None and self.probe.tripped:
            self.good = True  # the write session was never started
            self.settle()
            raise Refused(None, self.probe.tripped)
        verdict = write_guard.judge_write(padded, outcome)
        # Nothing was written, so there is nothing that the record must bring back.
        self.good = verdict.facts.get("written") == "nothing"
        return Attempt(padded, outcome, verdict, inline)

    def _first_failed(self, attempt: Attempt) -> None:
        """The old data changed after tan had read it. Nothing was written."""
        self._block()["oldDataRetry"] = fc._save_session_log(
            self.ctx, self.entry_id, "old-data-changed", attempt.plan.jlink_script or "",
            attempt.outcome)
        self.settle()

    def _folder(self) -> str:
        folder = tempfile.mkdtemp(prefix="tan-sectors-")
        self.stack.callback(shutil.rmtree, folder, ignore_errors=True)
        return folder

    # ── compare ─────────────────────────────────────────────────────────────

    def read_back(
        self, plan: FlashPlan, scratch: dict[str, Any], after_good_write: bool,
    ) -> tuple[str, str] | None:
        """Read all written sectors in a new session. `None` when the images are there and
        nothing beside them was erased; else `(issue code, message)`. Fills `scratch` like
        `flash_cmd._flow_d_readback`."""
        folder = self._folder()
        reads = [
            (i.address, len(i.data), _file(folder, "now", i.address)) for i, _w in self.planned]
        script = compare_script(plan.jlink_script or "", reads)
        outcome = fc._execute(
            replace(plan, jlink_script=script), True, self.ctx.venv_bin, self.ctx.workspace,
            self.probe, jlink_exe=self.jlink_exe)

        def unread(why: str) -> tuple[str, str]:
            scratch["readback"] = {"performed": False, "reason": why}
            return "flash.readback-failed", why

        if self.probe is not None and self.probe.tripped:
            return unread(self.probe.tripped)
        done = write_guard.ended(
            outcome, self.ctx, self.entry_id,
            messages.STOP_CHECK if after_good_write else messages.STOP_JLINK)
        scratch["readbackSession"] = fc._save_session_log(
            self.ctx, self.entry_id, "readback", script, outcome)
        if not done:
            return unread(write_guard.no_end(outcome, "read-back"))
        if not outcome.success:
            return unread(fc._capture_tail(outcome) or "session failed")
        if not debug_access_answered(f"{outcome.stdout}\n{outcome.stderr}"):
            return unread("debug access did not answer")
        return self._judge_reads(reads, scratch, unread)

    def _judge_reads(
        self, reads: list[tuple[int, int, str]], scratch: dict[str, Any],
        unread: Callable[[str], tuple[str, str]],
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
                erased.count, hex_addr(erased.first), self._block().get("backup", {}).get("path"))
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
        self.good = True
        return None

    def confirm(self, plan: FlashPlan) -> tuple[str, str] | None:
        """The compare after a write that J-Link calls good: `None`, or the failure. A board that
        cannot be read is no failure; then the record stays open. `jlink.freshReadback`."""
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
        if failure is None:
            info["state"] = "verified"
            block["verification"] = fc.VERIFICATION_READBACK
            block["verificationNote"] = fc.VERIFICATION_READBACK_NOTE
            return None
        if failure[0] != "flash.readback-mismatch":
            info.update(
                state="unreachable", reason=found["reason"],
                message=messages.readback_unfinished() if self.ctx.stopped_by
                else messages.new_session_unreadable(self.ctx.readback))
            return None
        info["state"] = "differs"
        return failure[0], found.get("message") or messages.new_session_differs(
            fc._other_data_at(found["regions"]), self.ctx.no_reset)

    # ── the end ─────────────────────────────────────────────────────────────

    def settle(self) -> None:
        """Clear the mark when every session has ended, and close the record when the board is
        known to be good. A record that cannot be changed is left as it is: the next run sees it."""
        if self.record is None:
            return
        whys = {why for _entry, why in self.ctx.stopped_by}
        if not whys & {messages.STOP_JLINK, messages.STOP_CHECK}:
            try:
                self.record = backup.set_jlink_may_run(self.record, False)
                if self.good:
                    self.record = backup.mark_done(self.record)
            except backup.StoreError as err:
                self._block().setdefault("backup", {})["error"] = str(err)
        self._show_record()

    def _show_record(self) -> None:
        record = self.record
        if record is not None:
            self._block().setdefault("backup", {}).update(
                path=str(record.path), state=record.state, jlinkMayRun=record.jlink_may_run,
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
    return None


def notes(entry: Any) -> list[Issue]:
    """What a user must know beside the result of the entry."""
    jlink = entry.extra.get("jlink", {})
    out = []
    left = jlink.get("openBackups")
    if left:
        out.append(Issue(
            "flash.backup-open", "info",
            f"{entry.id}: {messages.backup_open(left['count'], left['newest'])}"))
    changed = (jlink.get("freshReadback") or {}).get("beside", {}).get("changed")
    if changed:
        out.append(Issue(
            "flash.neighbour-changed", "warning",
            f"{entry.id}: {messages.neighbours_changed(changed['count'], changed['first'])}"))
    return out
