# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when an MRAM write did not succeed (tan-cli#1712). Pure.

Never advise a reset, a power cycle or a second write while the board may hold an incomplete
program, and always end with a step that is still open to the user. The details (DHCSR, J-Link's
last lines, the reset at the end) are in the JSON output and in `docs/setools.md`."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tan.core.probe_plan import CORES

NO_JLINK_RUNS = "no JLinkExe or JLink.exe runs on the PC with the probe"
#: The final `r` of a good write: every recorded session on the E1M-AEN803 prints
#: `****** Error: Failed to halt CPU.` there and exits with 0.
RESET_NOT_SEEN = (
    "J-Link sent the pin reset but could not reach the core afterwards; this is usual on this "
    "module"
)

#: Follows `flash_plan.COMPARED` in the message of a good write without a read-back.
CHECK_THE_CHIP = "; use `--readback` to check the chip itself"

#: Why no further entry starts: J-Link may still run after an entry, or after the check that
#: follows a good write, or the board may hold an incomplete program, or the core did not halt.
STOP_JLINK, STOP_CHECK, STOP_INCOMPLETE, STOP_NO_HALT = "j-link", "check", "incomplete", "no-halt"


@dataclass(frozen=True)
class Wording:
    """What differs between Flow D and `--raw`: the next step when the data is complete."""

    start: str


FLOW_D = Wording("run `tan reset` to start the new program; no second flash is needed")
RAW = Wording(
    "power-cycle the board so that the Secure Enclave boots the restored contents; no second "
    "write is needed")


def _identify(core: str) -> str:
    """`tan probe identify` without `--attach` reads only the debug port, which also answers
    when the core does not."""
    name = core if core in CORES else "|".join(CORES)
    return (
        f"run `tan probe identify --attach --core {name}` (J-Link may reset the board if the core "
        "does not answer)")


def _support(transcript: str | None) -> str:
    return f"No answer: contact Alp Lab support with {transcript or 'the output of this run'}."


def _wait(core: str, transcript: str | None, board: str = "it") -> str:
    return (
        f"Keep {board} switched on, do not reset it and do not flash until {NO_JLINK_RUNS}. "
        f"Then {_identify(core)}; if it answers, run the same command again. "
        f"{_support(transcript)}")


def no_reset_note(good: bool) -> str:
    """`jlink.resetNote` of a `--no-reset` run. The advice only fits a complete write."""
    note = "--no-reset: no reset command was sent. J-Link's exit may still resume the core"
    if not good:
        return f"{note}; the board is not held in reset."
    return (
        f"{note}, in the previous program and over the rewritten MRAM; the board is not held in "
        "reset. Reset or power-cycle when ready."
    )


def halt_refused(core: str, transcript: str | None, what: str = "The core did not halt") -> str:
    return (
        f"{what}, so tan wrote nothing in this run. If every earlier flash ended without an error, "
        "run `tan reset` and then the same command again at once. If not, or if that does not "
        f"help, keep the board switched on, do not reset it, and {_identify(core)}. "
        f"{_support(transcript)}")


def check_unfinished(check: str, core: str, transcript: str | None) -> str:
    """A check before the write whose J-Link may still run."""
    return (
        f"The {check} did not finish, so tan wrote nothing in this run. J-Link may still be "
        f"running and may hold the core. {_wait(core, transcript, 'the board')}")


def jlink_not_started(tail: str) -> str:
    return (
        f"J-Link did not start ({tail}), so tan wrote nothing in this run. Correct that and run "
        "the same command again.")


def nothing_written(transcript: str | None) -> str:
    """The write session failed for another reason than the halt, before any `loadbin`."""
    return (
        "The write failed before J-Link sent any data, so tan wrote nothing in this run. Run the "
        "same command again. If it fails again, contact Alp Lab support with "
        f"{transcript or 'the output of this run'}.")


def still_writing(core: str, transcript: str | None) -> str:
    return (
        "J-Link may still be writing, so the board may hold an incomplete program. "
        f"{_wait(core, transcript)}")


def data_is_there(words: Wording) -> str:
    return (
        "The write failed, but tan read the board and it holds all the new data. Next step: "
        f"{words.start}.")


def data_differs(differ: Sequence[str]) -> str:
    return (
        f"The write failed and tan read other data at {', '.join(differ)}, so the board may hold "
        "an incomplete program. Keep it switched on, do not reset it, and run the same command "
        "again.")


def data_unknown(may_run: bool, core: str, transcript: str | None) -> str:
    head = "The write failed and tan could not read the board, so it may hold an incomplete program."
    if may_run:
        return f"{head} J-Link may still be running. {_wait(core, transcript)}"
    step = _identify(core)
    return (
        f"{head} Keep it switched on and do not reset it. {step[0].upper()}{step[1:]}; if it "
        f"answers, run the same command again. {_support(transcript)}")


def readback_unfinished() -> str:
    """After a good write."""
    return (
        "The write was good; only the read-back did not finish. J-Link may still be running: do "
        f"not start another flash until {NO_JLINK_RUNS}.")


def not_started(entry_id: str, after: str, why: str) -> str:
    """An entry after one that stopped the run."""
    head = f"{entry_id}: not started, nothing was written for it, because "
    if why == STOP_CHECK:
        return (
            f"{head}J-Link may still be running after the check of {after}. The write of {after} "
            f"was good. When {NO_JLINK_RUNS}, flash only the entries that were not started.")
    what = {
        STOP_INCOMPLETE: "the board may hold an incomplete program after",
        STOP_NO_HALT: "the core was not proven to halt for",
    }.get(why, "J-Link may still be running after")
    return f"{head}{what} {after}. First do what the message for {after} says."
