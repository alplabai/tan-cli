# SPDX-License-Identifier: Apache-2.0
"""What tan does with the M55 that a write does not halt (tan-cli#1825). Pure: only the decisions.

`before_hold` and `after_hold` are for the time before the write, `after_check` for the READ directly before
tan saves the record, and `at_end` for the end of the entry."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from tan.core import dhcsr
from tan.core import other_core_board as board
from tan.core.atoc_table import FLAG_BOOT, FLAG_DEFERRED, OK, AtocTable
from tan.core.core_proof import CORES
from tan.core.other_core import Result, State


class Next(StrEnum):
    #: send HOLD
    HOLD = "hold"
    #: write with the core as it is
    GO_ON = "go-on"
    REFUSE = "refuse"
    #: the READs and HOLD once more
    AGAIN = "again"


class Held(StrEnum):
    """`jlink.otherCore.state`: the core during the write."""

    HELD = "held"
    #: tan did not hold it. It can run, or start: never "not running"
    NOT_HELD = "not-held"
    #: tan tried, and the core did not halt
    NOT_STOPPED = "not-stopped"
    #: tan knows no debug port of it on this chip
    NOT_KNOWN = "not-known"


def before_hold(look: Result, holds: int) -> Next:
    """`look`: `other_core.settle`. `holds`: the HOLDs before. After one, only a halted core is good."""
    if look.state is State.PROVEN:
        return Next.HOLD
    return Next.GO_ON if holds == 0 and look.found in board.GOES_ON else Next.REFUSE


def after_hold(result: Result, holds: int) -> Next:
    """`result`: of HOLD number `holds`. `GO_ON`: to the halt check. It proves nothing yet: `after_check`."""
    if result.state is State.HALT_TAKEN:
        return Next.GO_ON
    most = board.HOLDS_AFTER_RESET if result.was_reset else board.HOLDS
    return Next.AGAIN if holds < most else Next.REFUSE


def after_check(result: Result) -> Next:
    """`result`: `other_core.judge_held`. No try follows: what tan has read of the chip came before it."""
    return Next.GO_ON if result.state is State.HELD else Next.REFUSE


def was_halted(look: Result) -> bool:
    """The core was halted before the first HOLD."""
    return bool(look.dhcsr and look.dhcsr & dhcsr.S_HALT)


def is_held(jlink: Mapping[str, Any]) -> bool:
    """tan held the core during the write. `jlink`: of the entry."""
    return (jlink.get("otherCore") or {}).get("state") == Held.HELD


def probe_core(jlink: Mapping[str, Any]) -> str:
    """The `--core` for each `tan probe` command that tan names after a write: the core that writes, because a
    session on the other one can let it go on. Empty where tan knows no debug port of the other core."""
    core = (jlink.get("otherCore") or {}).get("core")
    return f" --core {writes_with(core)}" if core else ""


def writes_with(core: str) -> str:
    """The M55 that is not `core`."""
    return next(name for name in CORES if name != core)


def starts_it(core: str, listed: Iterable[str | None] | None) -> bool | None:
    """Does the boot list of the board start a program on `core`? `listed`: the cores of the programs that it
    starts. `None`: tan has not read a good list."""
    return None if listed is None else core in {(name or "").lower() for name in listed}


def started(table: AtocTable | None) -> list[str | None] | None:
    """The cores of the programs that this boot list starts. `None`: it is no good list, or was not read."""
    return None if table is None or table.state != OK else [
        entry.core for entry in table.entries if entry.flags & FLAG_BOOT]


def starts_nothing(core: str, table: AtocTable | None) -> bool:
    """A good list, and it starts no program on `core`, neither at once nor later (`FLAG_DEFERRED`)."""
    return table is not None and table.state == OK and not any(
        (entry.core or "").lower() == core and entry.flags & (FLAG_BOOT | FLAG_DEFERRED)
        for entry in table.entries)


# ── the end of the entry ────────────────────────────────────────────────────


class Write(StrEnum):
    #: no write session, or it is shown that it wrote nothing
    NOTHING = "nothing"
    GOOD = "good"
    #: it failed, or nobody knows
    UNSURE = "unsure"


class End(StrEnum):
    #: the reset was sent: one READ of the port, and then `at_end` once more with its answer
    LOOK = "look"
    #: that READ shows that the core runs
    RUNS = "runs"
    #: tan lets it go on
    RELEASE = "release"
    STAYS = "stays"
    #: nothing answers, and the new boot list starts no program on the core: not known, but as it should be
    SILENT = "silent"
    #: it may be halted, or run its old program
    UNKNOWN = "unknown"


class Why(StrEnum):
    """`jlink.otherCore.reason` when the core stays halted, or may."""

    WRITE_NOT_GOOD = "write-not-good"
    EARLIER_WRITE = "earlier-write-open"
    HALTED_BEFORE = "halted-before-tan"
    #: the same, and the note of an earlier command says that tan did it. This one wrote nothing.
    BY_EARLIER_TAN = "halted-by-earlier-tan"
    NO_RESET = "no-reset"
    RESET_NOT_SEEN = "reset-not-seen"
    #: it is not halted, but nothing shows that it was reset after the write
    RUNS_UNRESET = "runs-without-a-reset"
    ANOTHER_CHIP = "another-chip"
    NO_SESSION = "no-session-possible"
    RELEASE_FAILED = "release-failed"


@dataclass(frozen=True)
class Facts:
    """At the end of an entry in which tan sent HOLD."""

    write: Write
    #: after the write. That does not show that it started this core.
    reset_sent: bool = False
    #: J-Link has ended, and the board and the probe are still the same
    reachable: bool = True
    #: the core was halted before the first HOLD
    halted_before: bool = False
    #: an earlier tan has halted it (its note is there)
    by_tan: bool = False
    #: the same, but a reset of the board was sent since then, so a debugger can have halted it, too. It counts only
    #: when the core has the mark of the reset after a good write: then it is still halted since before that
    by_tan_once: bool = False
    #: an earlier write of this board did not end well
    earlier_open: bool = False
    #: the board may have restarted on its own since the core was last proven to be halted, or still can,
    #: because J-Link was stopped, crashed, or may still run. Or a session without a core name can have let it go on
    restarted: bool = False
    #: the boot list that this entry wrote starts no program on the core
    starts_nothing: bool = False

    @property
    def may_be_silent(self) -> bool:
        """After a good write with its reset, no answer of the core is what tan expects."""
        return (self.write is Write.GOOD and self.reset_sent and self.starts_nothing and not self.earlier_open)


#: `jlink.otherCore.reason` when J-Link connected under reset in the write session. That came after the proof
#: that the core is halted, so the core can have run while J-Link wrote.
RESET_IN_WRITE = "reset-in-the-write-session"


#: The same when J-Link halts the core that tan holds, so it does not halt the one that the device names.
JLINK_HALTS_IT = "jlink-halts-this-core"
#: The same when the flash device names no core: J-Link then looks for one again in each session, and no output
#: of a write session was ever seen to name the one that it took.
CORE_NOT_KNOWN = "core-of-the-write-not-known"


def at_end(facts: Facts, now: State | None = None, was_reset: bool = False) -> tuple[End, Why | None]:
    """After a write with a reset, only the port says whether the core runs, not that the reset was sent.
    `now`: `other_core.judge_end` of that READ, or `NOT_PROVEN` when there was none. `was_reset`: it showed the
    mark of a reset. Without that mark the core still stands in the middle of its old program, or runs it, and
    the flash under it has changed: tan must not release it. `STAYS` only when nothing can have started the
    core again."""
    good = facts.write is Write.GOOD
    if facts.write is not Write.NOTHING and facts.reset_sent and now is not State.HELD:
        if now is State.FREE and was_reset:
            return End.RUNS, None
        if now is State.FREE and good:
            return End.UNKNOWN, Why.RUNS_UNRESET
        if now is State.NO_ANSWER and facts.may_be_silent:
            return End.SILENT, None
        if now is None and facts.reachable:
            return End.LOOK, None
        return End.UNKNOWN, Why.RESET_NOT_SEEN if good else Why.WRITE_NOT_GOOD
    if facts.by_tan_once and good and now is State.HELD and was_reset:
        facts = replace(facts, by_tan=True)
    end, why = _of_a_halted_core(facts)
    if end is End.RELEASE and good and not was_reset:
        return End.STAYS, Why.RESET_NOT_SEEN
    return End.UNKNOWN if end is End.STAYS and facts.restarted and now is None else end, why


def _of_a_halted_core(facts: Facts) -> tuple[End, Why | None]:
    """When nothing was written, tan lets the core go on only if this command has halted it: an earlier one can
    have changed the flash under its program (`--no-reset`). After a good write tan does it when the reset should
    have started the core. Without a reset it stays halted: tan cannot prove that its program uses nothing of
    what changed, also when no program in the boot list lies there, and a restart by it would undo what
    `--no-reset` asks for."""
    if facts.write is Write.UNSURE:
        return End.STAYS, Why.WRITE_NOT_GOOD
    if facts.halted_before and not facts.by_tan:
        return End.STAYS, Why.HALTED_BEFORE
    if facts.halted_before and facts.earlier_open:
        # An earlier tan had left it halted because of a write that is still not repaired.
        return End.STAYS, Why.EARLIER_WRITE
    if facts.halted_before and facts.write is Write.NOTHING:
        return End.STAYS, Why.BY_EARLIER_TAN
    if facts.write is Write.GOOD and not facts.reset_sent:
        return End.STAYS, Why.NO_RESET
    return (End.RELEASE, None) if facts.reachable else (End.UNKNOWN, Why.NO_SESSION)


#: Then a restart is no danger for the board, and the messages may name `tan reset`. tan sends a RELEASE only
#: when nothing was written or the write was good.
RESET_IS_SAFE = frozenset({
    Why.BY_EARLIER_TAN, Why.NO_RESET, Why.RESET_NOT_SEEN, Why.RUNS_UNRESET, Why.RELEASE_FAILED})
#: These become `ANOTHER_CHIP` when another chip has answered: a restart would be of that board.
OF_THIS_BOARD = RESET_IS_SAFE | {Why.NO_SESSION, Why.HALTED_BEFORE}
