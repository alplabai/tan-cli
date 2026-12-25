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
from dataclasses import dataclass, replace
from typing import Any

from tan.core import dhcsr, watchdog
from tan.core.flow_d_report import SKIPPED_RESET, write_failures
from tan.core.flow_d_reset import RESET_COMMAND, RESET_TAIL
from tan.core.flow_d_sectors import PreChecks, judge_prechecks, last_step, new_data_checks
from tan.core.jlink_ending import session_end, starts
from tan.core.jlink_output import printed_version

#: The events that decide a proof, in transcript order: an echoed command, a sign of a
#: `loadbin` whose echo was lost, a DHCSR word. Not anchored to the start of a line: a wrapper
#: may put its own text in front.
_EVENT = re.compile(
    r"J-Link>[ \t]*(?P<cmd>[A-Za-z]\w*)|(?P<load>'loadbin':|Downloading file)|" + dhcsr.WORD,
    re.I,
)
_RESET_ECHO = re.compile(rf"J-Link>[ \t]*{RESET_COMMAND}[ \t]*\r?$", re.M)
#: What a write session prints only after its `loadbin` lines.
_AFTER_A_LOAD = re.compile(
    rf"J-Link>[ \t]*(?:verifybin|savebin|{RESET_TAIL[0].split()[0]})\b|Verify successful|"
    "Flash download:", re.I)
#: After one of these the core may run again, or J-Link may be attached to another core.
_ENDS_A_HALT = frozenset({"connect", "h", "halt", "r", "reset", "g", "go", "exit", "q"})
_HALTS = frozenset({"h", "halt"})
_HALT_TROUBLE = re.compile(r"could not be halted|failed to halt|not halted|could not find core", re.I)
#: V10.16's words when the script stops at a failed `h`. The other words of `_HALT_TROUBLE` do not
#: count: V9.74 prints them and goes on, and both versions print them after a normal reset.
_STOPPED_AT_HALT = re.compile(r"ERROR: Failed to halt core", re.I)
#: V9.74, see the module text. Other versions were not measured.
_IGNORES_FAILED_HALT = (9, 74)
_STOPS_AT_FAILED_HALT = (10, 16)
#: No connection to the probe or to the target.
_NO_CONNECTION = re.compile(
    r"(?:cannot|could not) connect to (?:the )?(?:target|core|CPU|probe|J-Link)\b|"
    r"could not open J-Link|connecting to target failed|failed to power up DAP", re.I)

#: `Verdict.reset`: was the reset at the end of the session sent?
RESET_SENT, RESET_NOT_SENT, RESET_UNKNOWN, RESET_NOT_PLANNED = (
    "sent", "not-sent", "unknown", "not-planned")


@dataclass(frozen=True)
class Verdict:
    """`facts` is the envelope's `jlink.haltBeforeWrite`. `problem` is what tan holds against
    the session; `None` when there is nothing, or only J-Link's own error. `may_run`: J-Link may
    still be writing (`tan.core.jlink_ending`)."""

    facts: dict[str, Any]
    problem: str | None
    halt_failed: bool
    reset: str
    may_run: bool
    #: J-Link found other data than tan had just read, before it wrote anything.
    old_data_changed: bool = False
    #: Nothing was written, because the check of the old data failed for another reason: J-Link's
    #: own words, or `""`.
    check_error: str | None = None
    #: J-Link wrote without the proof that the old data was still the same. Also true when it is not
    #: known whether it wrote, and a check of the old data failed.
    unchecked_write: bool = False
    #: `unchecked_write`, and J-Link found other data there: the write can have put the older copy
    #: back. Only a compare that finds no changed data beside the program shows it.
    overwrote: bool = False
    #: Another chip answered in the write session: the ID that the check before it read, and this one.
    other_chip: tuple[str, str] | None = None
    #: What the session shows about the watchdog of the old program. `None`: it did not touch one.
    watchdog: watchdog.Found | None = None

    @property
    def jlink_reset(self) -> str:
        """`jlink.reset` of a failed session, in agreement with `failedWrite.reset`."""
        return {RESET_NOT_SENT: "not-reached", RESET_NOT_PLANNED: "not-sent"}.get(
            self.reset, "unconfirmed")


def ignores_failed_halt(transcript: str) -> dict[str, str]:
    """`{"ignoresFailedHalt": version}` for a J-Link that is known (measured) to go on to `loadbin`
    after a failed `h`, else `{}`."""
    version = printed_version(transcript)
    if version is None or version[:2] != _IGNORES_FAILED_HALT:
        return {}
    return {"ignoresFailedHalt": "V{}.{}{}".format(*version)}


def stops_at_failed_halt(transcript: str) -> bool:
    """This J-Link is known (measured) to end the script at a failed `h`."""
    version = printed_version(transcript)
    return version is not None and version[:2] == _STOPS_AT_FAILED_HALT


def halt_proof(transcript: str, reads: int = 1) -> tuple[dict[str, Any], str | None]:
    """For a session that only halts, and reads DHCSR `reads` times after it: `(facts, why it is
    no proof)`. Every value must prove the halt."""
    values: list[int] = []
    for event in _EVENT.finditer(transcript):
        command = (event["cmd"] or "").lower()
        if command in _ENDS_A_HALT and command not in ("exit", "q"):
            values = []
        elif event["word"]:
            values.append(int(event["word"], 16))
    bad = [v for v in values if not dhcsr.proves_halt(v)]
    value = bad[0] if bad else values[-1] if values else None
    halted = len(values) >= reads and not bad
    facts = {"halted": halted, "dhcsr": _hex(value)}
    if halted:
        return facts, None
    if values and not bad:
        return facts, "DHCSR was not read again after the old data"
    return facts, _why(value, transcript)


def through_reads(transcript: str, reads: int) -> str | None:
    """The start of such a session, through the first `reads` DHCSR values after its halt. `None`
    when it does not have that many. What comes after them says nothing about this part."""
    count = 0
    for event in _EVENT.finditer(transcript):
        if (event["cmd"] or "").lower() in _ENDS_A_HALT:
            count = 0
        elif event["word"]:
            count += 1
            if count == reads:
                return transcript[: event.end()]
    return None


def judge(
    script: str, stdout: str, stderr: str, success: bool, *,
    returncode: int = 1, started: bool = True, timed_out: bool = False, ended: bool | None = None,
) -> Verdict:
    """Judge a write session; `started`, `timed_out` and `ended` are those of `session_end`. Both
    streams count: a session that ran into the time limit has its whole output in `stderr`."""
    text = f"{stdout}\n{stderr}"
    code = returncode if not success else 0
    shown_end = session_end(stdout, stderr, code, started=started, timed_out=timed_out)
    end = session_end(stdout, stderr, code, started=started, timed_out=timed_out, ended=ended)
    checks = judge_prechecks(script, text)
    #: False also when the output shows what follows a `loadbin`, but not the `loadbin`. The
    #: pre-checks of the old data are sent before it and do not count. With exit status 0, every
    #: command was sent, whatever the output shows.
    whole = end.whole and not success and not (
        _AFTER_A_LOAD.search(checks.rest)
        and not re.search(r"J-Link>[ \t]*loadbin\b", text, re.I))
    loads, last, halt_sent, first_load = _walk(text)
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
    problems += _end_problems(success, shown_end.ended, end.ended, starts(text))
    problems += _missing_checks(script, checks, facts, success, bool(loads))
    dog = watchdog.judge(script, text)
    problems += [dog.problem] if dog and dog.problem and (success or loads) else []
    if not success or problems:
        stopped = end.no_target or checks.stopped or _stopped_before_the_write(script, text, dog)
        nothing = whole and not loads and stopped and starts(text) < 2
        facts["written"] = "nothing" if nothing else "unknown"
    checked = facts.get("written") == "nothing" and not halt_failed
    unchecked = checks.passed < checks.expected and bool(
        loads or (checks.failed and facts.get("written") == "unknown"))
    return Verdict(
        facts, "; ".join(problems) or None, halt_failed, _reset_state(script, text, whole),
        not end.ended,
        old_data_changed=checked and checks.differs, check_error=checks.error if checked else None,
        unchecked_write=unchecked, overwrote=unchecked and checks.differs, watchdog=dog)


def on_another_chip(verdict: Verdict, known: str, seen: str) -> Verdict:
    """`verdict` for a write session that read the chip ID `seen` and not `known`. The old data is not
    that of this board, so a check of it that failed says nothing about a change."""
    nothing = verdict.facts.get("written") == "nothing" and not verdict.old_data_changed
    why = f"the write session read the chip ID {seen}, but the check before it read {known}"
    return replace(
        verdict, facts={**verdict.facts, "written": "nothing" if nothing else "unknown", "dpidr": seen},
        problem="; ".join(p for p in (why, verdict.problem) if p),
        old_data_changed=False, other_chip=(known, seen))


def _end_problems(success: bool, shown: bool, seen: bool, count: int) -> list[str]:
    """`shown`: the output has an end; a good write must have one also when tan has `seen` the end.
    `count`: how often J-Link was started."""
    if success and not shown:
        return ["J-Link's output of the write has no end"]
    if success and not seen:
        return ["tan could not see that J-Link has ended"]
    return [f"J-Link was started {count} times"] if count > 1 else []


def _stopped_before_the_write(script: str, text: str, dog: watchdog.Found | None) -> bool:
    """The last command that J-Link echoed is a step before the write, and J-Link shows that this
    step failed: the halt, the connection, or a line of the watchdog (`dog`, tan-cli#1754). When
    J-Link went on after a failure, or when a part of the output is lost, a later command can have
    written. `PreChecks.stopped` is the same rule for the checks of the old data."""
    if dog is not None and dog.stopped is not None:
        return True
    command, answer = last_step(text)
    word = command.partition(" ")[0].lower()
    if word in _HALTS:
        return bool(_STOPPED_AT_HALT.search(answer))
    steps = [line.partition(" ")[0].lower() for line in script.splitlines()]
    before = steps[: steps.index("connect") + 1] if "connect" in steps else []
    return word in before and bool(_NO_CONNECTION.search(answer))


def _missing_checks(
    script: str, checks: PreChecks, facts: dict[str, Any], success: bool, loaded: bool,
) -> list[str]:
    """The problems with J-Link's own checks of the old and the new data; counts them in
    `facts`."""
    problems = []
    if checks.expected:
        facts["oldDataChecks"] = {"passed": checks.passed, "expected": checks.expected}
    if checks.passed < checks.expected and (success or loaded):
        problems.append(
            f"J-Link confirmed only {checks.passed} of {checks.expected} old sectors before the "
            "write")
    new = new_data_checks(script, checks)
    facts["newDataChecks"] = {"passed": new.passed, "expected": new.expected}
    if success and new.passed < new.expected:
        problems.append(
            f"J-Link confirmed only {new.passed} of {new.expected} new files after the write")
    if new.failed:
        problems.append("J-Link reported `Verify failed` after the write had started")
    return problems


def _walk(text: str) -> tuple[list[int | None], int | None, bool, int]:
    """The DHCSR value in force at each `loadbin`, the last value, whether a halt was sent, and
    where the first `loadbin` is."""
    value = last = None
    halt_sent = False
    loads: list[int | None] = []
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
    return loads, last, halt_sent, first_load


def _hex(value: int | None) -> str | None:
    return None if value is None else f"0x{value:08X}"


def _why(value: int | None, text: str) -> str:
    said = next((ln.strip() for ln in text.splitlines() if _HALT_TROUBLE.search(ln)), None)
    return f"the core was not proven halted ({dhcsr.describe(value)}" + (
        f"; J-Link: {said}" if said else "") + ")"


def _skipped_resets(script: str, text: str) -> dict[str, Any]:
    """J-Link prints one line per `loadbin` whose implicit reset it skipped. A missing line is
    "not proven", never a failure: the text can change between J-Link versions."""
    expected = sum(1 for ln in script.splitlines() if ln.lower().startswith("loadbin "))
    seen = text.count(SKIPPED_RESET)
    return {
        "loadbins": expected, "confirmed": seen,
        "state": "proven" if expected and seen >= expected else "not proven"}


def _reset_state(script: str, text: str, whole: bool) -> str:
    if RESET_COMMAND not in (line.strip().lower() for line in script.splitlines()):
        return RESET_NOT_PLANNED
    if _RESET_ECHO.search(text):
        return RESET_SENT
    return RESET_NOT_SENT if whole else RESET_UNKNOWN
