# SPDX-License-Identifier: Apache-2.0
"""What tan does with the M55 that a write does not halt (tan-cli#1825). Pure: only the decisions.

`before_hold` and `after_hold` are for the time before the write, `after_check` for the READ directly before
tan saves the record, and `at_end` for the end of the entry."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from tan.core import dhcsr
from tan.core import other_core_board as board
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


def starts_it(core: str, listed: Iterable[str | None] | None) -> bool | None:
    """Does the boot list of the board start a program on `core`? `listed`: the cores of the programs that it
    starts. `None`: tan has not read a good list."""
    return None if listed is None else core in {(name or "").lower() for name in listed}


# ── the end of the entry ────────────────────────────────────────────────────


class Write(StrEnum):
    #: no write session, or it is shown that it wrote nothing
    NOTHING = "nothing"
    GOOD = "good"
    #: it failed, or nobody knows
    UNSURE = "unsure"


class Reset(StrEnum):
    #: the write session has none
    NONE = "none"
    SEEN = "seen"
    #: sent, but nothing shows that it came
    UNSEEN = "unseen"


class End(StrEnum):
    #: the reset has started the core
    BY_RESET = "by-reset"
    #: tan lets it go on
    RELEASE = "release"
    STAYS = "stays"
    #: no session: it may be halted
    UNKNOWN = "unknown"


class Why(StrEnum):
    """`jlink.otherCore.reason` when the core stays halted, or may."""

    WRITE_NOT_GOOD = "write-not-good"
    EARLIER_WRITE = "earlier-write-open"
    HALTED_BEFORE = "halted-before-tan"
    RUNS_FROM_WRITE = "runs-from-the-write"
    PLACE_NOT_KNOWN = "program-place-not-known"
    RESET_NOT_SEEN = "reset-not-seen"
    NO_SESSION = "no-session-possible"
    RELEASE_FAILED = "release-failed"


@dataclass(frozen=True)
class Facts:
    """At the end of an entry in which tan sent HOLD."""

    write: Write
    reset: Reset = Reset.NONE
    #: J-Link has ended, and the board and the probe are still the same
    reachable: bool = True
    #: the core was halted before the first HOLD
    halted_before: bool = False
    #: an earlier tan has halted it (its note is there)
    by_tan: bool = False
    #: an earlier write of this board did not end well
    earlier_open: bool = False
    #: the program of the core lies in the written sectors. `None`: tan does not know
    runs_from_write: bool | None = None


def at_end(facts: Facts) -> tuple[End, Why | None]:
    if facts.write is not Write.NOTHING and facts.reset is Reset.SEEN and board.PIN_RESET_FREES:
        return End.BY_RESET, None
    if facts.write is Write.UNSURE:
        return End.STAYS, Why.WRITE_NOT_GOOD
    if not facts.reachable:
        return End.UNKNOWN, Why.NO_SESSION
    if facts.write is Write.GOOD and facts.reset is not Reset.NONE:
        return End.UNKNOWN, Why.RESET_NOT_SEEN
    if facts.halted_before and not facts.by_tan:
        return End.STAYS, Why.HALTED_BEFORE
    if facts.halted_before and facts.earlier_open:
        # An earlier tan had left it halted because of a write that is still not repaired.
        return End.STAYS, Why.EARLIER_WRITE
    if facts.write is Write.NOTHING:
        return End.RELEASE, None
    if facts.runs_from_write is None:
        return End.STAYS, Why.PLACE_NOT_KNOWN
    return (End.STAYS, Why.RUNS_FROM_WRITE) if facts.runs_from_write else (End.RELEASE, None)


#: Then a restart is no danger for the board, and the messages may name `tan reset`.
RESET_IS_SAFE = frozenset({Why.RUNS_FROM_WRITE, Why.PLACE_NOT_KNOWN, Why.RESET_NOT_SEEN})
