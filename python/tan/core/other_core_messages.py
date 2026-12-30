# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says about the M55 that it holds during a write (tan-cli#1825). Pure.

A core that does not answer is never called "not running": it can sleep, and start later."""
from __future__ import annotations

from tan.core.core_proof import NAMES
from tan.core.other_core_board import Port
from tan.core.other_core_plan import RESET_IS_SAFE, Why

_CAN_RESTART = "A program on it can run or start during the write, and restart the chip in the middle of it."
_KEEP = "Keep the board switched on and do not reset it"
_AGAIN = "run the same command again"
RESET = "`tan reset` starts it again."


def _name(core: str) -> str:
    return NAMES.get(core, core)


def not_stopped(nothing: str, core: str, why: str, tries: int) -> str:
    """The refusal. `nothing`: that this entry wrote nothing. `tries`: how often tan sent the halt."""
    tried = f" in {tries} tries" if tries > 1 else ""
    return (
        f"{nothing}: tan could not prove that the {_name(core)} is halted{tried} ({why}). {_CAN_RESTART} "
        f"Stop the program on the {_name(core)}, or {_AGAIN}.")


def went_on(core: str, why: str) -> str:
    """The same while an earlier write of this board is open: a refusal would block the repair."""
    return (
        f"tan could not prove that the {_name(core)} was halted during the write ({why}). {_CAN_RESTART} tan "
        "wrote all the same, because an earlier flash of this board did not end well. If this flash fails, "
        f"keep the board switched on and {_AGAIN}.")


def not_held(core: str, found: Port, listed: bool | None) -> str:
    """The warning after a write without the hold. `listed`: the boot list starts a program on the core."""
    seen = ("no core answered at the debug port of" if found is Port.SILENT else
            "something else answered at the debug port of")
    why = ("The boot list of the board starts a program on that core." if listed else
           "tan has not read whether the boot list of the board starts a program on that core.")
    return (
        f"tan did not hold the {_name(core)} during the write, because {seen} the {_name(core)}. {why} "
        f"{_CAN_RESTART} If the flash failed, keep the board switched on and {_AGAIN}.")


def not_held_line(core: str) -> str:
    """The same as one line of text, when the boot list starts no program on the core."""
    return (f"No core answered at the debug port of the {_name(core)}, so tan did not hold it. The boot list of "
            "the board starts no program on it.")


_LEFT = {
    Why.WRITE_NOT_GOOD: (
        "stays halted, because the write is not proven good and its program could restart the chip"),
    Why.EARLIER_WRITE: (
        "stays halted, because an earlier flash of this board did not end well and its program could restart "
        "the chip"),
    Why.HALTED_BEFORE: "was halted before tan came, so tan leaves it halted",
    Why.RUNS_FROM_WRITE: (
        "stays halted, because its program lies in the flash memory that this write changed"),
    Why.PLACE_NOT_KNOWN: (
        "stays halted, because tan does not know whether its program lies in the flash memory that this write "
        "changed"),
    Why.RESET_NOT_SEEN: "may still be halted: tan held it during the write, and did not see the reset after it",
    Why.NO_SESSION: "may still be halted: tan held it, and could not start another J-Link session to let it go on",
    Why.RELEASE_FAILED: "may still be halted: tan held it, and could not prove that it goes on",
}


def left_halted(core: str, why: Why, earlier_open: bool, wrote_nothing: bool = False) -> str:
    """The warning at the end. No word about a reset while the board can hold half of a program."""
    said = f"The {_name(core)} {_LEFT[why]}."
    if why is Why.HALTED_BEFORE:
        return said
    if why in (Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE) or earlier_open:
        return f"{said} {_KEEP}; {_AGAIN}."
    safe = why in RESET_IS_SAFE or wrote_nothing
    return f"{said} {RESET}" if safe else said


def held_by_earlier(core: str, at: str, may_be_open: str) -> str:
    """For the next command with this probe. `may_be_open`: the sentence about an earlier flash, or empty."""
    said = (f"An earlier tan halted the {_name(core)} of the board on this probe ({at}) and did not let it go on. "
            "It stays halted until the board restarts.")
    return f"{said}{may_be_open}" if may_be_open else f"{said} {RESET}"


def stopped_while_held(core: str, safe: bool) -> str:
    """Behind the text of a signal that ended tan. `safe`: no write can be half done."""
    said = f" The {_name(core)} may still be halted by tan."
    return f"{said} {RESET}" if safe else said
