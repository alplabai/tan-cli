# SPDX-License-Identifier: Apache-2.0
"""What a J-Link MRAM write session proves (tan-cli#1712). Pure.

`loadbin` resets the target by default; the Secure Enclave then starts the old program from
the MRAM that is being written (alp-sdk `scripts/bench/aen/flash-jlink-mramxip.sh`). tan
therefore halts the core itself and sends every `loadbin` with `noreset`.

Whether the core halted is read from DHCSR, not from J-Link's words or exit status. After a
failed `h` under `-ExitOnError 1`, J-Link V10.16 stops with exit 1, but V9.74 goes on and
exits 0 (`tests/fixtures/jlink_halt_failed_m55_*.txt`)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from tan.core import dhcsr
from tan.core.flow_d_report import SKIPPED_RESET, write_failures
from tan.core.jlink_crash import touched_no_target

#: The events that decide a proof, in transcript order: an echoed command, a sign of a
#: `loadbin` whose echo was lost, a DHCSR word. Not anchored to the start of a line: a wrapper
#: may put its own text in front.
_EVENT = re.compile(
    r"J-Link>[ \t]*(?P<cmd>[A-Za-z]\w*)|(?P<load>'loadbin':|Downloading file)|" + dhcsr.WORD,
    re.I,
)
_ECHO = re.compile(r"J-Link>[ \t]*[A-Za-z]")
_RESET_ECHO = re.compile(r"J-Link>[ \t]*r[ \t]*\r?$", re.M)
#: What a write session prints only after its `loadbin` lines.
_AFTER_A_LOAD = re.compile(r"J-Link>[ \t]*(?:verifybin|savebin|RSetType)\b|Verify successful", re.I)
#: After one of these the core may run again, or J-Link may be attached to another core.
_ENDS_A_HALT = frozenset({"connect", "h", "halt", "r", "reset", "g", "go", "exit", "q"})
_HALTS = frozenset({"h", "halt"})
_BANNER = "SEGGER J-Link Commander"
_COMPLETED = "Script processing completed."
_HALT_TROUBLE = re.compile(r"could not be halted|failed to halt|not halted|could not find core", re.I)

#: `Verdict.reset`: was the reset at the end of the session sent?
RESET_SENT, RESET_NOT_SENT, RESET_UNKNOWN, RESET_NOT_PLANNED = (
    "sent", "not-sent", "unknown", "not-planned")


@dataclass(frozen=True)
class Verdict:
    """`facts` is the envelope's `jlink.haltBeforeWrite`. `problem` is what tan holds against
    the session; `None` when there is nothing, or only J-Link's own error."""

    facts: dict[str, Any]
    problem: str | None
    halt_failed: bool
    reset: str


def halt_proof(transcript: str) -> tuple[dict[str, Any], str | None]:
    """For a session that only halts: `(facts, why it is no proof)`."""
    value = None
    for event in _EVENT.finditer(transcript):
        command = (event["cmd"] or "").lower()
        if command in _ENDS_A_HALT and command not in ("exit", "q"):
            value = None
        elif event["word"]:
            value = int(event["word"], 16)
    facts = {"halted": dhcsr.proves_halt(value), "dhcsr": _hex(value)}
    return facts, None if facts["halted"] else _why(value, transcript)


def judge(
    script: str, stdout: str, stderr: str, success: bool, *,
    started: bool = True, timed_out: bool = False,
) -> Verdict:
    """Judge a write session. `started` is false when no J-Link process was ever started;
    `timed_out` when tan stopped waiting. Both streams count: a session that ran into the time
    limit has its whole output in `stderr`."""
    text = f"{stdout}\n{stderr}"
    value = last = None
    halt_sent = False
    loads: list[int | None] = []  # the DHCSR value in force at each `loadbin`
    first_load = len(text)
    for event in _EVENT.finditer(text):
        command = (event["cmd"] or "").lower()
        if event["word"]:
            value = last = int(event["word"], 16)
        elif event["load"] or command == "loadbin":
            first_load = min(first_load, event.start())
            loads.append(value)
        elif command in _ENDS_A_HALT:
            value = None
            halt_sent = halt_sent or command in _HALTS
    unproven = [v for v in loads if not dhcsr.proves_halt(v)]
    shown = unproven[0] if unproven else loads[-1] if loads else last
    halted = dhcsr.proves_halt(shown) and not unproven
    facts: dict[str, Any] = {
        "halted": halted, "dhcsr": _hex(shown), "resetSkipped": _skipped_resets(script, text)}

    problems = []
    halt_failed = not halted and bool(success or loads or halt_sent)
    if halt_failed:
        problems.append(_why(shown, text[:first_load]))
        if loads:
            problems.append("J-Link sent the write anyway")
    failures = write_failures(text)
    if failures:
        facts["writeFailures"] = list(failures)
        problems.append("J-Link reported a failed write: " + ", ".join(f"`{f}`" for f in failures))
    if not success or problems:
        nothing = not started or (not loads and not timed_out and _complete(stdout, stderr))
        facts["written"] = "nothing" if nothing else "unknown"
    return Verdict(
        facts, "; ".join(problems) or None, halt_failed,
        _reset_state(script, text, started, timed_out, _complete(stdout, stderr)))


def _hex(value: int | None) -> str | None:
    return None if value is None else f"0x{value:08X}"


def _why(value: int | None, text: str) -> str:
    said = next((ln.strip() for ln in text.splitlines() if _HALT_TROUBLE.search(ln)), None)
    return f"the core was not proven halted ({dhcsr.describe(value)}" + (
        f"; J-Link: {said}" if said else "") + ")"


def _complete(stdout: str, stderr: str) -> bool:
    """The output shows every J-Link start to its end, so a command without an echo was not
    sent; or J-Link died while it opened the probe."""
    text = f"{stdout}\n{stderr}"
    echoes = [m.start() for m in _ECHO.finditer(text)]
    if _AFTER_A_LOAD.search(text) and not re.search(r"J-Link>[ \t]*loadbin\b", text, re.I):
        return False  # the lines of the `loadbin` were lost
    return touched_no_target(stdout, stderr) or (
        bool(echoes)
        and text.count(_COMPLETED) >= max(1, text.count(_BANNER))
        and text.rfind(_COMPLETED) > echoes[-1]
    )


def _skipped_resets(script: str, text: str) -> dict[str, Any]:
    """J-Link prints one line per `loadbin` whose implicit reset it skipped. A missing line is
    "not proven", never a failure: the text can change between J-Link versions."""
    expected = sum(1 for ln in script.splitlines() if ln.lower().startswith("loadbin "))
    seen = text.count(SKIPPED_RESET)
    return {
        "loadbins": expected, "confirmed": seen,
        "state": "proven" if expected and seen >= expected else "not proven"}


def _reset_state(script: str, text: str, started: bool, timed_out: bool, complete: bool) -> str:
    if "r" not in (line.strip().lower() for line in script.splitlines()):
        return RESET_NOT_PLANNED
    if _RESET_ECHO.search(text):
        return RESET_SENT
    return RESET_NOT_SENT if not started or (complete and not timed_out) else RESET_UNKNOWN
