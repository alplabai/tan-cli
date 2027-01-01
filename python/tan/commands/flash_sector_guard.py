# SPDX-License-Identifier: Apache-2.0
"""One Flow D write that keeps the data beside its images (tan-cli#1712).

The order of one write, each step in its own J-Link process:

1. The probe lock, the backup store, and the older records of this probe; only then J-Link lists the
   probes (`open_guard`, and
   `flash_old_records` for everything about older records).
2. Halt the core and read the partly covered sectors, and the boot list for `flash_boot_list`. When
   the write can cost a program, the user must say yes (`flash_boot_question`). When the board has
   lost data that an older record has, the user says whether it goes into the write. Save both as
   an `open` record.
3. Check that they are still the same, then write whole sectors, first those at a place that
   nothing on the board uses (`flow_d_order`). If they are not the same, nothing was written:
   steps 2 and 3 run once more, unless data became 0xFF in between.
4. Compare all written sectors in a new session. Only a good compare closes the record. After every
   write that J-Link calls good, the older records of this probe do not count any more there.

The mark "J-Link may still run" of the record is set with the session that writes. It goes only
when no session of this entry is left without a proven end (`ctx.stopped_by`). If tan is killed, the
mark stays; the record also says whether the write itself has ended, and only that one counts for
the next run. For the other sessions there is `jlink_notes`. While it stays, the
files of the sessions stay too, because that J-Link may still read them."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_detached, flash_listing, flash_stopped, flash_watchdog
from tan.commands import flash_other_core, jlink_lease, jlink_notes, other_core_notes
from tan.commands import flash_old_records as old_records
from tan.commands import flash_read_session as read_session
from tan.commands import flash_write_guard as write_guard
from tan.commands.flash_boot_question import delisted
from tan.commands.flash_halted_read import MISMATCH, read_board, session_facts
from tan.commands.flash_old_records import (
    DAMAGED, MISSING, PROBE_BUSY, STILL_RUNNING, OldRecords, Refused, is_wrapper,
)
from tan.commands.flash_other_core import OtherCore
from tan.commands.flash_placement import OUTSIDE_MRAM, mram_window
from tan.commands.flash_ram import silicon_for
from tan.commands.flash_ram_halt import without_restart
from tan.commands.flash_sector_files import regions_of, sector_file, swaps_of, what_arrived
from tan.commands.flash_sessions import known_chip
from tan.core import flash_backup as backup
from tan.core import flash_boot_list as boot_list
from tan.core import flow_d_messages as messages
from tan.core import flow_d_running as running
from tan.core import jlink_lease_messages as lease_messages
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flash_list_compare import second_read_trouble, written, written_message
from tan.core.flash_rerun import changed_ranges
from tan.core.flow_d_halt import Verdict
from tan.core.flow_d_order import new_places_first
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.flow_d_sectors import compare_script, debug_access_answered, whole_sector_script
from tan.core.jlink_crash import status_text
from tan.core.old_data_question import open_warnings
from tan.core.ram_run import E8_SILICON
from tan.core.sector_pad import (
    Difference, Region, SectorImage, build_sector_image, compare_sectors, edge_sectors,
)
from tan.envelope import Issue

STORE_UNUSABLE = "flash.backup-store-unusable"
UNREAD = "flash.sector-read-failed"
CHANGED = "flash.old-data-changed"
UNMEASURED = "flash.sector-size-unmeasured"
NO_WINDOW = "flash.mram-window-unknown"
IGNORES_HALT = "flash.jlink-ignores-failed-halt"


@dataclass(frozen=True)
class Attempt:
    """What the write session was and what it said. `inline` belongs to `--readback`."""

    plan: FlashPlan
    outcome: Any
    verdict: Verdict
    inline: Any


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
    """Take the lock until `stack` closes, look at what older runs left, and only then let J-Link
    list the probes: even a listing opens the probe of a write that runs. Raises `Refused`, with the
    text of the probe guard when that one refused. `images`: how many can have data beside them; 0
    for `--raw`, which writes whole sectors."""
    guard = SectorGuard(ctx, entry_id, probe, jlink_exe, report, stack)
    ctx.sessions.new_entry(report)
    try:
        backup.prepare_store(guard.store, 2 * images * SECTOR_BYTES)
        guard.take_probe()
        if refusal := jlink_notes.still_run(probe, jlink_exe):
            raise Refused(STILL_RUNNING, refusal)
        if not jlink_notes.rest(probe, jlink_exe):
            from tan.commands import flash_listing  # noqa: PLC0415 -- it imports the flash modules

            raise Refused(None, flash_listing.unstable(probe))
        if probe is not None:
            probe.block = guard._block()
            refusal = fc._probe_guard_refusal(probe, fc._jlink_program(None, jlink_exe), None,
                                              ctx.workspace)
            if refusal is not None:
                told = without_restart(probe, refusal)  # with the sentence of `with_open`, when it changes
                probe.tripped = told if told != refusal else old_records.with_open(
                    refusal, *jlink_notes.probe_names(probe))
                raise Refused(None, probe.tripped)
            probe.fresh = True
            if old_records.probe_key(*jlink_notes.probe_names(probe)) != guard.old.ours:
                guard.take_probe()  # only the list told its serial number
    except (backup.StoreError, Refused) as err:
        # Only with the lock: else another tan can work now, and the note can be its own.
        if guard.old is not None and getattr(err, "code", None) != PROBE_BUSY:
            other_core_notes.say(jlink_notes.probe_names(probe), refused=True)
        if isinstance(err, Refused):
            raise
        raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
    other_core_notes.say(jlink_notes.probe_names(probe), flash=True)
    stack.push(guard.other.finish)  # behind the lock, so that it runs before the lock is free
    return guard


class SectorGuard:
    def __init__(
        self, ctx: Any, entry_id: str, probe: Any, jlink_exe: str | None, report: dict[str, Any],
        stack: contextlib.ExitStack,
    ) -> None:
        self.ctx, self.entry_id, self.probe, self.jlink_exe = ctx, entry_id, probe, jlink_exe
        self.report, self.stack = report, stack
        self.other = OtherCore(self)
        self.serial: str | None = None
        self.usb_path: str | None = None
        self._locks = contextlib.ExitStack()
        try:
            self.store = backup.default_store(os.environ)
        except backup.StoreError as err:
            raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err
        self.old: Any = None  # `OldRecords`, from `take_probe`
        self.boot_list: Any = None  # `BootList`, set for Flow D
        self.question: Any = None  # `BootQuestion`, the same
        self.record: backup.Record | None = None
        self.planned: list[tuple[SectorImage, dict[str, Any]]] = []
        #: As `planned`, but with only what the board had beside the images.
        self.found: list[SectorImage] = []
        #: The sectors of the boot list that the last write session compared.
        self.listed: dict[int, bytes] = {}
        #: What the last round read before its write, of the sectors that a second one reads again.
        self.seen: dict[int, list[bytes]] = {}
        self.good = False
        #: The compare inside the write session found other data, so nothing closes a record.
        self.inline_failed = False
        #: From the last read of the board: every written sector, and the other data beside the
        #: images as `(address, data)`.
        self.now: dict[int, bytes] = {}
        self.changed: list[tuple[int, bytes]] = []

    def show_limits(self) -> None:
        """What tan does not know about this chip, for a write that has data beside its images."""
        if not size_measured(self.ctx):
            self._block()["sectorSizeMeasured"] = False
        if mram_window(self.ctx) is None:
            self._block()["mramWindowKnown"] = False

    def take_probe(self) -> None:
        """Lock the probe as far as this run knows it now, and look at the older records of it. The
        first time, no other run may be about this probe without a known name for it."""
        first, names = self.old is None, jlink_notes.probe_names(self.probe)
        locks = contextlib.ExitStack()
        self.stack.callback(locks.close)
        try:
            jlink_lease.lock(locks, self.store, names, jlink_lease.me(backup.FLASH), first)
        except jlink_lease.Busy as busy:
            raise Refused(PROBE_BUSY, lease_messages.busy(
                busy.holder, busy.how, messages.FLOW_D.wrote_nothing)) from None
        self._locks.close()
        self._locks, (self.serial, self.usb_path) = locks, names
        self.old = OldRecords(
            self.ctx, self.entry_id, self.store, *names, self.jlink_exe, self._block(),
            getattr(self.probe, "snapshot", None) or (), {} if first else self.old.first_said)
        self.old.check()

    # ── read, save, write ───────────────────────────────────────────────────

    def write(
        self, plan: FlashPlan, writes: list[dict[str, Any]],
        inline_for: Callable[[FlashPlan], Any],
    ) -> Attempt:
        """Raises `Refused` when no write session was started, with the text of the probe guard
        when that one refused. After a signal there is no second write session."""
        attempt = self._attempt(plan, writes, inline_for)
        if attempt.verdict.old_data_changed and not (self.ctx.ctrl_c_in or self.ctx.stopped_by):
            self._first_failed(attempt)
            with flash_watchdog.refusal_told(
                    self._block(), self.probe, write_guard._earlier_open(self._block())):
                attempt = self._attempt(plan, writes, inline_for, attempt)
        return attempt

    def _prepare(
        self, plan: FlashPlan, writes: list[dict[str, Any]], inline_for: Callable[[FlashPlan], Any],
        first: Attempt | None,
    ) -> tuple[FlashPlan, Any]:
        """Read the old sectors, build the files, and save the record: `(plan, inline)`."""
        images = [(r, Path(w["path"]).read_bytes()) for r, w in zip(regions_of(writes), writes)]
        folder = self.scratch()
        edges = edge_sectors([r for r, _ in images])
        old_files = [(base, sector_file(folder, "old", base)) for base in edges]
        old, before = self.read_old(
            plan, first, old_files, self.boot_list.extra(folder, old_files)), self.found
        self.found = [build_sector_image(region, data, old) for region, data in images]
        if first is not None:
            self._check_second_read(first, before, old)
            flash_stopped.end_if_told()
        if self.boot_list.look(
                self, plan, [(r.name, r.address, data) for r, data in images], old, folder,
                second=first is not None) and old_files:
            # That took time. The old data is read again, so that a program has no more time to
            # change it before the write than without the boot list.
            old = self.read_old(plan, None, old_files, known=old)
            self.boot_list.compare(old)
        old = self.question.settle(plan, old, old_files, folder)
        self.found = [build_sector_image(region, data, old) for region, data in images]
        filled = self.old.fill(old, [r for r, _ in images])
        self.planned = [
            (build_sector_image(r, data, filled), w) for (r, data), w in zip(images, writes)]
        for image, _w in self.planned:
            Path(sector_file(folder, "new", image.address)).write_bytes(image.data)
        self.listed = self.boot_list.compared(old)
        self.seen = {**self.boot_list.reads(), **{base: [data] for base, data in old.items()}}
        # One check for each sector. The write keeps some sectors of the list, and has a check there.
        for base in sorted(self.listed.keys() - old.keys()):
            old_files.append((base, os.path.join(folder, backup.list_file(base))))
            Path(old_files[-1][1]).write_bytes(self.listed[base])
        swaps = swaps_of(writes, folder)
        padded = replace(plan, jlink_script=whole_sector_script(new_places_first(
            plan.jlink_script or "", swaps, self.boot_list.used()), swaps, old_files))
        padded = flash_watchdog.armed(padded, self.ctx, self._block(), folder)
        flash_watchdog.note_hp(self._block(), self.boot_list.table, regions_of(writes))
        inline = inline_for(padded)
        if inline is not None:
            self.stack.callback(self._remove, inline.tmp)
            padded = replace(padded, jlink_script=inline.script)
        self.other.check(self.boot_list.table)
        self._save(images, filled)
        return padded, inline

    def read_old(
        self, plan: FlashPlan, first: Attempt | None, files: list[tuple[int, str]],
        extra: Sequence[tuple[int, str]] = (), known: dict[int, bytes] | None = None,
    ) -> dict[int, bytes]:
        """The halt check, which reads the partly covered sectors into `files`. `known`: the same
        data from the check before. It counts when now only the halt fails: the write session
        halts the core itself and compares the data before it writes."""
        self.other.hold(plan)
        refusal = write_guard.check_halt(
            plan, self.ctx, self.probe, self.jlink_exe, self.entry_id, self.report,
            messages.FLOW_D, files, extra, was_good=known is not None)
        check = self._block().get("haltCheck", {})
        if refusal is not None:
            tripped = self.probe is not None and self.probe.tripped
            if first is not None:
                why = self.ctx.sessions.list_cause or tripped  # one next step: that of this message
                refusal = self._not_read_again(first, why if tripped else check["reason"])
                if tripped:  # the same text in both, so that the issue keeps its code
                    self.probe.tripped = refusal
            raise Refused(UNREAD if check.get("unreadSectors") else None, refusal,
                          write_guard.probe_code(check))
        if known is not None and "failedAgain" in check:
            for base, path in files:  # the write session compares the chip with these files
                Path(path).write_bytes(known[base])
        return {base: Path(path).read_bytes() for base, path in files}

    def _save(self, images: list[tuple[Region, bytes]], beside: dict[int, bytes]) -> None:
        """`beside`: the whole edge sectors that are written around the images. So this record has
        the data that comes back from an older one too, and the older one is not needed any more.
        The mark "J-Link may still run" comes with the session (`note_session`)."""
        # A session of this run can have crashed and left a program that still uses the probe.
        if refusal := jlink_notes.still_run(self.probe, self.jlink_exe):
            raise Refused(STILL_RUNNING, refusal)
        self.record = backup.save_record(
            self.store, self.entry_id, images, beside,
            chip_id=known_chip(self._block()), probe_serial=self.serial, usb_path=self.usb_path,
            wrapper=is_wrapper(self.jlink_exe), jlink_may_run=False, boot_list=self.listed)
        self._show_record()

    def note_session(self, folder: str | None) -> None:
        """Before J-Link starts: the record gets the mark and the name of the session folder."""
        if self.record is not None:
            self.record = backup.set_session(self.record, folder)
            self._show_record()

    def forget_session(self, folder: str) -> None:
        """This J-Link has ended, and the record says so. The mark stays for the sessions that
        follow, but no later run asks about the write. The folder goes at the end of the entry, but
        not while the record still names it."""
        with self._record_errors():
            self.note_session(None)
            self.stack.callback(flash_detached._remove, folder)

    def save_mark(self, images: list[tuple[Region, bytes]]) -> None:
        """For `--raw`: a record of whole sectors, without old data. Right before the write."""
        self.old.show()  # the ID of the chip is known now
        try:
            self._save(images, {})
        except Refused:  # it has its own code: a J-Link still runs
            raise
        except (backup.StoreError, FlashPlanError) as err:
            raise Refused(STORE_UNUSABLE, messages.store_unusable(str(err))) from err

    def settle_mark(self, good: bool) -> None:
        """After a `--raw` write. `good`: it succeeded. Otherwise the board may be incomplete, and
        the record stays `open` to say so, unless nothing was written."""
        # Without this fact, the guard of the probe stopped the session before J-Link started.
        facts = self._block().get("haltBeforeWrite", {"written": "nothing"})
        self.good = good or facts.get("written") == "nothing"
        self.settle(wrote=good)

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
            # In the second round, before the second read has shown that nothing was written.
            open_yet = (first is not None and not self.good and self.record is not None
                        and self.record.state == backup.OPEN)
            raise Refused(None, self._not_read_again(first, str(err)) if open_yet
                          else messages.cannot_prepare(str(err))) from err
        outcome = flash_detached.execute(padded, self, write_guard.kept_in(self._block()))
        if not outcome.success and self.probe is not None and self.probe.tripped:
            self.good = True  # the write session was never started
            self.settle()
            raise Refused(None, self.probe.tripped)
        verdict = write_guard.judge_write(padded, outcome, self.ctx, self.entry_id, self._block())
        # Nothing was written, so there is nothing that the record must bring back. After a failed
        # check of the old data only J-Link says so: a second read decides, or the record stays open.
        self.good = verdict.facts.get("written") == "nothing" and not verdict.old_data_changed
        return Attempt(padded, outcome, verdict, inline)

    def _check_second_read(
        self, first: Attempt, before: list[SectorImage], old: dict[int, bytes],
    ) -> None:
        """The data was read again (`old`) after the first check had failed. Data that became 0xFF is
        no change by a program: J-Link may have started a write that its output does not show. The
        same for data that became what this run writes."""
        erased = Difference()
        for was, now in zip(before, self.found):
            erased += compare_sectors(was, now.data).erased
        trouble = None
        if erased.first is None and self.record is not None:
            folder, (listed, state) = str(self.record.path), self.boot_list.again(old)
            same = written(self.seen, {**listed, **old}, [image for image, _w in self.planned])
            trouble = written_message(same, folder) if same else second_read_trouble(
                self.seen, listed, state, before != self.found or not self.listed, folder)
        if trouble is not None:
            self._may_be_incomplete(first)
            raise Refused(CHANGED, trouble)
        if erased.first is None or self.record is None:
            self.good = True
            flash_stopped.wrote_nothing()
            self.settle()  # closes the first record
            return
        self._may_be_incomplete(first)
        raise Refused(CHANGED, messages.old_data_erased(
            erased.count, hex_addr(erased.first), write_guard.kept_in(self._block())))

    def _not_read_again(self, first: Attempt, why: str) -> str:
        """The message when there is no second read."""
        self._may_be_incomplete(first)
        return messages.second_read_failed(
            why.rstrip("."), write_guard.kept_in(self._block()), jlink_may_run(self.ctx))

    def _may_be_incomplete(self, first: Attempt) -> None:
        """No second read shows that the first write session wrote nothing."""
        self.ctx.stopped_by.append((self.entry_id, messages.STOP_INCOMPLETE))
        self._block()["haltBeforeWrite"] = {**first.verdict.facts, "written": "unknown"}

    def _first_failed(self, attempt: Attempt) -> None:
        """The old data changed after tan had read it. The record stays open until the second
        read."""
        self._block()["oldDataRetry"] = fc._save_session_log(
            self.ctx, self.entry_id, "old-data-changed", attempt.plan.jlink_script or "",
            attempt.outcome)
        self.settle()

    def scratch(self) -> str:
        """A new temporary folder of this entry (`_remove`)."""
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
        self.changed = []
        failure = read_board(
            lambda halted, out: self._read_once(plan, out, after_good_write, halted),
            scratch, self.ctx, write_guard.kept_in(self._block()), self._block())
        # A second read without a proven halt decides nothing, also when it found no difference.
        self.good = self.good and failure is None and not self.inline_failed
        bad = not after_good_write or self.inline_failed or (failure is not None and (
            failure[0] == MISMATCH or scratch.get("haltedRead", {}).get("unconfirmed")))
        with self._record_errors():
            if bad and self.changed and self.record is not None:
                # It looks like good data, so a later flash knows only from the record that the
                # saved data belongs there.
                self.record = backup.set_changed(self.record, sorted(set(self.changed)))
        if failure is None:
            self.old.written(True)
        return failure

    @contextlib.contextmanager
    def _record_errors(self) -> Iterator[None]:
        """A record that cannot be changed is left as it is: the next run sees it."""
        try:
            yield
        except backup.StoreError as err:
            self._block().setdefault("backup", {})["error"] = str(err)

    def _read_once(
        self, plan: FlashPlan, scratch: dict[str, Any], after_good_write: bool, halted: bool,
    ) -> tuple[str, str] | None:
        self.good = False  # only the read that counts decides
        folder = self.scratch()
        reads = [
            (i.address, len(i.data), sector_file(folder, "now", i.address)) for i, _w in self.planned]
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
            return unread(self.probe.tripped, self._elsewhere(None, after_good_write))
        done = write_guard.ended(
            outcome, self.ctx, self.entry_id,
            messages.STOP_CHECK if after_good_write else messages.STOP_JLINK)
        scratch["readbackSession"] = fc._save_session_log(
            self.ctx, self.entry_id, "readback-halted" if halted else "readback", script, outcome)
        text = f"{outcome.stdout}\n{outcome.stderr}"
        scratch.update(session_facts(text, halted, done))
        if not done:
            return unread(write_guard.no_end(outcome, "read-back"))
        if why := read_session.refused(outcome):
            return unread(why, messages.read_back_refused(why))
        if said := self._elsewhere(outcome, after_good_write):
            return unread(said, said)
        if not scratch["halted"]:
            if read_session.crashed(outcome):
                count = self.ctx.sessions.crashes()
                return unread(
                    f"J-Link crashed{messages.times(count)} "
                    f"(exit status {status_text(outcome.returncode)})",
                    messages.new_session_unreadable(self.ctx.readback, count))
            if not outcome.success:
                return unread(read_session.quoted_tail(outcome) or "session failed")
            if not debug_access_answered(text):
                return unread("debug access did not answer")
        return self._judge_reads(reads, scratch, unread, after_good_write)

    def _elsewhere(self, outcome: Any, good: bool) -> str | None:
        return write_guard.elsewhere(outcome, self.ctx, self.entry_id, self._block(), good)

    def _judge_reads(
        self, reads: list[tuple[int, int, str]], scratch: dict[str, Any],
        unread: Callable[[str], tuple[str, str]], after_good_write: bool,
    ) -> tuple[str, str] | None:
        rows, wrong, short, boards = [], [], [], []
        erased = other = Difference()
        for (image, w), (address, size, path) in zip(self.planned, reads):
            region, arrived = image.region, what_arrived(path)
            # The rest of a short read counts as good here: only bytes that arrived can differ.
            boards.append(board := arrived[:size] + image.data[len(arrived):])
            compare = compare_sectors(image, board)
            differs = compare.image.count > 0
            erased, other = erased + compare.erased, other + compare.other
            row = {"address": w["address"], "size": region.size, "match": False}
            rows.append(row)
            if differs:
                wrong.append(w["address"])
            if len(arrived) != size:
                short.append(hex_addr(address))
                row["sha256Actual"] = f"short-read:{len(arrived)}" if arrived else "missing"
                row["differs"] = differs
                continue
            at = region.address - address
            for key, data in (("sha256Expected", image.data), ("sha256Actual", board)):
                row[key] = hashlib.sha256(data[at : at + region.size]).hexdigest()
            row["match"] = not differs
        self._remember(boards, scratch["halted"] and not short)
        beside = {
            name: {"count": d.count, "first": hex_addr(d.first)}
            for name, d in (("erased", erased), ("changed", other)) if d.first is not None}
        found: dict[str, Any] = {"performed": True, "ok": False, "regions": rows, "beside": beside}
        if erased.first is not None:
            message = messages.neighbours_erased(
                erased.count, hex_addr(erased.first), write_guard.kept_in(self._block()), wrong,
                after_good_write)
            scratch["readback"] = {**found, "message": message}
            return "flash.readback-mismatch", message
        if wrong:
            scratch["readback"] = found
            return "flash.readback-mismatch", ", ".join(wrong)
        if short:
            result = unread(f"J-Link did not read {', '.join(short)} completely")
            scratch["readback"].update(regions=rows, beside=beside)
            return result
        scratch["readback"] = {**found, "ok": True}
        # After a failed write, J-Link can have changed the other data. Then the record stays open.
        self.good = after_good_write or other.first is None
        return None

    def _remember(self, boards: list[bytes], proven: bool) -> None:
        """For the records. After a complete read with a halted core, only that read counts; else
        the differences of all reads do."""
        self.now, changed = {}, []
        for (image, _w), board in zip(self.planned, boards):
            changed += changed_ranges(image.data, board, image.address, image.region)
            self.now.update({
                image.address + n: board[n : n + SECTOR_BYTES]
                for n in range(0, len(board), SECTOR_BYTES)})
        self.changed = changed if proven else self.changed + changed

    def confirm(
        self, plan: FlashPlan, inline: tuple[str, str] | None,
    ) -> tuple[str, str] | None:
        """The compare after a write that J-Link calls good, and the failure of the entry or
        `None`. `inline`: the failure of the compare inside the write session. It stays one, but
        when it found other data, only this compare sees what is beside the images."""
        if self.ctx.stopped_by:  # the boot check or the read-back did not finish
            if inline is None:
                self.old.written(False)
                self._block()["freshReadback"] = {
                    "transcript": None, "state": "not-read",
                    "reason": messages.TOLD_TO_END if self._told_to_end()
                    else self._block().get("bootProbe", {}).get("message")
                    or "the boot check did not finish"}
            return inline
        self.inline_failed = inline is not None
        if inline is not None:
            flash_stopped.board_differs()
        if inline is None or inline[0] == MISMATCH:
            return self._compare(plan) or inline
        return inline

    def _told_to_end(self) -> bool:
        return any(why == messages.STOP_SIGNAL for _entry, why in self.ctx.stopped_by)

    def _compare(self, plan: FlashPlan) -> tuple[str, str] | None:
        """`None`, or the failure. A board that cannot be read is no failure; then the record stays
        open. Other data is one, also when the core was not proven to be halted for the second
        read. `jlink.freshReadback`."""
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
            if self.inline_failed:
                return None
            block["verification"] = fc.VERIFICATION_READBACK
            block["verificationNote"] = fc.VERIFICATION_READBACK_NOTE
            if self.ctx.no_reset:
                block["resetNote"] = messages.no_reset_note(True, compared=True)
            return None
        if info.get("haltedRead", {}).get("unconfirmed"):
            info.update(state="unconfirmed", reason=found["reason"])
            return failure[0], found["message"]
        if failure[0] != MISMATCH:
            self.old.written(False)
            stopped = write_guard.no_proven_end(self.ctx)
            self.ctx.stopped_by.append((self.entry_id, messages.STOP_UNREAD))
            info.update(
                state="unreachable", reason=found["reason"],
                message=found.get("message") or (
                    messages.readback_unfinished() if stopped
                    else messages.new_session_unreadable(self.ctx.readback, 0)))
            return None
        info["state"] = "differs"
        return failure[0], found.get("message") or messages.new_session_differs(
            fc._other_data_at(found["regions"]), self.ctx.no_reset, write_guard.kept_in(block))

    # ── the end ─────────────────────────────────────────────────────────────

    def settle(self, wrote: bool = False) -> None:
        """Clear the mark when every session has ended, and close the record when the board is
        known to be good. `wrote`: J-Link reported a good write and nothing speaks against it."""
        self.other.good = wrote
        if self.record is None:
            return
        with self._record_errors():
            if wrote and not self.good:
                self.record = backup.set_write_good(self.record, True)
            if not jlink_may_run(self.ctx):
                self.record = backup.set_jlink_may_run(self.record, False)
                if self.good:
                    self.record = backup.mark_done(self.record)
        if wrote:  # after the own record, so that no older one can stop that
            self.old.close(self.record.images, self.now if self.good else {})
        self._show_record()

    def with_folder(self, message: str) -> str:
        """The message of a failure. While the record of this flash is open, it names the folder
        with the old data."""
        folder = write_guard.kept_in(self._block())
        if self.record is None or self.record.state != backup.OPEN or not folder or (
                folder in message):
            return message
        return message + messages.data_folder(folder)

    def _show_record(self) -> None:
        record = self.record
        if record is not None:
            self._block().setdefault("backup", {}).update(
                path=str(record.path), state=record.state, jlinkMayRun=record.jlink_may_run,
                writeGood=record.write_good,
                sectors=[hex_addr(s.address) for s in record.sectors],
                **({"bootList": [hex_addr(address) for address, _hash in record.boot_list]}
                   if record.boot_list else {}))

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
    if code == "flash.earlier-flash-open":  # `--ram` (`open_flash`)
        return Issue("flash.earlier-flash-open", "error", message)
    if code == MISSING:
        return Issue("flash.old-data-missing", "error", message)
    if code == UNREAD:
        return Issue("flash.sector-read-failed", "error", message)
    if code == CHANGED:
        return Issue("flash.old-data-changed", "error", message)
    if code == OUTSIDE_MRAM:
        return Issue("flash.write-outside-mram", "error", message)
    if code == flash_other_core.NOT_STOPPED:
        return Issue("flash.other-core-not-stopped", "error", message)
    return None


def text_notes(entry: Any) -> list[str]:
    """Lines of text only: the JSON output has the same in `jlink.keptFolders`, in `bootList` and in
    the fields that `flash_old_records.note` names."""
    jlink = entry.extra.get("jlink", {})
    kept = jlink.get("keptFolders")
    return [*old_records.note(jlink), *([messages.files_kept(kept)] if kept else []),
            *boot_list.text_line(entry.id, entry.extra.get("bootList")),
            *flash_other_core.text_line(jlink)]


def _retried(rows: Sequence[dict[str, Any]]) -> str:
    """`jlink.sessionRetries` in words: a crash has no `reason`, and each reason has its own."""
    crashed = [(r["session"], r["exitStatus"]) for r in rows if "reason" not in r]
    halts = sum(r.get("reason") == read_session.NO_HALT for r in rows)
    return " ".join([
        *([messages.session_retried(crashed)] if crashed else []),
        *([messages.halt_retried(halts)] if halts else []),
        *flash_listing.retried(rows),
        *([f"{read_session.HUNG}, so tan stopped it and ran that session again. Nothing was written "
           "by that."] if any(r.get("reason") == read_session.HUNG for r in rows) else []),
        *(said for why, said in boot_list.RETRIES.items() if any(
            r.get("reason") == why for r in rows))])


def _probe_in_use(entry_id: str, session: str, jlink: dict[str, Any]) -> Issue:
    after_write = session in (read_session.READ_BACK, read_session.BOOT) or "oldDataRetry" in jlink
    return Issue("flash.probe-busy", "warning",
                 f"{entry_id}: {messages.probe_in_use(session, after_write)}")


def notes(entry: Any, before: list[Issue]) -> list[Issue]:
    """What a user must know beside the result of the entry. `before`: the issues of the run so
    far."""
    jlink, setools = entry.extra.get("jlink", {}), entry.extra.get("setools", {})
    out = []
    # `flash_ram_sessions.retried_warning` tells those of a RAM run, which has no read-back.
    retries = jlink.get("sessionRetries", ()) if entry.method != "ram_run" else ()
    if retries:
        out.append(Issue("flash.session-retried", "warning", f"{entry.id}: {_retried(retries)}"))
    if busy := jlink.get("probeBusy"):
        out.append(_probe_in_use(entry.id, busy, jlink))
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
    out += [*flash_watchdog.notes(entry), *flash_other_core.notes(entry)]
    version = (jlink.get("haltCheck") or {}).get("ignoresFailedHalt")
    if version and all(i.code != IGNORES_HALT for i in before):
        out.append(Issue(
            "flash.jlink-ignores-failed-halt", "warning", messages.ignores_failed_halt(version)))
    lost = [
        r for r in (jlink.get("openBackups") or {}).get("records", ())
        if not r["onlyErased"] and not r["writeGood"] and not r["programNotWritten"]]  # `open_warnings`
    if lost and entry.issue_code != MISSING:  # that refusal names them
        out.append(Issue(
            "flash.backup-open", "warning", f"{entry.id}: " + messages.backup_open(
                [(r["path"], r["created"]) for r in reversed(lost)])))
    out += [Issue("flash.backup-open", "warning", f"{entry.id}: {text}") for text in open_warnings(jlink)]
    out += [
        Issue("flash.backup-closed", "warning", f"{entry.id}: {text}")
        for text in old_records.closed_warnings(jlink)]
    out += delisted(entry)
    changed = next((
        found["beside"]["changed"]
        for found in (jlink.get("freshReadback") or {}, jlink.get("failedWrite") or {})
        if "changed" in found.get("beside", {})), None)
    if changed:
        say = messages.neighbours_changed if entry.status == "ok" else (
            messages.neighbours_changed_failed)
        said = say(changed["count"], changed["first"], write_guard.kept_in(jlink))
        out.append(Issue("flash.neighbour-changed", "warning", f"{entry.id}: {said}"))
    return out
