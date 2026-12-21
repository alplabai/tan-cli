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
  port, a `Device "..." selected` line, a target-level refusal);
* the last stdout line must be a complete line J-Link prints while opening the
  emulator (`S/N:`, `Firmware:`, `Hardware version:`, `J-Link uptime`, `Connecting to
  J-Link ...O.K.`, `License(s):`, `USB speed mode:`, `VTref=`).

The emulator is opened by `SelectEmuBySN`, which tan sends only when a J-Link serial is
selected (`flash_args.jlink_serial`, `--probe-serial`, or the serial `--probe-usb-path`
resolved to). Without one, J-Link opens the emulator on the first command that needs it,
`si SWD`; the same crash then follows an echoed `si SWD`, is placed after the target,
and is not retried -- except in the DPIDR preflight and the core check, which retry
their crashes either way (the core check unless it named the HP access port).

Known limit: stdout that was lost exactly at a line boundary, right after a complete
emulator-open line, looks the same as the bench crash and is still placed before the
target. The worst case is one extra attempt of a session that did reach the target --
for the load, a second RAM-only `loadbin ... noreset` of the same image; nothing is
written to MRAM."""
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
#: A complete line J-Link prints while it opens the emulator. The last stdout line must
#: be one, so a crash in the middle of printing something else is not placed before it.
_OPENED_LINE_RE = re.compile(
    r"^(Connecting to J-Link \.\.\.O\.K\.|Firmware: .+|Hardware version: V[\d.]+|"
    r"J-Link uptime \(since boot\): .+|S/N: \d+|License\(s\): .+|"
    r"USB speed mode: .+|VTref=[\d.]+V)$"
)

#: Crash stages reported in the envelope.
BEFORE_TARGET = "before-target"
AFTER_TARGET = "after-target"


def crashed(returncode: int) -> bool:
    """Whether the exit status is a signal death: `128 + N` from a shell or a wrapper
    (rc=139 is SIGSEGV), or `-N` from `subprocess`. -1 is tan's own "never ran"."""
    return 129 <= returncode <= 159 or -31 <= returncode <= -2


def touched_no_target(stdout: str, stderr: str = "") -> bool:
    """Whether JLinkExe's stdout proves no target command ran (see the module
    docstring); `stderr` (the wrapper's own lines) may show no target access either."""
    if _SCRIPT_STARTED not in stdout or _TARGET_RE.search(f"{stdout}\n{stderr}"):
        return False
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    # Complete: newline-terminated, so a line cut off mid-print is not taken as one.
    if not lines or not _OPENED_LINE_RE.match(lines[-1]) or not stdout.rstrip(" \t\r").endswith("\n"):
        return False
    return all(_EMULATOR_OPEN_RE.match(cmd.strip()) for cmd in _ECHO_RE.findall(stdout))


def crash_stage(stdout: str, returncode: int, stderr: str = "") -> str | None:
    """`before-target` / `after-target` for a crashed session, `None` when it did not
    crash. `after-target` also covers a crash this module cannot place."""
    if not crashed(returncode):
        return None
    return BEFORE_TARGET if touched_no_target(stdout, stderr) else AFTER_TARGET


def crashed_before_target(stdout: str, returncode: int, stderr: str = "") -> bool:
    """A crash that touched nothing: any session kind may be run again."""
    return crash_stage(stdout, returncode, stderr) == BEFORE_TARGET


#: The board-farm wrapper's exit when every one of its own crash retries crashed.
WRAPPER_ALL_CRASHED = 7


def last_attempt_crashed(returncode: int) -> bool:
    """JLinkExe died on a signal, or the wrapper reports all its retries did (exit 7)."""
    return crashed(returncode) or returncode == WRAPPER_ALL_CRASHED


def crash_refusal(session: str, returncode: int, stage: str | None, attempts: int,
                  transcript: str | None, *, before_load: bool) -> str:
    """The refusal when a session's last attempt crashed. It says JLinkExe crashed and
    where, and gives no wiring advice: a crash says nothing about the wiring, either way.
    `stage` `None` is the wrapper's exit 7, whose transcript tan never sees per attempt.
    `before_load`: the session runs before the load (the DPIDR preflight), so the
    message can say nothing was loaded."""
    if stage == BEFORE_TARGET:
        where = "while opening the emulator, before any target command ran"
    elif stage == AFTER_TARGET:
        where = "after the session reached the target, or at a point tan cannot place"
    else:
        where = "on every one of the board-farm wrapper's own crash retries (wrapper exit 7)"
    kept = transcript or "not saved"
    loaded = " Nothing was loaded: the load runs after this session." if before_load else ""
    return (
        f"JLinkExe crashed{f' (rc={returncode})' if stage else ''} in the {session} "
        f"session {where}; "
        f"{attempts} attempt(s) made, the last one crashed. A crash says nothing about the "
        f"wiring or the probe selection.{loaded} Run again, and if it keeps crashing, try "
        f"another J-Link software version. J-Link transcript: {kept}"
    )
