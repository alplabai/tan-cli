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
* tan's own first line, `exec DisableAutoUpdateFW`, must be echoed, and every echoed
  command (`J-Link>...`, only at the start of a line) must be one that only opens the
  emulator (`exec DisableAutoUpdateFW`, `SelectEmuBySN`, `USB`);
* no line may show target access (`Connecting to target`, a SW-DP ID, an access
  port, a `Device "..." selected` line, a target-level refusal);
* the last stdout line must be a complete line J-Link prints while opening the
  emulator (`S/N:`, `Firmware:`, `Hardware version:`, `J-Link uptime`, `Connecting to
  J-Link ...O.K.`, `License(s):`, `USB speed mode:`, `VTref=`).

The emulator is opened by `SelectEmuBySN`. The runner normally sends it: with the serial that
was selected, else with that of the one probe its check found. In a session without it,
J-Link opens the emulator on the first command that needs it, `si SWD`; the same crash
then follows an echoed `si SWD`, is placed after the target, and is not retried -- except
in a session that only reads the SW-DP ID, which runs again after any crash.

Known limit: stdout that was lost exactly at a line boundary, right after a complete
emulator-open line, looks the same as the bench crash and is still placed before the
target. The worst case is one extra attempt of a session that did reach the target --
for the load, a second RAM-only `loadbin ... noreset` of the same image; nothing is
written to MRAM."""
from __future__ import annotations

import re

#: Echoed commands that only select and open the emulator; none reaches the target.
_EMULATOR_OPEN_RE = re.compile(r"^(exec\s+DisableAutoUpdateFW|SelectEmuBySN\b.*|USB\b.*)?$", re.I)
_FW_BLOCK_RE = re.compile(r"^exec\s+DisableAutoUpdateFW$", re.I)
#: An echoed J-Link Commander command (`J-Link>si SWD`).
_ECHO_RE = re.compile(r"^J-Link>(.*)$", re.M)
#: Lines that only appear once the target interface is in use.
_TARGET_RE = re.compile(
    r"Connecting to target|Found SW-DP|DPIDR|AP\[\d+\]|Device \".*\" selected|"
    r"Cannot connect to target|target interface|Core found|CPUID",
    re.I,
)
_BANNER = "SEGGER J-Link Commander V"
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


#: Windows could not start the program at all: wrong image format, a missing DLL or entry
#: point, a DLL that failed to start, access denied (0xC0000022), or no memory left
#: (0xC0000017, 0xC000012D).
WINDOWS_COULD_NOT_START = frozenset({
    0xC000007B, 0xC0000135, 0xC0000139, 0xC0000142, 0xC0000022, 0xC0000017, 0xC000012D,
})
#: Windows statuses in the error range that are no crash of the program: those, and Ctrl-C (a
#: retry would override the operator).
_WINDOWS_NOT_A_CRASH = WINDOWS_COULD_NOT_START | {0xC000013A}
#: An uncaught Microsoft C++ exception; its code is outside the NTSTATUS error range.
_WINDOWS_CPP_EXCEPTION = 0xE06D7363


def windows_crash_status(returncode: int) -> int | None:
    """The NTSTATUS code of a Windows crash (tan-cli#1694), or `None`. A process that dies
    of an unhandled exception exits with that exception's code: 0xC0000005 access
    violation, 0xC0000374 heap corruption, 0xC0000409 stack buffer overrun and the other
    error-severity codes 0xC0000000..0xCFFFFFFF. Some callers see it as a negative signed
    32-bit number. No POSIX exit status is in either range."""
    if not -(1 << 31) <= returncode < (1 << 32):
        return None
    status = returncode & 0xFFFFFFFF
    if status == _WINDOWS_CPP_EXCEPTION:
        return status
    return status if status >> 28 == 0xC and status not in _WINDOWS_NOT_A_CRASH else None


def status_text(returncode: int) -> str:
    """An exit status for a message: a Windows status in hex (`0xC0000005`, whether it came
    signed or unsigned), any other as the plain number (`139`, `-11`)."""
    if returncode > 0x7FFFFFFF or returncode < -0xFFFF:
        return f"0x{returncode & 0xFFFFFFFF:08X}"
    return str(returncode)


def crashed(returncode: int) -> bool:
    """Whether the exit status is a crash: a signal death, `128 + N` from a shell or a
    wrapper (rc=139 is SIGSEGV) or `-N` from `subprocess`, or a Windows crash status
    (`windows_crash_status`). -1 is tan's own "never ran"."""
    return (
        129 <= returncode <= 159
        or -31 <= returncode <= -2
        or windows_crash_status(returncode) is not None
    )


def shows_target(text: str) -> bool:
    return _TARGET_RE.search(text) is not None


def touched_no_target(stdout: str, stderr: str = "") -> bool:
    """Whether JLinkExe's stdout proves no target command ran (see the module
    docstring); `stderr` (the wrapper's own lines) may show no target access either."""
    if _SCRIPT_STARTED not in stdout or _TARGET_RE.search(f"{stdout}\n{stderr}"):
        return False
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    # Complete: newline-terminated, so a line cut off mid-print is not taken as one.
    if not lines or not _OPENED_LINE_RE.match(lines[-1]) or not stdout.rstrip(" \t\r").endswith("\n"):
        return False
    echoed = [cmd.strip() for cmd in _ECHO_RE.findall(stdout)]
    # A prompt inside a line is a cut or mixed output, and no echo at all proves nothing.
    return (stdout.count("J-Link>") == len(echoed)
            and any(_FW_BLOCK_RE.match(cmd) for cmd in echoed)
            and all(_EMULATOR_OPEN_RE.match(cmd) for cmd in echoed))


#: What every start of J-Link prints first, also right behind the cut line of a start that died.
_START_RE = re.compile(r"(?:SEGGER\s+)?J-Link Commander\s+V\d+\.\d", re.I)


def count_starts(text: str) -> int:
    """How often J-Link was started, at least 1. Target output in front of the first start line
    belongs to one more start, whose own first line is lost (tan-cli#1749)."""
    at = [m.start() for m in _START_RE.finditer(text)]
    if not at:
        return 1
    head = text[:at[0]]
    lost = _TARGET_RE.search(head) or not all(map(_EMULATOR_OPEN_RE.match, _ECHO_RE.findall(head)))
    return len(at) + bool(lost)


#: Where a start begins: at J-Link's first line, or, when that is lost, behind the last line of the
#: session before it, if a command follows.
_BEGIN_RE = re.compile(
    rf"{_START_RE.pattern}|(?<=Script processing completed\.)(?=(?s:.*?)^J-Link>)", re.I | re.M)


def from_last_start(text: str) -> str:
    """`text` from the last start of J-Link on, whatever the earlier ones did."""
    at = [m.start() for m in _BEGIN_RE.finditer(text)]
    return text[at[-1]:] if at else text


def each_start(text: str) -> list[str]:
    """`text` cut into one part for each start of J-Link. What comes before the first one stays in front."""
    at = [0, *(m.start() for m in _BEGIN_RE.finditer(text)), len(text)]
    return [text[begin:end] for begin, end in zip(at, at[1:])]


def last_start(stdout: str, stderr: str = "") -> str:
    """What the last start of J-Link printed, when a wrapper started it more than once and every
    earlier start is proven to have ended before the target (`touched_no_target`). Otherwise the
    whole `stdout`, which then still shows several starts: that proves nothing (tan-cli#1749)."""
    at = [m.start() for m in _START_RE.finditer(stdout)]
    if len(at) < 2:
        return stdout
    earlier = [stdout[begin:end] for begin, end in zip([0, *at[1:]], at[1:])]
    return stdout[at[-1]:] if all(touched_no_target(p, stderr) for p in earlier) else stdout


def no_sign_of_the_target(stdout: str, stderr: str = "") -> bool:
    """Whether a J-Link that still runs has printed something, and nothing that belongs to the
    target. Weaker than `touched_no_target`: good enough to end a session that may be ended
    anyway, and no proof. Without J-Link's own first line it is `False`: a wrapper may hold the
    output of a session back that is hard at work."""
    echoed = [cmd.strip() for cmd in _ECHO_RE.findall(stdout)]
    return (_BANNER in stdout and not _TARGET_RE.search(f"{stdout}\n{stderr}")
            and stdout.count("J-Link>") == len(echoed)
            and all(_EMULATOR_OPEN_RE.match(cmd) for cmd in echoed))


def crash_stage(stdout: str, returncode: int, stderr: str = "") -> str | None:
    """`before-target` / `after-target` for a crashed session, `None` when it did not
    crash. `after-target` also covers a crash this module cannot place."""
    if not crashed(returncode):
        return None
    return BEFORE_TARGET if touched_no_target(stdout, stderr) else AFTER_TARGET


#: The board-farm wrapper's exit when every one of its own crash retries crashed.
WRAPPER_ALL_CRASHED = 7


def last_attempt_crashed(returncode: int) -> bool:
    """JLinkExe crashed (`crashed`), or the wrapper reports all its retries did (exit 7)."""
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
        f"JLinkExe crashed{f' (rc={status_text(returncode)})' if stage else ''} in the {session} "
        f"session {where}; "
        f"{attempts} attempt(s) made, the last one crashed. A crash says nothing about the "
        f"wiring or the probe selection.{loaded} Run again, and if it keeps crashing, try "
        f"another J-Link software version. J-Link transcript: {kept}"
    )
