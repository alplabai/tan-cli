# SPDX-License-Identifier: Apache-2.0
"""`tan flash` reads the board's boot list (ATOC) before a Flow D write, decides whether the write
would lose a program, and reports it in `entries[].bootList` (tan-cli#1696). `flash_boot_question`
asks the user about it.

The halt check of the write reads the sectors of the `atoc` row while the core is halted, so the
normal case has no session of its own. These cost one more halted session each:

* The package starts below that row: the sectors in between.
* The list is not good: the whole list again, once. It must be a new J-Link process, because J-Link
  answers a second read in the same one from its cache.
* The only reason to ask is memory that no entry names (`AtocDecision.unnamed`), and the halt check
  has not read all of it.

Together they take at most `READ_LIMIT_S`. They come before the old data of the write is read:
`SectorGuard` reads that again after them. In its second round, after the old data had changed,
there is none of them: only what that halt check read counts, and nothing of the first result stays.

The write session compares the bytes that were read last with the board before it writes
(`compared`, tan-cli#1712).

A read that fails, or shows nothing useful, never stops the flash: the state says so, and tan asks.
What stops it is no failed read, but what stops it after every other session too: a J-Link that may
still run, another probe, or another chip."""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_read_session as read_session
from tan.commands import flash_write_guard as write_guard
from tan.commands.boot_list_reader import som_preset
from tan.commands.flash_old_records import Refused
from tan.core import flash_boot_list as core
from tan.core import flow_d_messages as messages
from tan.core.atoc_decision import AtocDecision, PlannedWrite, Span, decide
from tan.core.atoc_region import AtocRegion, AtocRegionError, app_slots
from tan.core.atoc_table import OK, UNREADABLE, AtocTable, parse_package
from tan.core.boot_list_read import board_region
from tan.core.flash_plan import FlashPlan, fa_str, resolve_artefact_path
from tan.core.flow_d_halt import halt_proof
from tan.core.flow_d_order import used_spans
from tan.core.flow_d_report import SECTOR_BYTES
from tan.core.jlink_output import same_id, seen_chip
from tan.core.probe_dump import dump_timeout_s
from tan.core.setools_scratch import AtocReport

Sectors = dict[int, bytes]
#: One file that this run writes: its name in the plan, its address and its bytes.
Image = tuple[str, int, bytes]
_SPEED = re.compile(r"^speed (\d+)$", re.M)
_MAP = "app-package-map.txt"
#: For `flash.confirm-required` of a Flow D entry: scripts must not rely on the preview.
LATER_NOTE = " A later version of tan writes without `--confirm`; use `--dry-run` for a preview."


def _refuse_another_chip(outcome: Any, block: dict[str, Any], ctx: Any, entry_id: str) -> None:
    """The chip is checked before every write. This one was swapped after that check, so no later
    entry starts either: it may have no `expect_dpidr` that would find the wrong board."""
    known = block.get("idCheck", {}).get("dpidr")
    seen = seen_chip(outcome.stdout, outcome.stderr, known)
    if known and seen and not same_id(known, seen):
        ctx.stopped_by.append((entry_id, messages.STOP_CHIP))
        raise Refused(None, f"{messages.FLOW_D.nothing}: {messages.wrong_chip(known, seen)}")


def _place(ctx: Any) -> tuple[AtocRegion | None, dict[str, Span], str]:
    """Where this module keeps its list, its program slots, and why the first one is not known.
    Without slots, tan only does not recognise a program that changes its name."""
    path = os.path.join(str(ctx.sdk_root), "metadata", "e1m_modules", f"{ctx.sku}.yaml")
    preset = som_preset(path) if ctx.sdk_root and ctx.sku else None
    if preset is None:
        return None, {}, f"there is no usable alp-sdk metadata for the module {ctx.sku or '(none)'}"
    rows = preset.get("memory_map")
    try:
        region = board_region({str(ctx.sku): rows})
    except AtocRegionError as err:
        return None, {}, str(err)
    if region.end % SECTOR_BYTES:
        return None, {}, "the boot list in the alp-sdk metadata does not end with a 16 KiB sector"
    try:
        return region, app_slots(rows), ""
    except AtocRegionError:
        return region, {}, ""


def _whole(path: str) -> bytes | None:
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    return data if len(data) == SECTOR_BYTES else None


class BootList:
    """The board's boot list for one Flow D entry. Fills `report["bootList"]`."""

    def __init__(self, ctx: Any, flash_args: Any, report: dict[str, Any]) -> None:
        self._ctx, self._args, self._report = ctx, flash_args, report
        self._region, self._slots, self._why = _place(ctx)
        self._extra: list[tuple[int, str]] = []
        self._wanted: list[int] = []  # the sectors that the halt check reads for the list
        self._left, self._sessions, self._second = core.READ_LIMIT_S, 0, False
        self._judged: Sectors = {}  # what the last list was decoded from
        self._other: Sectors = {}  # an earlier read of it in the same flash that gave other bytes
        self._doubt = False  # there is one, and the last read gave no good list
        self._guard: Any = None
        self._plan: FlashPlan | None = None
        self._folder = ""
        self.new_names: tuple[str, ...] = ()  # the programs in the new list
        self._show(AtocTable(core.NOT_READ, core.NOT_READ_WHY), None)

    def _show(self, table: AtocTable, decision: AtocDecision | None) -> None:
        self.table, self.decision = table, decision
        self._report["bootList"] = core.report(table, self._region, decision)

    def note_answer(self, question: str, answer: str | None, source: str | None) -> None:
        self._report["bootList"]["decision"].update(
            question=question, answer=answer, answerFrom=source)

    def extra(self, folder: str, edges: Sequence[tuple[int, str]]) -> list[tuple[int, str]]:
        """`(address, file)` of the sectors of the list that the halt check does not read for the
        write anyway."""
        have = {address for address, _path in edges}
        # In the second round also the start of a long package, which had a session of its own.
        self._wanted = [] if self._region is None else sorted(
            {*core.list_sectors(self._region), *self._judged})
        self._extra = [
            (base, os.path.join(folder, f"list-{base:08X}.bin"))
            for base in self._wanted if base not in have]
        return self._extra

    def again(self, edges: Mapping[int, bytes]) -> tuple[Sectors, str | None]:
        """What the halt check of the second round read, before `look` judges it: the sectors, and
        the state of the list in them, `None` when one is missing."""
        if self._region is None:
            return {}, UNREADABLE
        now = self._from_the_check(self._region, edges)
        if len(now) < len(self._wanted):
            return now, None
        try:
            return now, core.decode(now, self._region).state
        except Exception:  # noqa: BLE001 -- as in `look`, which also says it
            return now, UNREADABLE

    def compared(self, edges: Mapping[int, bytes]) -> Sectors:
        """The bytes of the list that the write session must find: those that tan read last, whatever
        they mean. `edges`: the sectors that the write keeps, as they were read last. Empty when tan
        read none. When two reads gave different bytes and no good list, only those in `edges`: the
        others could stop a flash of a board that did not change."""
        return {at: edges.get(at, data) for at, data in sorted(self._judged.items())
                if at in edges or not self._doubt}

    def reads(self) -> dict[int, list[bytes]]:
        """What this round read of the list, also when it is not compared."""
        return {at: [data, *([self._other[at]] if at in self._other else [])]
                for at, data in self._judged.items()}

    def used(self) -> list[Span] | None:
        """What the list uses, for the order of the write; `None` when tan does not know it."""
        return used_spans(self.table)

    def differs(self, known: Mapping[int, bytes], edges: Mapping[int, bytes]) -> bool:
        """After one more halt check: it read other bytes than `known`, what `compared` gave. A
        sector that it did not read says nothing: the write session compares that one too."""
        if self._region is None:
            return False
        now = self._from_the_check(self._region, edges)
        return any(now.get(at, data) != data for at, data in known.items())

    def look(
        self, guard: Any, plan: FlashPlan, images: Sequence[Image], edges: Mapping[int, bytes],
        folder: str, second: bool = False,
    ) -> bool:
        """After the halt check. `edges`: the sectors that it read for the write. `guard` is the
        `SectorGuard`. `second`: its second round, which starts no session here. True when a
        session was started, which took time. Raises only `Refused`, when no J-Link may start now."""
        self._guard, self._plan, self._folder = guard, plan, folder
        self._second, self._sessions, self._judged = second, 0, {}
        try:
            self._show(*self._judge(images, edges))
        except Refused:
            raise
        except Exception as err:  # noqa: BLE001 -- reading must not stop a flash
            why = f"tan could not use what it read ({type(err).__name__}: {err})"
            self._show(AtocTable(UNREADABLE, why), core.not_readable(why))
        return self._sessions > 0

    def compare(self, edges: Mapping[int, bytes]) -> None:
        """`edges`: read again after the sessions of `look`. For these sectors the write session
        compares the chip with these bytes, so it does not notice that the list is no longer the one
        that was judged."""
        if self.table.state != UNREADABLE and any(
                self._judged.get(at, data) != data for at, data in edges.items()):
            why = "it changed after tan had read it"
            self._show(AtocTable(UNREADABLE, why), core.not_readable(why))

    def _judge(
        self, images: Sequence[Image], edges: Mapping[int, bytes],
    ) -> tuple[AtocTable, AtocDecision]:
        if self._region is None:
            why = f"tan does not know where this board keeps its boot list: {self._why}"
            return AtocTable(UNREADABLE, why), core.not_readable(why)
        table, data, sure = self._list(self._region, edges)
        self._judged = core.of_the_list(table, data, self._region)
        self._doubt = bool(self._other) and table.state != OK
        decision = self._decide(self._region, table, images)
        if decision.unnamed:
            # After a bad first read, the other sectors of that session prove nothing either.
            decision = self._unnamed(decision, data, edges if sure else {})
        return table, decision

    # ── the list ────────────────────────────────────────────────────────────

    def _from_the_check(self, region: AtocRegion, edges: Mapping[int, bytes]) -> Sectors:
        """The sectors of the list that the halt check read completely."""
        files, out = dict(self._extra), {}
        for base in self._wanted:
            part = _whole(files[base]) if base in files else edges.get(base)
            if part is not None:
                out[base] = part
        return out

    def _list(
        self, region: AtocRegion, edges: Mapping[int, bytes],
    ) -> tuple[AtocTable, Sectors, bool]:
        """The list, the sectors that it was decoded from, and whether the first read was good."""
        first = self._from_the_check(region, edges)
        if len(first) < len(self._wanted):
            table, data = AtocTable(UNREADABLE, "J-Link did not read all of it"), {}
        else:
            table, data = self._down(core.decode(first, region), first, region)
        if table.state == OK or self._second or self._crashed():
            return table, data, table.state == OK
        block, sessions = self._report["jlink"], self._sessions
        again, why = self._read(core.sectors_in([(min(data, default=region.atoc_start), region.end)]))
        if self._sessions > sessions:
            read_session.again(
                block, read_session.BOOT_LIST, core.NO_GOOD_LIST,
                block.get("haltCheck", {}).get("transcriptPath"))
        if why is not None:
            return AtocTable(UNREADABLE, why), data, False  # the write session still compares these
        second, again = self._down(core.decode(again, region), again, region)
        if any(again.get(at) != sector for at, sector in data.items()):
            self._other = data  # stays for the second round, which has only one read
        return core.two_reads(data, second, again), again, False

    def _down(
        self, table: AtocTable, data: Sectors, region: AtocRegion,
    ) -> tuple[AtocTable, Sectors]:
        """The same with the start of a package that begins below the sectors in `data`. Its hashes
        and signatures show whether the parts of both sessions belong together."""
        if table.needed_from is None:
            return table, data
        more, why = self._read(core.sectors_in([(table.needed_from, min(data))]))
        if why is not None:
            return AtocTable(UNREADABLE, why), data
        data = {**data, **more}
        return core.decode(data, region), data

    def _crashed(self) -> bool:
        """J-Link crashed two times when it read the list. A third crash helps nobody."""
        return any(
            row.get("reason") == core.READ_FAILED and row["exitStatus"]
            for row in self._report["jlink"].get("sessionRetries", ()))

    # ── the decision ────────────────────────────────────────────────────────

    def _decide(
        self, region: AtocRegion, table: AtocTable, images: Sequence[Image],
    ) -> AtocDecision:
        from tan.commands.flash_sector_guard import size_measured

        package = next((data for name, _address, data in images if name == "atoc"), b"")
        new = parse_package(package, region)
        self.new_names = tuple(e.name for e in new.entries)
        said = self._map()
        report = said or AtocReport(
            tuple((e.name, hex(e.object_address)) for e in new.entries), new.package_size)
        decision = decide(
            table, new,
            [PlannedWrite(address, len(data), hashlib.sha256(data).hexdigest())
             for _name, address, data in images],
            report, region, self._slots, new_package=package,
            sector_size_measured=size_measured(self._ctx))
        return decision if said else core.without_map(decision)

    def _map(self) -> AtocReport | None:
        """What the signing tool wrote about the new package: the file that the manifest names, else
        the one beside the package. tan signs in a folder of its own, which has it."""
        path, named = self._package, fa_str(self._args, "atoc_map")
        path = resolve_artefact_path(
            named, self._ctx.build_root, self._ctx.sdk_root, os.path.isfile) if named else (
            os.path.join(os.path.dirname(path), _MAP))
        try:
            return core.last_report(Path(path).read_text(encoding="latin-1"))
        except OSError:
            return None

    @property
    def _package(self) -> str:
        """The file of the boot package, from the `loadbin` of the plan."""
        return next(
            (w["path"] for w in self._report["plan"]["writes"] if w["name"] == "atoc"), "")

    def _unnamed(
        self, decision: AtocDecision, data: Mapping[int, bytes], edges: Mapping[int, bytes],
    ) -> AtocDecision:
        """Drop the question when all of `decision.unnamed` is blank. The session that shows this
        also reads the last sector of the list again: with other data there, its zeros prove
        nothing."""
        have: Sectors = {**edges, **data}
        missing = [base for base in core.sectors_in(decision.unnamed) if base not in have]
        if core.in_use(decision.unnamed, have):
            return decision
        if missing:
            last = max(data)
            more, why = self._read([*missing, last])
            if why is not None or more[last] != data[last]:
                return decision
            have.update(more)
        return decision if core.in_use(decision.unnamed, have) else core.unnamed_is_blank(decision)

    # ── one session ─────────────────────────────────────────────────────────

    def _read(self, sectors: Collection[int]) -> tuple[Sectors, str | None]:
        """`({address: data}, None)`, or `({}, why)`. One session on the connection of the write that
        halts the core and writes nothing. A failed halt is not tried again: the write session
        proves its own."""
        guard, ctx, plan = self._guard, self._ctx, self._plan
        if ctx.stopped_by or ctx.ctrl_c_in:
            return {}, "the run was told to end"
        if self._second:
            return {}, "tan did not read all of it again right before the write"
        reads = [
            (address, size, os.path.join(self._folder, f"list-{address:08X}-{size:X}.bin"))
            for address, size in core.ranges_of(sectors)]
        script, total = write_guard.halted_script(plan, reads), sum(size for _a, size, _p in reads)
        found = _SPEED.search(script)
        speed = int(found[1]) if found else 1000
        if (seconds := core.read_seconds(total, speed)) > self._left:
            return {}, core.too_long(total, speed)
        self._left -= seconds
        self._sessions += 1
        block = self._report["jlink"]
        outcome = read_session.execute(
            plan, script, read_session.BOOT_LIST, ctx, guard.probe, guard.jlink_exe, guard.entry_id,
            block, files=[path for _a, _s, path in reads], timeout_s=dump_timeout_s(
                total, speed, fc._PREFLIGHT_TIMEOUT_S))
        if guard.probe is not None and guard.probe.tripped:
            raise Refused(None, guard.probe.tripped)
        log = fc._save_session_log(ctx, guard.entry_id, "boot-list", script, outcome)
        block.setdefault("bootListReads", []).append({
            "ranges": [{"address": f"0x{a:08X}", "size": size} for a, size, _p in reads],
            "transcript": log.get("transcriptPath")})
        if not write_guard.ended(outcome, ctx, guard.entry_id):
            raise Refused(None, messages.check_unfinished(
                messages.FLOW_D, read_session.BOOT_LIST, log.get("transcriptPath"), halts=True))
        text = f"{outcome.stdout}\n{outcome.stderr}"
        _refuse_another_chip(outcome, block, ctx, guard.entry_id)
        if read_session.crashed(outcome):
            return {}, "J-Link crashed two times"
        if halt_proof(text, 2)[1] is not None:
            return {}, "the core was not proven to be halted"
        out: Sectors = {}
        for address, size, path in reads:
            data = Path(path).read_bytes() if os.path.isfile(path) else b""
            if len(data) != size or not outcome.success:
                return {}, "J-Link did not read all of it"
            out.update({
                address + at: data[at : at + SECTOR_BYTES] for at in range(0, size, SECTOR_BYTES)})
        return out, None
