# SPDX-License-Identifier: Apache-2.0
"""Has J-Link ended, and is its output complete (tan-cli#1712)? Pure.

A program behind a wrapper or an ssh connection can go on after tan's child has ended. Only
J-Link's own last line, or the exit status of a crash, shows that it has not. In doubt the
answer is no."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

from tan.core.jlink_crash import (
    WINDOWS_COULD_NOT_START, count_starts, crashed, shows_target, touched_no_target,
)

#: The last line of every J-Link Commander session, also of one that stopped at an error.
COMPLETED = "Script processing completed."
_BANNER = "SEGGER J-Link Commander"
ECHO = re.compile(r"J-Link>[ \t]*[A-Za-z]")
#: A wrapper's own count of its J-Link starts, once per call.
_STARTS = re.compile(r"^TAN_JLINK_STARTS=(\d+)[ \t]*\r?$\n?", re.M)
#: SIGHUP, SIGINT, SIGKILL, SIGTERM: somebody stopped the program, perhaps only a wrapper.
_STOPPED = frozenset({1, 2, 9, 15})


@dataclass(frozen=True)
class SessionEnd:
    #: No J-Link of this call can still run.
    ended: bool
    #: The output shows every start of J-Link to its end: a command without an echo was not sent.
    whole: bool
    #: False when J-Link certainly never ran.
    started: bool = True
    #: J-Link sent no command to the target: it never ran, or it crashed before that.
    no_target: bool = False


def without_starts(text: str) -> str:
    """`text` without the count of a wrapper, which says nothing to a user."""
    return _STARTS.sub("", text)


def counted(text: str) -> bool:
    """A wrapper counted its J-Link starts, so it saw the end of each."""
    return _STARTS.search(text) is not None


def refused_start(stdout: str, stderr: str) -> bool:
    """A wrapper counted 0 starts, and nothing shows a J-Link."""
    text = f"{stdout}\n{stderr}"
    return [int(n) for n in _STARTS.findall(text)] == [0] and not (
        COMPLETED in text or _BANNER in text or ECHO.search(text))


def reported_end(stdout: str, stderr: str) -> bool:
    """The wrapper itself reported the end: it counts its starts after the last one, also when that one
    crashed (`docs/reset.md`). The output may not show more starts than that."""
    text = f"{stdout}\n{stderr}"
    return len(_STARTS.findall(text)) == 1 and count_starts(text) <= max(1, starts(text))


def died_before_target(stdout: str, stderr: str) -> bool:
    """For a session with a `reported_end`, whatever its exit status: one start of J-Link shows no end,
    and nothing shows the target. So J-Link crashed before that."""
    text = f"{stdout}\n{stderr}"
    return (_BANNER in text and text.count(COMPLETED) < text.count(_BANNER)
            and not shows_target(text))


def session_end(
    stdout: str, stderr: str, returncode: int, *, started: bool = True, timed_out: bool = False,
    ended: bool | None = None,
) -> SessionEnd:
    """`started` is false when no program was ever started; `timed_out` when tan stopped
    waiting. `ended`: known from the session itself (`tan.commands.jlink_detached`), which counts
    more than the output."""
    end = _shown(stdout, stderr, returncode, started, timed_out)
    if ended is None or not started:
        return end
    return replace(end, ended=ended, whole=end.whole and ended)


def ended_cleanly(stdout: str, stderr: str, returncode: int | None) -> bool:
    """J-Link ended by itself: with a code of its own and its last line. Also when it never ran.
    Windows gives a program that somebody ended the code 1, so the code alone is no proof. `None`:
    nobody saw the code. After any other end the probe may restart."""
    end = session_end(stdout, stderr, -1 if returncode is None else returncode)
    return end.ended and (returncode in (0, 1) or not end.started)


def starts(text: str) -> int:
    """How often a wrapper started J-Link, by its own count; 1 without one."""
    return max((int(n) for n in _STARTS.findall(text)), default=1)


def _shown(
    stdout: str, stderr: str, returncode: int, started: bool, timed_out: bool,
) -> SessionEnd:
    if not started:
        return SessionEnd(True, True, started=False, no_target=True)
    if timed_out:
        return SessionEnd(False, False)
    counts = [int(n) for n in _STARTS.findall(f"{stdout}\n{stderr}")]
    out, err = without_starts(stdout), without_starts(stderr)
    text = f"{out}\n{err}"
    completed = text.count(COMPLETED)
    if crashed(returncode) and not _was_stopped(returncode):
        # The start that crashed is the only one without an end.
        untouched = touched_no_target(out, err) and counts in ([], [completed + 1])
        return SessionEnd(True, untouched, no_target=untouched)
    silent = not completed and _BANNER not in text and not ECHO.search(text)
    if counts == [0] or (silent and counts in ([], [1]) and _could_not_start(returncode)):
        return SessionEnd(silent, silent, started=not silent, no_target=silent)
    last, other = (out, err) if COMPLETED in out else (err, out)
    ended = (
        completed >= max(1, text.count(_BANNER))
        and not last.rpartition(COMPLETED)[2].strip()
        and not ECHO.search(other)
        and counts in ([], [completed])
    )
    # Without the count, text on the other stream may come from a later start.
    return SessionEnd(
        ended, ended and bool(ECHO.search(last)) and (bool(counts) or not other.strip()))


def _could_not_start(returncode: int) -> bool:
    """126 and 127 of a shell (not executable, not found, a missing library), or the Windows
    codes for the same."""
    return returncode in (126, 127) or returncode & 0xFFFFFFFF in WINDOWS_COULD_NOT_START


def _was_stopped(returncode: int) -> bool:
    return -returncode in _STOPPED or returncode - 128 in _STOPPED
