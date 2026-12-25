# SPDX-License-Identifier: Apache-2.0
"""The one question of a Flow D write about the programs that the board starts (tan-cli#1712).

It comes after the signing and the read of the boot list, and before tan saves the record of the old
data, so a "no" leaves nothing behind. `tan.core.atoc_decision` says whether there is one:

* `nothing-lost`: no question.
* `--atoc-unqueryable`, or `flash_args.atoc_unqueryable: true`: it is answered with yes. The list was
  read all the same, and tan names the lost programs (`delisted`).
* A terminal: the user types it. Only "yes" counts.
* Everything else stops the run with `flash.atoc-replacement-unacknowledged`.

A typed answer counts for the list that tan had read, and for one flash. The user can take two minutes
for it. So tan then checks the chip ID again, and reads the list and the old data once more. When the
list is another one there or in the second round of the write, tan stops and does not ask again.

Only for a chip whose sector size and halted reads were measured (`has_question`). The others keep the
flag as a condition of every write."""
from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from tan.commands import flash_options
from tan.commands.flash_old_records import Refused
from tan.core import boot_list_question as words, flow_d_confirm
from tan.core import flow_d_messages as messages
from tan.core.atoc_decision import NOTHING_LOST
from tan.core.flash_plan import (
    ATOC_REPLACEMENT_PREVIEW_NOTE, FlashPlan, atoc_replacement_acknowledged,
)
from tan.core.jlink_output import same_id
from tan.envelope import Issue

UNACKNOWLEDGED = "flash.atoc-replacement-unacknowledged"


def has_question(ctx: Any) -> bool:
    """Are the sector size and the halted reads measured on this chip? Both only on the Ensemble E8,
    and `size_measured` takes the chip from the manifest or the SDK metadata."""
    from tan.commands.flash_sector_guard import size_measured

    return size_measured(ctx)


def known_ids(targets: tuple[Any, ...], manifest: Any, sdk_root: str) -> tuple[Any, ...]:
    """The Flow D targets of an Ensemble E8 get its chip ID when the project has none."""
    chip = SimpleNamespace(silicon=manifest.silicon, sku=manifest.sku, sdk_root=sdk_root)
    return tuple(map(flow_d_confirm.with_known_id, targets)) if has_question(chip) else targets


def check_known_id(ctx: Any, flash_args: Any) -> None:
    """Raises `FlashPlanError` when the project of an Ensemble E8 names another chip ID."""
    if has_question(ctx):
        flow_d_confirm.refuse_another_id(flash_args)


def needs_flag(ctx: Any, flash_args: Any) -> bool:
    """The write is refused before any J-Link starts, as before the question."""
    return not has_question(ctx) and not atoc_replacement_acknowledged(
        flash_args, ctx.atoc_unqueryable)


def preview_note(ctx: Any) -> str:
    return words.PREVIEW if has_question(ctx) else ATOC_REPLACEMENT_PREVIEW_NOTE


class BootQuestion:
    """For one entry. `guard`: its `SectorGuard`. `check_chip`: the chip ID check, which returns the
    refusal or `None`."""

    def __init__(self, guard: Any, flash_args: Any, check_chip: Callable[[], str | None]) -> None:
        self._guard, self._ctx, self._check_chip = guard, guard.ctx, check_chip
        self._accepted = (
            words.FLAG if self._ctx.atoc_unqueryable
            else words.MANIFEST if atoc_replacement_acknowledged(flash_args, False) else None)
        #: The sentence that got a typed yes, and the bytes of the list that it was about.
        self._typed: tuple[str, dict[int, bytes]] | None = None

    def settle(
        self, plan: FlashPlan, old: dict[int, bytes], files: list[tuple[int, str]], folder: str,
    ) -> dict[int, bytes]:
        """After the list was judged. Returns the old data, which was read again after a typed answer.
        Raises `Refused` when the write must not start."""
        boot = self._guard.boot_list
        if not has_question(self._ctx):
            return old
        if self._typed is not None:
            self._still_counts(old)
        if boot.decision.verdict == NOTHING_LOST:
            return old
        what = words.sentence(boot.table, boot.decision, boot.new_names)
        if self._typed is not None or self._accepted is not None:
            boot.note_answer(what, words.YES, self._accepted or words.TERMINAL)
            return old
        self._ask(what)
        self._typed = what, boot.compared(old)
        return self._after_the_wait(plan, old, files, folder)

    def _ask(self, what: str) -> None:
        boot, given = self._guard.boot_list, self._ctx.old_data
        seconds, left_out = flash_options.WAIT_S, self._ctx.left_out_slices
        said, why = None, ""
        boot.note_answer(what, None, None)
        if given.terminal:
            said = given.ask(
                f"{self._guard.entry_id}: {words.ask(what, boot.decision, left_out, seconds)} ")
            boot.note_answer(
                what, None if said is None else words.YES if said == words.YES else "no",
                words.TERMINAL)
            why = words.no_answer(seconds) if said is None else words.NOT_YES
        if said != words.YES:
            raise self._stop(messages.STOP_PROGRAMS, UNACKNOWLEDGED, words.refusal(
                what, boot.decision, left_out, why))

    def _stop(self, why: str, code: str, message: str) -> Refused:
        """No later entry starts: it would write to the same board, and could ask again."""
        self._ctx.stopped_by.append((self._guard.entry_id, why))
        return Refused(code, message)

    def _after_the_wait(
        self, plan: FlashPlan, old: dict[int, bytes], files: list[tuple[int, str]], folder: str,
    ) -> dict[int, bytes]:
        from tan.commands.flash_sector_guard import CHANGED

        guard, block = self._guard, self._guard.report["jlink"]
        chip = block["haltCheck"].get("dpidr")
        # First the check that halts nothing: another board can be on the probe now.
        if (refusal := self._check_chip()) is not None:
            if not self._ctx.stopped_by and not (guard.probe is not None and guard.probe.tripped):
                self._ctx.stopped_by.append((guard.entry_id, messages.STOP_CHIP))
            raise Refused(None, refusal)
        now = guard.read_old(
            plan, None, files, guard.boot_list.extra(folder, files), known=old)
        # Without `expect_dpidr`, the check above did not run, and neither did the one in this session.
        seen = block["haltCheck"].get("dpidr")
        if chip and seen and not same_id(chip, seen):
            self._ctx.stopped_by.append((guard.entry_id, messages.STOP_CHIP))
            raise Refused(None, words.another_chip(chip, seen))
        if guard.boot_list.differs(self._typed[1], now):
            raise self._stop(messages.STOP_LIST, CHANGED, words.CHANGED)
        return now

    def _still_counts(self, old: dict[int, bytes]) -> None:
        """The second round, after a typed yes in the first one."""
        from tan.commands.flash_sector_guard import CHANGED

        boot, (what, known) = self._guard.boot_list, self._typed
        now = {at: reads[0] for at, reads in boot.reads().items()} | old
        same = all(now.get(at) == data for at, data in known.items())
        if not same or boot.decision.verdict != NOTHING_LOST and what != words.sentence(
                boot.table, boot.decision, boot.new_names):
            boot.note_answer(what, words.YES, words.TERMINAL)  # what the user said yes to
            raise self._stop(messages.STOP_LIST, CHANGED, words.CHANGED)


def delisted(entry: Any) -> list[Issue]:
    """The warning for programs that the flash took from the boot list after a yes."""
    decision = (entry.extra.get("bootList") or {}).get("decision") or {}
    if decision.get("answer") != words.YES or not (decision["lost"] or decision["overwritten"]):
        return []
    facts = entry.extra.get("jlink", {}).get("haltBeforeWrite", {})
    if entry.status != "ok" and facts.get("written", "nothing") == "nothing":
        return []
    # A failed entry may have written nothing, so its text stays the one of the question.
    said = words.since(decision["question"]) if entry.status == "ok" else decision["question"]
    return [Issue("flash.programs-delisted", "warning", f"{entry.id}: {said}")]
