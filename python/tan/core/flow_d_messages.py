# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when an MRAM write did not succeed (tan-cli#1712). Pure.

Two rules: never advise a reset or a power cycle while the board may hold a partly written
image, and never advise a second write before tan knows what the first one did."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tan.core.flow_d_halt import RESET_NOT_PLANNED, RESET_NOT_SENT, RESET_SENT, RESET_UNKNOWN

KEEP_POWER = "Do not reset the board or switch it off."
NOTHING_WRITTEN = "Nothing was written in this run."
#: The possible causes and the next step after a halt that was not proven and wrote nothing.
HALT_HELP = (
    "Possible causes: the program sleeps and closes debug access, or the core is held in reset "
    "or was never started. If every earlier flash of this board ended without an error, run "
    "`tan reset` or power-cycle the board, then run the same command again as soon as the "
    "program starts. If an earlier flash may have been interrupted, do not reset the board or "
    "switch it off: it may not start again. Run `tan probe identify` first."
)
STILL_WRITING = (
    "J-Link may still be writing. Do not reset the board or switch it off, and do not start "
    "another flash until J-Link has ended."
)

_RESET = {
    RESET_SENT: "The reset at the end was already sent.",
    RESET_NOT_SENT: "The reset at the end was not sent.",
    RESET_UNKNOWN: "It is unknown whether the reset at the end was sent.",
    RESET_NOT_PLANNED: "No reset command is part of this run.",
}


@dataclass(frozen=True)
class Wording:
    """What differs between Flow D and `--raw`."""

    #: The command that writes the same data again.
    again: str
    #: The next step when the board already holds all the data.
    start: str


FLOW_D = Wording(
    "`tan flash`", "run `tan reset` to start the new program; the image needs no second flash")
RAW = Wording(
    "the same `tan flash --raw` command",
    "power-cycle the board so that the Secure Enclave boots the restored contents; the data "
    "needs no second write")


def record_preflight_halt(report: dict[str, Any], facts: dict[str, Any]) -> None:
    """Put the DPIDR preflight's halt check, if it got that far, into the envelope."""
    if "halt" not in facts:
        return
    block = report.setdefault("jlink", {})
    block["haltCheck"] = {**facts["halt"], "session": "preflight"}
    if not facts["halt"]["halted"]:
        block["haltBeforeWrite"] = {**facts["halt"], "written": "nothing"}


def no_reset_note(good: bool) -> str:
    """`jlink.resetNote` of a `--no-reset` run. The advice only fits a complete write."""
    note = "--no-reset: no reset command was sent. J-Link's exit may still resume the core"
    if not good:
        return f"{note}; the board is not held in reset."
    return (
        f"{note}, in the previous program and over the rewritten MRAM; the board is not held in "
        "reset. Reset or power-cycle when ready."
    )


def halt_refused(why: str) -> str:
    """The halt was not proven before the write session, so tan did not start it."""
    return f"{why}. {NOTHING_WRITTEN} {HALT_HELP}"


def nothing_written(halt_failed: bool) -> str:
    return f"{NOTHING_WRITTEN} {HALT_HELP}" if halt_failed else NOTHING_WRITTEN


def still_writing() -> str:
    return f"It is unknown what was written. {STILL_WRITING}"


def data_is_there(reset: str, words: Wording) -> str:
    return (
        "The data is on the board: a new J-Link session read every written range, and all of "
        f"them equal the image. Only the write session failed. {_RESET[reset]} "
        f"Next step: {words.start}."
    )


def data_differs(
    differ: Sequence[str], equal: Sequence[str], reset: str, words: Wording
) -> str:
    good = f" ({', '.join(equal)}: equal to the image)" if equal else ""
    return (
        f"The board does not hold the new image: a new J-Link session read other data at "
        f"{', '.join(differ)}{good}. The board may hold neither the old nor the new program "
        f"completely. {KEEP_POWER} {_RESET[reset]} Next step: {words.again} writes it again."
    )


def data_unknown(reason: str, reset: str) -> str:
    return (
        f"It is unknown what was written: tan could not read the written ranges back ({reason}). "
        "The board may hold neither the old nor the new program completely. "
        f"{KEEP_POWER} {_RESET[reset]} Next step: run `tan probe identify`; do not flash again "
        "before the board answers."
    )
