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


def other_size(nothing: str, core: str, why: str) -> str:
    """The refusal when an M55 answers that does not have the DTCM size of this core."""
    return (
        f"{nothing}: a Cortex-M55 answers at the debug port of the {_name(core)}, but it is not proven to be that "
        f"core ({why}), so tan did not halt it. {_CAN_RESTART} Check that `som.sku` in board.yaml is the connected "
        "module, and that the SDK describes it correctly.")


def jlink_halts_it(nothing: str, core: str, writes: str) -> str:
    """The refusal when J-Link halts `core`, which tan holds, and not `writes`."""
    return (
        f"{nothing}: J-Link halted the {_name(core)} for the write, and not the {_name(writes)}, which the flash "
        f"device names. So nothing halts the {_name(writes)}, and a program on it could restart the chip in the "
        "middle of the write. Check that `som.sku` in board.yaml is the connected module; if it is not, correct "
        "it, then build and flash again.")


def jlink_halted_it(core: str, writes: str) -> str:
    """The same while an earlier write of this board is open."""
    return (
        f"J-Link halted the {_name(core)} for the write, and not the {_name(writes)}, which the flash device "
        f"names, so nothing halted the {_name(writes)} during the write. A program on it could restart the chip in "
        "the middle of it. tan wrote all the same, because an earlier flash of this board did not end well. If "
        f"this flash fails, keep the board switched on and {_AGAIN}.")


def core_not_known() -> str:
    """The warning after a write whose flash device names no core."""
    return (
        "tan did not hold the other Cortex-M55 during the write: the J-Link flash device names no core, and the "
        f"halt check did not show which one J-Link halts. {_CAN_RESTART} Name the device of one core in "
        f"`jlink_flash_device`. If the flash failed, keep the board switched on and {_AGAIN}.")


def no_note(core: str) -> str:
    """Before HOLD."""
    return (
        f"tan cannot save the note on this computer that it halts the {_name(core)} now. If tan is stopped during "
        "this flash, the next tan command cannot say that this core may still be halted.")


def went_on(core: str, why: str) -> str:
    """The same while an earlier write of this board is open: a refusal would block the repair."""
    return (
        f"tan could not prove that the {_name(core)} was halted during the write ({why}). {_CAN_RESTART} tan "
        "wrote all the same, because an earlier flash of this board did not end well. If this flash fails, "
        f"keep the board switched on and {_AGAIN}.")


def reset_in_write(core: str) -> str:
    """The warning after a write session in which J-Link connected under reset."""
    return (
        f"The {_name(core)} was perhaps not halted during the write: tan had halted it, but then J-Link reset the "
        f"board on its own in the write session. {_CAN_RESTART} If the flash failed, keep the board switched on "
        f"and {_AGAIN}.")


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
    Why.NO_RESET: "is halted and stays halted, because tan sent no reset after this write",
    Why.RESET_NOT_SEEN: (
        "may still be halted: tan held it during the write, and could not see that the reset after it started it"),
    Why.NO_SESSION: "may still be halted: tan held it, and could not start another J-Link session to let it go on",
    Why.RELEASE_FAILED: "may still be halted: tan held it, and could not prove that it goes on",
}


#: Their words say that the core is halted.
_SURE = frozenset({Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE, Why.HALTED_BEFORE, Why.NO_RESET})


def left_halted(
    core: str, why: Why, earlier_open: bool, wrote_nothing: bool = False, stays: bool = True,
) -> str:
    """The warning at the end. No word about a reset while the board can hold half of a program. `stays`:
    nothing can have started the core again."""
    said = f"The {_name(core)} {_LEFT[why]}." if stays or why not in _SURE else (
        f"The {_name(core)} was halted, and tan did not let it go on. But the board may have restarted since "
        "then, so tan does not know whether that core is still halted or runs again.")
    if why is Why.HALTED_BEFORE:
        return said
    if why in (Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE) or earlier_open:
        return f"{said} {_KEEP}; {_AGAIN}."
    safe = why in RESET_IS_SAFE or wrote_nothing
    return f"{said} {RESET}" if safe else said


def held_by_earlier(core: str, at: str, may_be_open: str, file: str | None = None) -> str:
    """For the next command with this probe. `may_be_open`: the sentence about an earlier flash, or empty.
    `file`: of the note, when it is not sure that it is about this probe. Then tan never removes it."""
    said = (f"An earlier tan halted the {_name(core)} of the board on this probe ({at}) and did not let it go on. "
            "It stays halted until the board restarts.")
    if file:
        said += (f" It is not sure that this was the same probe, so tan keeps this note: delete {file} when the "
                 "board has restarted, or when it is about another board.")
    return f"{said}{may_be_open}" if may_be_open else f"{said} {RESET}"


def probe_refused(core: str, other: str) -> str:
    """`tan probe` would connect to the halted core, or tan cannot tell. `other`: the one it may connect to."""
    return (
        f"An earlier tan halted the {_name(core)} of this board. A J-Link session that connects to that core can "
        "let it go on, and its program could restart the chip, so tan connected to nothing. Run the command "
        f"again with `--core {other}`.")


def stopped_while_held(core: str, safe: bool) -> str:
    """Behind the text of a signal that ended tan. `safe`: no write can be half done."""
    said = f" The {_name(core)} may still be halted by tan."
    return f"{said} {RESET}" if safe else said
