# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when an MRAM write did not succeed (tan-cli#1712). Pure.

Three rules: never advise a reset or a power cycle while the board may hold a partly written
image, never advise a second write before tan knows what the first one did, and always end with
a step that is still open to the user."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tan.core.flow_d_halt import RESET_NOT_PLANNED, RESET_NOT_SENT, RESET_SENT, RESET_UNKNOWN
from tan.core.probe_plan import CORES

KEEP_POWER = "Do not reset the board or switch it off."
NOTHING_WRITTEN = "Nothing was written in this run."
#: J-Link may still be connected: no reset, no power cycle and no second session.
WAIT_FOR_JLINK = (
    "Do not reset the board or switch it off, and do not start another flash until J-Link has "
    "ended."
)
#: The final `r` of a good write: every recorded session on the E1M-AEN803 prints
#: `****** Error: Failed to halt CPU.` there and exits with 0.
RESET_NOT_SEEN = (
    "J-Link sent the pin reset but could not reach the core afterwards; this is usual on this "
    "module"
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


def ask_the_board(core: str, transcript: str | None) -> str:
    """The step for a board that may not answer. `tan probe identify` without `--attach` reads
    only the debug port, which also answers when the core does not."""
    name = core if core in CORES else "|".join(CORES)
    return (
        f"`tan probe identify --attach --core {name}` to see whether the core answers; if it "
        "does not, J-Link may pulse the reset while it tries. If the board still does not "
        "answer, keep it switched on and contact Alp Lab support with "
        + (f"the transcript {transcript}" if transcript else "the output of this run"))


def halt_help(core: str, transcript: str | None) -> str:
    """The possible causes and the next step after a halt that was not proven and wrote
    nothing."""
    return (
        "Possible causes: the program sleeps and closes debug access, or the core is held in "
        "reset or was never started. If every earlier flash of this board ended without an "
        "error, run `tan reset` or power-cycle the board, then run the same command again as "
        "soon as the program starts. If an earlier flash may have been interrupted, do not reset "
        "the board or switch it off: it may not start again. In that case, and if the restart "
        f"does not help, run {ask_the_board(core, transcript)}"
    )


def no_reset_note(good: bool) -> str:
    """`jlink.resetNote` of a `--no-reset` run. The advice only fits a complete write."""
    note = "--no-reset: no reset command was sent. J-Link's exit may still resume the core"
    if not good:
        return f"{note}; the board is not held in reset."
    return (
        f"{note}, in the previous program and over the rewritten MRAM; the board is not held in "
        "reset. Reset or power-cycle when ready."
    )


def halt_refused(why: str, may_run: bool, core: str, transcript: str | None) -> str:
    """The halt check gave no proof, so tan did not start the write session."""
    head = f"{why}. {NOTHING_WRITTEN}"
    if not may_run:
        return f"{head} {halt_help(core, transcript)}"
    return (
        f"{head} J-Link may still be running and may hold the core. {WAIT_FOR_JLINK} After that, "
        f"run {ask_the_board(core, transcript)}"
    )


def nothing_written(halt_failed: bool, core: str, transcript: str | None) -> str:
    return f"{NOTHING_WRITTEN} {halt_help(core, transcript)}" if halt_failed else NOTHING_WRITTEN


def still_writing(timed_out: bool, core: str, transcript: str | None) -> str:
    why = "" if timed_out else (
        "J-Link's output has no end, so tan cannot see whether J-Link has ended. ")
    return (
        f"It is unknown what was written. {why}J-Link may still be writing. {WAIT_FOR_JLINK} "
        f"After that, run {ask_the_board(core, transcript)}"
    )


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
        f"In a new J-Link session, tan read other data at {', '.join(differ)}{good}; the board "
        "may not hold the new image. It may hold neither the old nor the new program "
        f"completely. {KEEP_POWER} {_RESET[reset]} Next step: {words.again} writes it again."
    )


def data_unknown(
    reason: str, reset: str, may_run: bool, core: str, transcript: str | None
) -> str:
    keep = f"J-Link may still be running. {WAIT_FOR_JLINK}" if may_run else KEEP_POWER
    return (
        f"It is unknown what was written: tan could not read the written ranges back ({reason}). "
        "The board may hold neither the old nor the new program completely. "
        f"{keep} {_RESET[reset]} Next step: do not flash again before the board answers. Run "
        f"{ask_the_board(core, transcript)}"
    )


def not_started(entry_id: str, running_for: str) -> str:
    """An entry after one that left a J-Link behind."""
    return (
        f"{entry_id}: not started, nothing was written for it: J-Link may still be running for "
        f"{running_for}. Flash it after J-Link has ended."
    )
