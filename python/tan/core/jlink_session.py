# SPDX-License-Identifier: Apache-2.0
"""The one policy for a J-Link session (tan-cli#1693). Pure: no process, no file.

It names the kinds of session tan runs, sorts how a session ended, decides what follows
(done, stop, run it again) and words the result. `tan.commands.jlink_runner` starts the
J-Link program and applies this. `tan probe` and `tan reset` use it today; `ram-load` and
`mram-write` are here for the `tan flash` paths, which still have their own code.

The rule behind the table: a session that only reads may be repeated, a session that
changes the board may be repeated only when it is proven that it never reached the board
(`jlink_crash.crash_stage`), and nothing is repeated once the wrong chip or the M55-HP
answered.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Sequence

from tan.core.jlink_crash import BEFORE_TARGET, crash_stage, last_attempt_crashed
from tan.core.jlink_output import JlinkFacts, read, version_advice
from tan.core.probe_plan import dpidr_state
from tan.core.ram_run import ap_verdict

#: Always the first line of a script: a firmware update can make a cloned probe unusable.
SCRIPT_PREAMBLE = "exec DisableAutoUpdateFW\n"
RETRY_DELAY_S = 2.0


class Kind(StrEnum):
    IDENTIFY = "identify"
    READ = "read"
    RAM_LOAD = "ram-load"
    MRAM_WRITE = "mram-write"
    RESET = "reset"


class Outcome(StrEnum):
    OK = "ok"
    CRASHED_BEFORE_TARGET = "crashed-before-target"
    #: also a crash whose place is not known
    CRASHED_AFTER_TARGET = "crashed-after-target"
    TIMED_OUT = "timed-out"
    #: a probe tan had seen is not there (it may still be re-enumerating on USB)
    PROBE_LOST = "probe-lost"
    #: the visible probes are not the ones the selection was made from
    PROBE_CHANGED = "probe-changed"
    NO_PROBE = "no-probe"
    SEVERAL_PROBES = "several-probes"
    NO_TARGET_POWER = "no-target-power"
    CORE_UNREACHABLE = "core-unreachable"
    JLINK_MISSING = "jlink-missing"
    #: it failed for a reason this module does not name
    FAILED = "failed"


class Cause(StrEnum):
    """`data.connection.cause`; `null` when nothing failed or the reason is not one of these."""

    NO_PROBE = "no-probe"
    SEVERAL_PROBES = "several-probes"
    PROBE_LOST = "probe-lost"
    NO_TARGET_POWER = "no-target-power"
    CORE_UNREACHABLE = "core-unreachable"
    WRONG_CHIP = "wrong-chip"
    JLINK_CRASHED = "jlink-crashed"
    TIMED_OUT = "timed-out"
    JLINK_MISSING = "jlink-missing"


class Step(StrEnum):
    DONE = "done"
    STOP = "stop"
    RETRY = "retry"
    #: identify the board again, and repeat only when that passes
    IDENTIFY_THEN_RETRY = "identify-then-retry"


class Identity(StrEnum):
    """What a transcript shows that rules out any repeat."""

    WRONG_CHIP = "wrong-chip"
    HP_CORE = "hp-core"


_CAUSES = {
    Outcome.CRASHED_BEFORE_TARGET: Cause.JLINK_CRASHED,
    Outcome.CRASHED_AFTER_TARGET: Cause.JLINK_CRASHED,
    Outcome.TIMED_OUT: Cause.TIMED_OUT,
    Outcome.PROBE_LOST: Cause.PROBE_LOST,
    Outcome.PROBE_CHANGED: Cause.PROBE_LOST,
    Outcome.NO_PROBE: Cause.NO_PROBE,
    Outcome.SEVERAL_PROBES: Cause.SEVERAL_PROBES,
    Outcome.NO_TARGET_POWER: Cause.NO_TARGET_POWER,
    Outcome.CORE_UNREACHABLE: Cause.CORE_UNREACHABLE,
    Outcome.JLINK_MISSING: Cause.JLINK_MISSING,
}

_TRANSIENT = frozenset({
    Outcome.CRASHED_BEFORE_TARGET, Outcome.CRASHED_AFTER_TARGET, Outcome.TIMED_OUT,
    Outcome.PROBE_LOST,
})
_UNTOUCHED = frozenset({Outcome.CRASHED_BEFORE_TARGET})
#: kind -> (the outcomes that may be repeated, tries in all)
_REPEAT: dict[Kind, tuple[frozenset[Outcome], int]] = {
    Kind.IDENTIFY: (_TRANSIENT, 3),
    Kind.READ: (_TRANSIENT, 3),
    Kind.RAM_LOAD: (_UNTOUCHED, 3),
    Kind.MRAM_WRITE: (_UNTOUCHED, 2),
    Kind.RESET: (frozenset(), 1),
}
#: Seconds. A test bench's wrapper alone takes 39 to 50 s before J-Link starts
#: (docs/reset.md), so the short sessions get 180. The write limits are long because
#: stopping a write half way is worse than waiting.
_TIME_LIMIT_S = {
    Kind.IDENTIFY: 180.0, Kind.READ: 300.0, Kind.RAM_LOAD: 900.0, Kind.MRAM_WRITE: 900.0,
    Kind.RESET: 180.0,
}


def time_limit_s(kind: Kind) -> float:
    return _TIME_LIMIT_S[kind]


def cause_of(outcome: Outcome, identity: Identity | None = None) -> Cause | None:
    if outcome is Outcome.OK:
        return None
    return Cause.WRONG_CHIP if identity is Identity.WRONG_CHIP else _CAUSES.get(outcome)


def next_step(
    kind: Kind, outcome: Outcome, tries: int, *, identity: Identity | None = None,
    halts: bool = False, stopped: bool = True,
) -> Step:
    """What follows a session's `tries`-th attempt.

    `halts`: the session also halts the core (`tan probe regs`), so it is repeated only
    when it never reached the target. `stopped` is `False` when a timed-out J-Link could
    not be killed: it still holds the probe, so a second one must not start."""
    if outcome is Outcome.OK:
        return Step.DONE
    allowed, limit = _REPEAT[kind]
    if halts:
        allowed &= _UNTOUCHED
    if identity is not None or not stopped or outcome not in allowed or tries >= limit:
        return Step.STOP
    return Step.IDENTIFY_THEN_RETRY if kind is Kind.MRAM_WRITE else Step.RETRY


def write_state(kind: Kind, outcomes: Sequence[Outcome]) -> str | None:
    """For an MRAM write, from every attempt that was started: `done`, `not-started` (each
    one is proven to have ended before the target) or `unknown`. `None` for other kinds."""
    if kind is not Kind.MRAM_WRITE:
        return None
    if outcomes and outcomes[-1] is Outcome.OK:
        return "done"
    return "not-started" if all(o in _UNTOUCHED for o in outcomes) else "unknown"


# ── judging a transcript ────────────────────────────────────────────────────

#: Below this the target counts as unpowered; J-Link itself needs 1.2 V on VTref.
MIN_VTREF_V = 1.0


def unpowered(facts: JlinkFacts) -> bool:
    return facts.volts is not None and facts.volts < MIN_VTREF_V


def failure_in(facts: JlinkFacts, *, probe_seen: bool) -> Outcome:
    """Why a failed session failed, from what J-Link printed."""
    if facts.probe_error:
        return Outcome.PROBE_LOST if probe_seen else Outcome.NO_PROBE
    if unpowered(facts):
        return Outcome.NO_TARGET_POWER
    if facts.connect_error or facts.core_error:
        return Outcome.CORE_UNREACHABLE
    return Outcome.FAILED


def classify(
    stdout: str, stderr: str, returncode: int, *, started: bool = True, timed_out: bool = False,
    problem: str | None = None, probe_seen: bool = True,
) -> Outcome:
    """How one attempt ended. `problem` is the caller's own objection to an exit-0 session."""
    if not started:
        return Outcome.JLINK_MISSING
    if timed_out:
        return Outcome.TIMED_OUT
    if last_attempt_crashed(returncode):
        before = crash_stage(stdout, returncode, stderr) == BEFORE_TARGET
        return Outcome.CRASHED_BEFORE_TARGET if before else Outcome.CRASHED_AFTER_TARGET
    if returncode == 0 and problem is None:
        return Outcome.OK
    return failure_in(read(f"{stdout}\n{stderr}"), probe_seen=probe_seen)


def identity_in(facts: JlinkFacts, expected_dpidr: str | None) -> Identity | None:
    """The wrong SW-DP ID, or the M55-HP's access port, in a transcript (also a cut one)."""
    if dpidr_state(expected_dpidr, facts.dpidr) == "mismatch":
        return Identity.WRONG_CHIP
    return Identity.HP_CORE if ap_verdict(facts.attached) == "hp" else None


# ── what is sent ────────────────────────────────────────────────────────────

#: The option that names the script file. SEGGER documents `-CommandFile` today;
#: `-CommanderScript` is the older name, which every version tan was tested with accepts.
SCRIPT_OPTION = "-CommanderScript"


def full_script(script: str) -> str:
    return SCRIPT_PREAMBLE + script


def session_argv(options: Sequence[str] = ()) -> list[str]:
    """The command line for `options`, up to the script path that follows: always with
    `-NoGui 1`, so that J-Link never waits on a dialog nobody sees."""
    return ["JLinkExe", "-NoGui", "1", *options, SCRIPT_OPTION]


# ── the result ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Attempt:
    """One row of `data.connection.attempts`."""

    session: str
    kind: Kind
    attempt: int
    outcome: Outcome
    returncode: int | None

    def as_dict(self) -> dict[str, Any]:
        return {"session": self.session, "kind": self.kind.value, "attempt": self.attempt,
                "outcome": self.outcome.value, "returncode": self.returncode}


_NOTHING = read("")


@dataclass(frozen=True)
class SessionResult:
    kind: Kind
    outcome: Outcome
    cause: Cause | None
    #: every attempt, the probe checks before each one included
    attempts: tuple[Attempt, ...]
    transcript_path: str | None
    #: what each started attempt proved; empty when the probe check refused the first
    seen: tuple[JlinkFacts, ...] = ()
    returncode: int | None = None
    #: why the session failed, in J-Link's or the caller's words
    problem: str | None = None
    #: the probe check refused the last attempt, so J-Link did not run the script for it
    refused: bool = False
    stopped: bool = True
    write_state: str | None = None
    #: monotonic clock when the last started attempt ended
    ended_at: float | None = None
    limit_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.OK

    @property
    def facts(self) -> JlinkFacts:
        """The last started attempt's; all unset when none was started."""
        return self.seen[-1] if self.seen else _NOTHING

    def message(self) -> str | None:
        """The two sentences for the user, or `None` when the cause has no name."""
        if self.cause is None:
            return None
        return explain(self.cause, self)


def _tries(result: SessionResult) -> str:
    n = result.attempts[-1].attempt if result.attempts else 1
    return f" on each of {n} tries" if n > 1 else ""


def _after_unknown(result: SessionResult) -> str | None:
    """The next step when a session that changes the board ended at an unknown point."""
    if result.refused:
        return None
    if result.kind is Kind.RESET and result.outcome is not Outcome.CRASHED_BEFORE_TARGET:
        return ("The reset pulse may already have been sent and tan does not send it twice, so "
                "check the board before you run the command again.")
    if result.write_state == "unknown":
        return ("The write state is unknown and tan does not write twice, so read the memory "
                "back before you run the command again.")
    return None


def _crashed(result: SessionResult) -> str:
    code = f" (exit {result.returncode})" if result.returncode is not None else ""
    advice = version_advice(result.facts.version)
    after = _after_unknown(result) or (
        f"{advice}." if advice else
        "Run the command again, and update the J-Link software if it keeps crashing.")
    return f"The J-Link program crashed{code}{_tries(result)}. {after}"


def _timed_out(result: SessionResult) -> str:
    if not result.stopped:
        return (f"The J-Link program did not finish within {result.limit_s:.0f} s and tan could "
                "not stop it, so it may still hold the probe. End the J-Link process, then run "
                "the command again.")
    after = _after_unknown(result) or "Unplug the probe, plug it in and run the command again."
    return (f"The J-Link program did not finish within {result.limit_s:.0f} s{_tries(result)} "
            f"and tan stopped it. {after}")


def no_power(facts: JlinkFacts) -> str:
    return (f"The probe works, but the board has no power (target voltage {facts.volts:.1f} V). "
            "Switch the board on and run the command again.")


SENTENCES = {
    Cause.NO_PROBE: "No J-Link probe was found. Connect the probe over USB and run the command "
                    "again.",
    Cause.SEVERAL_PROBES: "Several J-Link probes are connected and tan cannot tell which one to "
                          "use. Choose one with --probe-usb-path or --probe-serial.",
    Cause.PROBE_LOST: "The J-Link probe is no longer on USB. Check its cable and run the command "
                      "again.",
    Cause.CORE_UNREACHABLE: "The probe works, but it cannot connect to the core. Check the debug "
                            "cable, reset the board and run the command again.",
    Cause.WRONG_CHIP: "The chip that answered is not the expected one. Choose the right board with "
                      "--probe-usb-path or --probe-serial and run the command again.",
    Cause.JLINK_MISSING: "The J-Link program was not found or could not be started (tan looks at "
                         "--jlink, TAN_JLINK, PATH and the SEGGER install folders, never in the "
                         "project's .venv). Install the SEGGER J-Link software, or name the "
                         "program with --jlink.",
}


def explain(cause: Cause, result: SessionResult) -> str:
    """One sentence with the cause, one with the next step."""
    if cause is Cause.JLINK_CRASHED:
        return _crashed(result)
    if cause is Cause.TIMED_OUT:
        return _timed_out(result)
    if cause is Cause.NO_TARGET_POWER:
        return no_power(result.facts)
    return SENTENCES[cause]
