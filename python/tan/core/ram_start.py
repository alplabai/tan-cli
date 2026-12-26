# SPDX-License-Identifier: Apache-2.0
"""Did `tan flash --ram` start the image (tan-cli#1703)? Pure logic, no IO.

The core decides, not the words of J-Link: a new J-Link version may word a refusal
differently or print a harmless extra line. `ram_run.load_script` therefore reads values:

* `Regs` after `setpc`: the PC must be the image's entry. It means that J-Link accepted the new
  PC, no more. J-Link holds it back until `go`: before that the core's own register (DCRSR/DCRDR)
  still has the old PC (recorded with V10.16), so tan does not read or demand it.
* DHCSR directly before `go`: S_HALT must be set. S_RETIRE_ST (an instruction completed),
  S_RESET_ST and S_RESTART_ST (the core left the halt) are sticky and cleared by a read, so
  this read also clears what they still say about the time before the halt.
* DHCSR directly after `go`: S_HALT and S_LOCKUP clear means that the core runs; it may sleep
  (S_SLEEP). A core that locks up later is not seen here. S_HALT set with
  S_RETIRE_ST or S_RESTART_ST means that it ran and halted again, which a program may do. J-Link
  can read DHCSR itself in between; then these two are gone and the start counts as not proven.
  S_RESET_ST means that the core was reset, so nothing says that it runs the image.

A check that was sent and shows no value proves nothing: a core that never halted looks the same.
When all values prove the start, a line after `go` is only told, whatever its words. Otherwise a
refusal in words that tan knows is the reason. A session without the checks (the older script)
is judged by J-Link's words alone."""
from __future__ import annotations

import re
from dataclasses import dataclass

from tan.core.jlink_output import mem32_reads
from tan.core.ram_run import DHCSR_LINE, WRITE_FAILED

_PROMPT = "J-Link>"
_CONNECT_FAILURES = ("Cannot connect", "Could not connect", "Failed to power up DAP")
_COMPLETED = "Script processing completed."
#: What J-Link prints after a command that worked. V10.16: `OK` after `halt` and `go`, `OK
#: (returned: 0)` after `exec`; V9.74 prints nothing there. Both name the memory map after `go`.
_WORKED = re.compile(r"OK(?: \(returned: 0\))?|Memory map '.*' is active")
#: `Syntax: SetPC <addr>` is recorded (V10.16) for an argument that is no address.
_REFUSED = re.compile(
    r"\b(?:error|unknown|invalid|illegal|refused|failed|could not|cannot|not ok)\b"
    r"|^(?:OK \(returned|Syntax): ", re.IGNORECASE)
_PC = re.compile(r"^PC = ([0-9A-Fa-f]{8})\b")
_DHCSR = 0xE000EDF0
_C_DEBUGEN, _S_HALT, _S_LOCKUP = 1 << 0, 1 << 17, 1 << 19
_S_RETIRE_ST, _S_RESET_ST, _S_RESTART_ST = 1 << 24, 1 << 25, 1 << 26

_NOT_PROVEN = "the start is not proven: "
#: `Start.core`, as said behind "the image was"
CORE_WORDS = {
    "halted": "started, then halted", "locked-up": "started, then the core locked up",
}


@dataclass(frozen=True)
class Start:
    """`problem`: why the start is refused or not proven. `core`: what the core did right after
    a proven start (`running` or a key of `CORE_WORDS`); `None` when DHCSR was not read. `said`:
    what J-Link printed after `go` that tan does not know, although the values prove the start."""

    problem: str | None
    core: str | None = None
    said: str | None = None


#: One echoed command and the lines J-Link printed for it.
_Answer = tuple[str, "list[str]"]


def _answers(transcript: str) -> list[_Answer]:
    out: list[_Answer] = []
    for line in map(str.strip, transcript.splitlines()):
        if line.startswith(_PROMPT):
            out.append((line[len(_PROMPT):].strip(), []))
        elif out and line:
            out[-1][1].append(line)
    return out


def _index(answers: list[_Answer], word: str) -> int | None:
    return next((i for i, (cmd, _) in enumerate(answers) if cmd.split()[:1] == [word]), None)


def check_session(transcript: str, *, loadbin: bool) -> str | None:
    """Why a session did not do its work: a connect that failed, or no `Script processing
    completed.` (the J-Link process died half way). For the load session (`loadbin`) also
    `start_problem`; `ram_load_check.load_problem` adds the checks of the `--ram` script."""
    for marker in _CONNECT_FAILURES:
        if marker in transcript:
            return f"J-Link reported `{marker}`"
    if _COMPLETED not in transcript:
        return (
            "the J-Link transcript has no 'Script processing completed.' line -- the "
            "process crashed, was killed or was truncated before finishing"
        )
    return start_problem(transcript) if loadbin else None


def start_problem(transcript: str) -> str | None:
    return read_start(transcript).problem


def read_start(transcript: str) -> Start:
    """Whether `loadbin` wrote the image and `setpc` and `go` started it. A transcript without
    the echoes proves nothing: an older image that is still in the ITCM could run. Pass J-Link's
    stdout alone: in a cut transcript, stderr would read as the answer to the last command."""
    answers = _answers(transcript)
    at = {word: _index(answers, word) for word in ("loadbin", "setpc", "go")}
    missing = [word for word, i in at.items() if i is None]
    if missing:
        refused = missing == ["go"] and _rejected("setpc", _odd(answers[at["setpc"]][1]))
        return Start(refused or
            "cannot confirm the load: the J-Link transcript has no echo of "
            + ", ".join(missing) + " (expected `J-Link>loadbin ...`, `J-Link>setpc ...`, `J-Link>go`)"
        )
    loaded = "\n".join(answers[at["loadbin"]][1])
    if WRITE_FAILED.lower() in loaded.lower():
        return Start(f"loadbin reported `{WRITE_FAILED}`")  # even next to an `O.K.`
    if "O.K." not in loaded.split():
        return Start("loadbin did not report 'O.K.' -- refusing to treat this as a fresh load")
    between = answers[at["setpc"]:at["go"]]
    problem = _setpc_problem(between)
    return Start(problem) if problem else _go(between, answers[at["go"]:])


def unchecked(transcript: str) -> str | None:
    """The first start check of `ram_run.load_script` that is not in the session, or `None`.
    `read_start` judges a session without them by J-Link's words alone (the older script)."""
    answers = _answers(transcript)
    setpc, go = _index(answers, "setpc") or 0, _index(answers, "go") or 0
    before = [cmd for cmd, _ in answers[setpc:go]]
    after = [cmd for cmd, _ in answers[go + 1:go + 2]]
    for line, sent, where in (
            ("Regs", before, "after `setpc`"), (DHCSR_LINE, before, "before `go`"),
            (DHCSR_LINE, after, "after `go`")):
        if line not in sent:
            return f"J-Link did not run `{line}` {where}: the transcript has no echo of it"
    return None


def _odd(lines: list[str]) -> list[str]:
    """What J-Link printed beyond what tan knows for a command that worked."""
    return [ln for ln in lines if ln != _COMPLETED and not _WORKED.fullmatch(ln)]


def _rejected(name: str, odd: list[str]) -> str | None:
    known = [ln for ln in odd if _REFUSED.search(ln)]
    return f"{name} was rejected: {' | '.join(odd)}" if known else None


def _unknown(name: str, odd: list[str], but: str) -> str:
    return (f"{_NOT_PROVEN}after `{name}` J-Link printed `{' | '.join(odd)}`, which "
            f"tan does not know, and {but}")


def _setpc_problem(answers: list[_Answer]) -> str | None:
    command, lines = answers[0]
    odd = _odd(lines)
    rejected = _rejected("setpc", odd)
    if rejected:
        return rejected
    dump = next((said for cmd, said in answers[1:] if cmd == "Regs"), None)
    pc = next((int(m[1], 16) for m in map(_PC.match, dump or ()) if m), None)
    if pc is None and dump is not None:
        return f"{_NOT_PROVEN}the PC could not be read after `setpc`{_said(odd)}"
    if pc is None:
        return _unknown("setpc", odd, "the PC could not be read") if odd else None
    sent = re.fullmatch(r"setpc (0x[0-9A-Fa-f]+)", command)
    if sent is None:
        return f"cannot confirm the load: `{command}` in the transcript has no address"
    entry = int(sent[1], 16)
    if pc & ~1 == entry & ~1:
        return None
    return (f"`setpc` did not work: J-Link shows the PC 0x{pc:08X} and not the entry 0x{entry:08X}"
            f"{_said(odd)}")


def _said(odd: list[str]) -> str:
    return f". J-Link said: {' | '.join(odd)}" if odd else ""


def _dhcsr(answer: _Answer) -> int | None:
    """The value, or `None`. Without C_DEBUGEN it is not the DHCSR of a core J-Link debugs."""
    value = next((v[0] for base, v in mem32_reads("\n".join(answer[1])) if base == _DHCSR), None)
    return value if value is not None and value & _C_DEBUGEN else None


def _go(before: list[_Answer], after: list[_Answer]) -> Start:
    lines = after[0][1]
    odd = _odd(lines)
    read = len(after) > 1 and after[1][0] == DHCSR_LINE
    why = None
    if read:
        halted = next((_dhcsr(a) for a in reversed(before) if a[0] == DHCSR_LINE), None)
        core, why = _judge(halted, _dhcsr(after[1]))
        if why is None:
            return Start(None, core, " | ".join(odd) or None)
    elif any(cmd in ("Regs", DHCSR_LINE) for cmd, _ in before[1:]):
        why = "the core was not read after `go`"
    rejected = _rejected("go", odd)
    if rejected:
        return Start(rejected)
    if why is not None:
        return Start(f"{_NOT_PROVEN}{why}{_said(odd)}")
    if odd:
        return Start(_unknown("go", odd, "the core was not read"))
    # The echo alone proves no start: J-Link can be killed right after printing it.
    if len(after) == 1 and not any(ln != _COMPLETED for ln in lines):
        return Start("J-Link printed nothing after `go`, so the start is not proven")
    return Start(None)


def _judge(halted: int | None, value: int | None) -> tuple[str | None, str | None]:
    """`(Start.core, None)`, or `(None, why)` when the two DHCSR values prove no start."""
    if halted is None:
        return None, "DHCSR could not be read before `go`"
    if not halted & _S_HALT:
        return None, f"the core was not halted before `go` (DHCSR = 0x{halted:08X})"
    if value is None:
        return None, "DHCSR could not be read after `go`"
    if value & _S_RESET_ST:
        return None, f"the core was reset after `go` (DHCSR = 0x{value:08X})"
    if value & _S_HALT:
        if value & (_S_RETIRE_ST | _S_RESTART_ST):
            return "halted", None
        return None, f"the core is still halted after `go` (DHCSR = 0x{value:08X})"
    return ("locked-up" if value & _S_LOCKUP else "running"), None
