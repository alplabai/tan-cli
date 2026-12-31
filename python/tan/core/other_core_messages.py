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
#: Never while a write of the board can be half done. M3 has to show whether the reset starts a halted core
#: (`other_core_board`): then the last two sentences go.
RESET = (
    "`tan reset` restarts the board. tan has not yet proven that this also starts a halted core. If its program "
    "does not run after that, switch the board's power off and on.")
#: The way out for a core that an earlier tan left halted, by the same rule.
FLASH_OR_RESET = f"A good flash with its reset ends that. {RESET}"
#: The way out for a core that was halted before tan came, by the same rule.
NO_DEBUGGER = "If you did not halt it with a debugger, switch the board's power off and on."
#: Behind the refusal of `tan probe`, by the same rule.
_RESET_ENDS_IT = " `tan reset` restarts the board and ends this refusal."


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


def other_core_now(nothing: str, core: str) -> str:
    """The refusal when the flash device names no core, and the halt check after the halt of `core` does not
    show that J-Link takes the same core as before."""
    return (
        f"{nothing}: the J-Link flash device names no core, so J-Link looks for one in each session. After tan had "
        f"halted the {_name(core)}, the halt check did not show again that J-Link takes the other Cortex-M55 for "
        "the write. So a program could run on one of them and restart the chip in the middle of the write. Name "
        "the device of one core in `jlink_flash_device`, then build and flash again.")


def core_not_proven(core: str) -> str:
    """The warning after a write whose flash device names no core. tan had halted `core`."""
    return (
        f"tan halted the {_name(core)} before the write, but cannot prove that it stayed halted during the write: "
        "the J-Link flash device names no core, so J-Link looks for one in each session and could take this one. "
        f"{_CAN_RESTART} Name the device of one core in `jlink_flash_device`. If the flash failed, keep the board "
        f"switched on and {_AGAIN}.")


def core_not_known() -> str:
    """The same when the halt check did not show the core, so tan halted none."""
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


def with_the_data_there(said: str) -> str:
    """A warning about the hold, after a failed write whose new data tan found on the board: the message of the
    entry has the next step, and that is another one."""
    for failed in ("the flash failed", "this flash fails"):
        said = said.replace(f" If {failed}, keep the board switched on and {_AGAIN}.", "")
    return said


_LEFT = {
    Why.WRITE_NOT_GOOD: (
        "stays halted, because the write is not proven good and its program could restart the chip"),
    Why.EARLIER_WRITE: (
        "stays halted, because an earlier flash of this board did not end well and its program could restart "
        "the chip"),
    Why.HALTED_BEFORE: "was halted before tan came, so tan leaves it halted",
    Why.BY_EARLIER_TAN: (
        "was already halted by an earlier tan, and this flash wrote nothing, so tan leaves it halted"),
    Why.NO_RESET: "is halted and stays halted, because tan sent no reset after this write",
    Why.RESET_NOT_SEEN: (
        "may still be halted: tan held it during the write, and could not see that the reset after it started it"),
    Why.RUNS_UNRESET: (
        "is not halted any more, but tan does not see that the reset after the write has reached it. So its old "
        "program may be running while the flash memory has changed"),
    Why.ANOTHER_CHIP: (
        "may still be halted: tan held it, but then another chip answered, so the board or its connection "
        "changed. Check that the right board is connected and that its cable sits firmly"),
    Why.NO_SESSION: "may still be halted: tan held it, and could not start another J-Link session to let it go on",
    Why.RELEASE_FAILED: "may still be halted: tan held it, and could not prove that it goes on",
}


#: Their words say that the core is halted.
_SURE = frozenset({Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE, Why.HALTED_BEFORE, Why.BY_EARLIER_TAN, Why.NO_RESET})


#: Of a core that the READ after the reset found halted, without the mark of a reset.
_NOT_RESET = (
    "is still halted: tan held it during the write, and does not see that the reset after the write has reached "
    "it. It stands in the middle of its old program and the flash memory has changed, so tan leaves it halted")


def left_halted(
    core: str, why: Why, earlier_open: bool, wrote_nothing: bool = False, stays: bool = True,
    good: bool = False, has_data: bool = True, matches: bool = False, may_be_open: bool = False,
) -> str:
    """The warning at the end. No word about a reset while the board can hold half of a program. `stays`:
    nothing can have started the core again. `good`: this write was good, so an open flash is an earlier one,
    and to run this command again does not repair that. `has_data`: `flash.backup-open` tells how to. `matches`:
    the write failed, but tan found all the new data on the board; the message of the entry has the next step.
    `may_be_open`: the record of a flash is open, or tan cannot read it. While J-Link may still run,
    `flow_d_power_advice` takes the advice out."""
    said = f"The {_name(core)} {_LEFT[why]}." if stays or why not in _SURE else (
        f"The {_name(core)} was halted, and tan did not let it go on. But the board may have restarted since "
        "then, or a J-Link session may have let the core go on, so tan does not know whether that core is still "
        "halted or runs again.")
    if stays and why is Why.RESET_NOT_SEEN:
        said = f"The {_name(core)} {_NOT_RESET}."
    if why is Why.HALTED_BEFORE:
        return said if earlier_open or may_be_open else f"{said} {NO_DEBUGGER}"
    if why is Why.BY_EARLIER_TAN and not earlier_open:
        return said if may_be_open else f"{said} {FLASH_OR_RESET}"
    if matches and why is Why.WRITE_NOT_GOOD and not earlier_open:
        halted = "stays" if stays else "may still be"
        return (f"The {_name(core)} {halted} halted, because tan does not let it go on after a failed write. The "
                "new data is on the board: follow the error of this entry.")
    if earlier_open and (good or matches or why is Why.ANOTHER_CHIP):
        way_out = ("the warning `flash.backup-open` says how to repair it" if has_data else
                   "to repair it, run that `tan flash` again")
        return f"{said} {_KEEP}: an earlier flash of this board did not end well; {way_out}."
    if why in (Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE) or earlier_open:
        return f"{said} {_KEEP}; {_AGAIN}."
    safe = why in RESET_IS_SAFE or wrote_nothing and why is not Why.ANOTHER_CHIP
    return f"{said} {RESET}" if safe else said


def still_silent(core: str) -> str:
    """One line of text after a good write, when that is what tan expects."""
    return (f"No core answers at the debug port of the {_name(core)} after the reset. The new boot list starts no "
            "program on it. tan halted it for the write and cannot see whether it is still halted.")


def held_by_earlier(core: str, at: str, may_be_open: str, file: str | None = None) -> str:
    """For the next command with this probe. `may_be_open`: the sentence about an earlier flash, or empty.
    `file`: of the note, when it is not sure that it is about this probe. Then tan never removes it."""
    said = (f"An earlier tan halted the {_name(core)} of the board on this probe ({at}) and did not let it go on, "
            "so it may still be halted.")
    if file:
        said += (f" It is not sure that this was the same probe, so tan keeps this note: delete {file} when the "
                 "program of that core runs again, or when it is about another board.")
    return f"{said}{may_be_open}" if may_be_open else f"{said} {RESET}"


#: Where tan knows no port of the core that `tan probe` may connect to (the source of `probe_plan.ap_pin`): the
#: option that gives it one. Else the command works with `--core` alone.
_MORE_OPTIONS = {
    "part-unresolved": "--sdk-root <alp-sdk checkout>",
    "scan": "--build-root <the build root of this board's image>"}


def probe_refused(core: str, other: str, source: str | None, file: str, may_be_open: str, sure: bool) -> str:
    """`tan probe` would connect to the halted core, or tan cannot tell. `other`: the one it may connect to.
    `file`: of the note. `sure`: the note is about this probe. `may_be_open`: as in `held_by_earlier`."""
    option = _MORE_OPTIONS.get(source or "")
    more = f"--core {other} {option}`, so that tan knows the chip" if option else f"--core {other}`"
    return (
        f"An earlier tan halted the {_name(core)} of this board. A J-Link session that connects to that core can "
        "let it go on, and its program could restart the chip, so tan connected to nothing. Run the command "
        f"again with `{more}. If the board was switched off since then, or this is another board, delete {file}."
        f"{may_be_open or (_RESET_ENDS_IT if sure else '')}")


def stopped_while_held(core: str, safe: bool, before: Why | None = None) -> str:
    """Behind the text of a signal that ended tan. `safe`: no write can be half done. `before`: why tan does not
    let the core go on although this command wrote nothing."""
    if before is None:
        said, way_out = f" The {_name(core)} may still be halted by tan.", RESET
    else:
        said = f" The {_name(core)} was halted before this flash, and tan did not let it go on."
        way_out = NO_DEBUGGER if before is Why.HALTED_BEFORE else FLASH_OR_RESET
    return f"{said} {way_out}" if safe else said


def lets_go(core: str) -> str:
    """tan ends early, and first lets the core go on that it has halted itself."""
    return f"tan wrote nothing since it halted the {_name(core)}. It lets that core go on, and then ends."
