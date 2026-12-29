# SPDX-License-Identifier: Apache-2.0
"""What tan says when the J-Link program or its wrapper ended without a J-Link session, and when tan
itself was interrupted (tan-cli#1759). One sentence says what is wrong, one what to do. Pure."""
from __future__ import annotations

from enum import StrEnum

from tan.core.jlink_ending import refused_start, without_starts
from tan.core.jlink_session import (
    MAY_BE_RESET, MAY_RUN, MAYBE_IN_RESET, PROBABLY_RESET, SURVIVOR, Kind, exit_text,
)
from tan.core.jlink_words import Rerun, Words

#: A shell's exit codes for a program that is not there, or that it or its loader cannot run.
_CANNOT_RUN = (126, 127)
_ASK = "Check the wrapper's own log or its reservation"
ASK_THE_WRAPPER = f"{_ASK}, then run"
#: The end of the next step after a write that may be good: that is no reason to flash again.
_AFTER_WRITE = "before you start another command."
_REFUSED = "refused to start J-Link and gave no reason"
_EARLY = "stopped before J-Link started"


def refused_without_reason(stdout: str, stderr: str) -> bool:
    """The wrapper counted 0 starts of J-Link and printed nothing else."""
    return refused_start(stdout, stderr) and not without_starts(f"{stdout}\n{stderr}").strip()


def no_reason(program: str, returncode: int, after_write: bool = False) -> str:
    step = f"{_ASK} {_AFTER_WRITE}" if after_write else f"{ASK_THE_WRAPPER} the command again."
    return f"The J-Link wrapper ({program}) {_REFUSED} ({exit_text(returncode)}). {step}"


def quoted(line: str) -> str:
    """Only the first line of a wrapper is quoted: it may go on with a guess at the cause."""
    return f"`{line}`. tan has not checked this cause"


def stopped_early(
    program: str | None, returncode: int, line: str, on_usb: bool, after_write: bool = False,
) -> str:
    """The program ended before J-Link started. `line`: its first one."""
    usb, example = "", "" if after_write else ","
    if returncode not in _CANNOT_RUN:
        usb = " The probe is on USB." if on_usb else ""
        example = ", for example close another program that uses the probe,"
    return (f"The J-Link program or its wrapper{f' ({program})' if program else ''} {_EARLY} "
            f"({exit_text(returncode)}): {quoted(line)}.{usb} Correct what this line names{example} "
            f"{_AFTER_WRITE if after_write else 'then run the command again.'}")


def failed(program: str | None, returncode: int, line: str) -> str:
    """The same when nothing proves that J-Link did not start."""
    return (f"the J-Link program or its wrapper{f' ({program})' if program else ''} failed "
            f"({exit_text(returncode)}): {quoted(line)}. Correct what this line names, then run the "
            "command again.")


def is_early(words: str | None) -> bool:
    """`words` are those of `stopped_early` or `no_reason`."""
    return words is not None and (_EARLY in words or _REFUSED in words)


def too_old(version: str, program: str) -> str:
    """`jlink_output.cannot_write`. The advice names the oldest version that Alp Lab tested. After a write,
    `flash_listing` says that part after the compare."""
    return Words(
        f"J-Link {version} ({program}) is too old to write the MRAM of this chip, so tan started no write.",
        Rerun(" Install J-Link V9.46 or newer, or name another J-Link with --jlink, then run the same "
              "command again."))


#: tan refused to start a session that must only read or halt. No board and no user can cause that.
TAN_ERROR = "this is an error in tan, please report it"


def not_started(wrote_nothing: str, reason: str | None, refused: bool) -> str:
    """For Flow D and `--raw`, when the program printed nothing. `reason`: why tan could not start it.
    `refused`: a wrapper counted 0 starts."""
    if reason and TAN_ERROR in reason:
        return f"tan did not start J-Link: {reason}. So {wrote_nothing}."
    if reason:
        return (f"J-Link did not start ({reason}), so {wrote_nothing}. Correct that and run the same "
                "command again.")
    if refused:
        return (f"The J-Link wrapper {_REFUSED}, so {wrote_nothing}. {ASK_THE_WRAPPER} the same "
                "command again.")
    return (f"J-Link did not start and gave no reason, so {wrote_nothing}. Check that the J-Link "
            "program starts on this PC, then run the same command again.")


class Cut(StrEnum):
    """What J-Link did when Ctrl-C or a signal came."""

    RUNNING = "running"
    #: tan had not started the program
    NOT_STARTED = "not-started"
    #: the program and all that it had started had ended by themselves
    ENDED = "ended"
    #: J-Link had printed its last line, but the program, for example a wrapper, still ran
    DONE = "done"
    #: the program ran, but had printed nothing: a wrapper may not have started J-Link yet
    SILENT = "silent"


_HOW = {
    Cut.RUNNING: "and stopped J-Link.",
    Cut.DONE: "after J-Link had finished its commands, and stopped the program that still ran.",
    Cut.SILENT: "and stopped the J-Link program or its wrapper, which had printed nothing yet.",
}


def interrupted(kind: Kind, stopped: bool, certain: bool, cut: Cut = Cut.RUNNING) -> str:
    """What is said when Ctrl-C or a signal ended tan."""
    if cut is Cut.NOT_STARTED:
        return "tan was interrupted before it started J-Link."
    pulse = kind is Kind.RESET
    if cut is Cut.ENDED and stopped:
        said = "tan was interrupted after the J-Link program had ended."
        return f"{said} {MAYBE_IN_RESET}" if pulse else said
    how = (_HOW.get(cut, _HOW[Cut.RUNNING]) if stopped and certain else f"and {MAY_RUN}." if stopped
           else f"and {SURVIVOR}")
    read = kind is Kind.READ and cut is Cut.RUNNING and stopped and certain
    reset = MAYBE_IN_RESET if pulse else PROBABLY_RESET if read else MAY_BE_RESET
    return f"tan was interrupted {how} {reset}"
