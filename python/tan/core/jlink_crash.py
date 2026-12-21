# SPDX-License-Identifier: Apache-2.0
"""Where a crashed JLinkExe session died: before or after it touched the target
(tan-cli#1639 follow-up). Pure.

On the board farm, JLinkExe V9.74 segfaulted inside `libjlinkarm.so` while it opened
the emulator: the transcript stops right after the `S/N:` line, before `License(s)`
and before the script's `si SWD` is echoed. No target command ran, so the session
touched nothing and any session kind (the load included) can be run again.

The test is strict, so that a crash it cannot place is never called harmless:

* the transcript must show JLinkExe processing the script (`Processing script
  file...`), so the output was not lost wholesale;
* every echoed command (`J-Link>...`) must be one that only opens the emulator
  (`exec DisableAutoUpdateFW`, `SelectEmuBySN`, `USB`);
* no line may show target access (`Connecting to target`, a SW-DP ID, an access
  port, a `Device "..." selected` line, a target-level refusal)."""
from __future__ import annotations

import re

#: Echoed commands that only select and open the emulator; none reaches the target.
_EMULATOR_OPEN_RE = re.compile(r"^(exec\s+DisableAutoUpdateFW|SelectEmuBySN\b.*|USB\b.*)?$", re.I)
#: An echoed J-Link Commander command (`J-Link>si SWD`).
_ECHO_RE = re.compile(r"^J-Link>(.*)$", re.M)
#: Lines that only appear once the target interface is in use.
_TARGET_RE = re.compile(
    r"Connecting to target|Found SW-DP|DPIDR|AP\[\d+\]|Device \".*\" selected|"
    r"Cannot connect to target|target interface|Core found|CPUID",
    re.I,
)
_SCRIPT_STARTED = "Processing script file"

#: Crash stages reported in the envelope.
BEFORE_TARGET = "before-target"
AFTER_TARGET = "after-target"


def crashed(returncode: int) -> bool:
    """Whether the exit status is a signal death: `128 + N` from a shell or a wrapper
    (rc=139 is SIGSEGV), or `-N` from `subprocess`. -1 is tan's own "never ran"."""
    return 129 <= returncode <= 159 or -31 <= returncode <= -2


def touched_no_target(text: str) -> bool:
    """Whether the transcript proves no target command ran (see the module docstring)."""
    if _SCRIPT_STARTED not in text or _TARGET_RE.search(text):
        return False
    return all(_EMULATOR_OPEN_RE.match(cmd.strip()) for cmd in _ECHO_RE.findall(text))


def crash_stage(text: str, returncode: int) -> str | None:
    """`before-target` / `after-target` for a crashed session, `None` when it did not
    crash. `after-target` also covers a crash this module cannot place."""
    if not crashed(returncode):
        return None
    return BEFORE_TARGET if touched_no_target(text) else AFTER_TARGET


def crashed_before_target(text: str, returncode: int) -> bool:
    """A crash that touched nothing: any session kind may be run again."""
    return crash_stage(text, returncode) == BEFORE_TARGET


#: The board-farm wrapper's exit when every one of its own crash retries crashed.
WRAPPER_ALL_CRASHED = 7


def last_attempt_crashed(returncode: int) -> bool:
    """JLinkExe died on a signal, or the wrapper reports all its retries did (exit 7)."""
    return crashed(returncode) or returncode == WRAPPER_ALL_CRASHED


def crash_refusal(session: str, returncode: int, stage: str | None, attempts: int,
                  transcript: str | None) -> str:
    """The refusal when a session's last attempt crashed. It says JLinkExe crashed and
    where, and gives no wiring advice: a crash says nothing about the wiring. `stage`
    `None` is the wrapper's exit 7, whose transcript tan never sees per attempt."""
    if stage == BEFORE_TARGET:
        where = "while opening the emulator, before any target command ran"
    elif stage == AFTER_TARGET:
        where = "after the session reached the target, or at a point tan cannot place"
    else:
        where = "on every one of the board-farm wrapper's own crash retries (wrapper exit 7)"
    kept = transcript or "not saved"
    return (
        f"JLinkExe crashed{f' (rc={returncode})' if stage else ''} in the {session} "
        f"session {where}; "
        f"{attempts} attempt(s) made, the last one crashed. This is a J-Link software "
        f"crash, not a wiring or probe-selection fault: nothing was loaded. Run again, and "
        f"if it keeps crashing, try another J-Link software version. J-Link transcript: {kept}"
    )
