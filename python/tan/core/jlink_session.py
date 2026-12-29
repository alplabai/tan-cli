# SPDX-License-Identifier: Apache-2.0
"""The one policy for a J-Link session (tan-cli#1693). Pure: no process, no file.

It names the kinds of session tan runs, sorts how a session ended, decides what follows
(done, stop, run it again) and words the result. `tan.commands.jlink_runner` applies this for
`tan probe`, `tan reset`, `tan doctor` and `tan flash --ram`.

The other sessions that only read or halt repeat in `jlink_runner.tried`. How often tan may repeat a session
that only reads or halts is only here: `next_step`, and `most` for the cases of `Again`.
`tests/gates/test_only_one_jlink_owner.py` names what is not in `jlink_runner`. The MRAM write of `tan flash`
runs in `jlink_detached`, not as `mram-write`.

The rule behind the table: a session that sends `connect` can reset the board, so it is repeated only when
it is proven that it never reached the board: a crash (`jlink_crash.crash_stage`) or a hang
(`Outcome.HUNG_BEFORE_TARGET`). A session without `connect` only reads and may be repeated after any crash.
A reset pulse and an MRAM write are never repeated (`flash_sector_guard.SectorGuard.write` has the one case
in which a second write session follows one that wrote nothing), and nothing is repeated once the wrong
chip, the M55-HP or another probe answered.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Sequence

from tan.core.jlink_crash import (
    BEFORE_TARGET, WRAPPER_ALL_CRASHED, crash_stage, last_attempt_crashed, status_text,
    touched_no_target,
)
from tan.core.jlink_output import JlinkFacts, commands, may_hang, read, version_advice, version_text
from tan.core.jlink_probe import HANDSHAKE_PREFIX, parse_handshakes
from tan.core.probe_plan import dpidr_state
from tan.core.probe_regs import NO_TARGET_OUTPUT
from tan.core.jlink_words import Rerun, Words, sentences
from tan.core.ram_run import ap_verdict

#: Always the first line of a script: a firmware update can make a cloned probe unusable.
SCRIPT_PREAMBLE = "exec DisableAutoUpdateFW\n"
RETRY_DELAY_S = 2.0


class Kind(StrEnum):
    IDENTIFY = "identify"
    #: `tan probe identify --attach`: it sends `connect`, which can reset the board
    ATTACH = "attach"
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
    #: tan ended it early: no sign of the target, and no proof that it was not reached
    HUNG = "jlink-hung"
    #: the same with that proof: the output ends while J-Link opens the probe (and, as an extra
    #: condition, nothing used the probe on USB for `IDLE_S` before tan stopped J-Link)
    HUNG_BEFORE_TARGET = "hung-before-target"
    #: neither the USB list nor J-Link's own shows the probe any more (it may be re-enumerating)
    PROBE_LOST = "probe-lost"
    #: the probe is there, but J-Link could not open it
    PROBE_NOT_OPENED = "probe-not-opened"
    #: J-Link would open, or has opened, another probe than the one tan checked
    PROBE_CHANGED = "probe-changed"
    PROBE_BUSY = "probe-busy"
    NO_PROBE = "no-probe"
    SEVERAL_PROBES = "several-probes"
    NO_TARGET_POWER = "no-target-power"
    CORE_UNREACHABLE = "core-unreachable"
    #: J-Link refused `exec DisableAutoUpdateFW`
    FIRMWARE_BLOCK_FAILED = "firmware-block-failed"
    JLINK_NOT_STARTED = "jlink-not-started"
    #: nothing was started, because a J-Link of an earlier session may still run
    JLINK_NOT_STOPPED = "jlink-not-stopped"
    #: the job's `identify` step did not confirm the board, so nothing was started
    NOT_IDENTIFIED = "not-identified"
    #: it failed for a reason this module does not name
    FAILED = "failed"


class Cause(StrEnum):
    """`data.connection.cause`; `null` when nothing failed or tan does not know the reason."""

    NO_PROBE = "no-probe"
    SEVERAL_PROBES = "several-probes"
    PROBE_LOST = "probe-lost"
    PROBE_NOT_OPENED = "probe-not-opened"
    PROBE_CHANGED = "probe-changed"
    PROBE_BUSY = "probe-busy"
    NO_TARGET_POWER = "no-target-power"
    CORE_UNREACHABLE = "core-unreachable"
    #: the probe works, but the read of the SW-DP ID gave none: no board, no power or a bad cable
    CHIP_NOT_ANSWERING = "chip-not-answering"
    WRONG_CHIP = "wrong-chip"
    JLINK_CRASHED = "jlink-crashed"
    TIMED_OUT = "timed-out"
    JLINK_HUNG = "jlink-hung"
    FIRMWARE_BLOCK_FAILED = "firmware-block-failed"
    #: there is a J-Link program, but the system could not start it
    JLINK_NOT_STARTED = "jlink-not-started"
    JLINK_NOT_STOPPED = "jlink-not-stopped"
    NOT_IDENTIFIED = "not-identified"
    #: tan found no J-Link program
    JLINK_MISSING = "jlink-missing"


class Step(StrEnum):
    DONE = "done"
    STOP = "stop"
    RETRY = "retry"


class Identity(StrEnum):
    """What a transcript shows that rules out any repeat."""

    WRONG_CHIP = "wrong-chip"
    HP_CORE = "hp-core"


_UNTOUCHED = frozenset({Outcome.CRASHED_BEFORE_TARGET, Outcome.HUNG_BEFORE_TARGET})
_CRASHES = frozenset({Outcome.CRASHED_BEFORE_TARGET, Outcome.CRASHED_AFTER_TARGET})
_HANGS = frozenset({Outcome.HUNG, Outcome.HUNG_BEFORE_TARGET})
#: outcome -> tries in all, where the kind allows a repeat
_TRIES = {
    Outcome.CRASHED_BEFORE_TARGET: 3, Outcome.CRASHED_AFTER_TARGET: 3,
    Outcome.TIMED_OUT: 2, Outcome.HUNG: 2, Outcome.HUNG_BEFORE_TARGET: 2,
    Outcome.PROBE_LOST: 2, Outcome.PROBE_NOT_OPENED: 2,
}
#: kind -> the outcomes that may be repeated
_REPEAT: dict[Kind, frozenset[Outcome]] = {
    Kind.IDENTIFY: frozenset(_TRIES),
    Kind.ATTACH: _UNTOUCHED,
    Kind.READ: _UNTOUCHED,
    Kind.RAM_LOAD: _UNTOUCHED,
    Kind.MRAM_WRITE: frozenset(),
    Kind.RESET: frozenset(),
}


class Again(StrEnum):
    """Why a session that only reads or halts runs again in `jlink_runner.tried`."""

    #: by `next_step`, or one of the next two: then the numbers there count, and this is the most
    CRASHED_OR_HUNG = "crashed-or-hung"
    #: the chip ID check, after any crash: it sends no `connect`, so it cannot reset the board
    CHIP_ID_CRASHED = "chip-id-crashed"
    #: a read-back after a good write, after any crash: the program on the board is complete
    READ_BACK_CRASHED = "read-back-crashed"
    #: a session that halts the core, when only the halt failed. A program that locks up right after
    #: every reset cannot always be halted (DHCSR changes between 0x03190001 and 0x03110001), but often
    #: enough.
    NO_HALT = "no-halt"
    #: a session that reads the state of the core, when only a value of DHCSR was no real one. While a program
    #: restarts all the time, single reads gave 0 (seen with V10.16). That fits a read that falls into a
    #: restart, but it is not proven.
    NO_STATE = "no-state"
    #: the halt check before a write, when only its read of the boot list failed: once more without that read
    LIST_UNREAD = "list-unread"


_MOST = {Again.CRASHED_OR_HUNG: 3, Again.CHIP_ID_CRASHED: 3, Again.READ_BACK_CRASHED: 2, Again.NO_HALT: 3,
         Again.NO_STATE: 3, Again.LIST_UNREAD: 2}


def most(case: Again) -> int:
    """How often such a session runs in all."""
    return _MOST[case]


#: The slowest start of J-Link on record, on a host with a USB fault (docs/reset.md). The slowest
#: good session on a loaded computer took 19.662 s in all.
SLOWEST_START_S = 49.0
#: Seconds without any output after which a J-Link that shows no sign of the target counts as hung:
#: 1.5 times the slowest start. V9.74 hung twice, right after its `S/N:` line.
HANG_LIMIT_S = 75.0
#: The same while J-Link still uses the probe on USB.
BUSY_LIMIT_S = 180.0
#: The time between two looks at the output and the USB traffic. In a recorded hang the number of
#: transfers stayed the same for 400 s; in a good session that sleeps it does so too.
IDLE_S = 5.0
#: The sessions that are ended then. A RAM load that is cut off leaves nothing permanent behind. A
#: reset pulse and an MRAM write are never ended early: the pulse could leave the board in reset.
#: The MRAM writes of `tan flash` do not run here but in `tan.commands.jlink_detached`: without a
#: time limit, and so that they go on when tan ends.
ENDED_WHEN_HUNG = frozenset({Kind.ATTACH, Kind.READ, Kind.RAM_LOAD})
#: Seconds. An ID session never needs longer than a start does; a hang, the stopping, the recovery
#: and one repeat then end within 120 s. The sessions that connect get more, and the writes most,
#: because stopping a write half way is worse than waiting.
_TIME_LIMIT_S = {
    Kind.IDENTIFY: HANG_LIMIT_S, Kind.ATTACH: 180.0, Kind.READ: 300.0, Kind.RAM_LOAD: 900.0,
    Kind.MRAM_WRITE: 900.0, Kind.RESET: 180.0,
}
#: For the probe check, the SW-DP check and that one's probe check beside a long session, with
#: their repeats.
_CHECKS_S = 540.0
#: All sessions, probe checks and waits of one command together.
COMMAND_LIMIT_S = 900.0
#: With less than this left nothing is started: a wrapper needs up to 50 s.
MIN_START_S = 60.0
#: Sessions that change the board. Stopping one half way can leave it in a bad state, so their
#: time limit is never shortened to the time the command has left. (`ENDED_WHEN_HUNG` ends a RAM
#: load that shows no sign of the target.)
NEVER_CUT = frozenset({Kind.RAM_LOAD, Kind.MRAM_WRITE, Kind.RESET})
#: After tan stopped a J-Link, nothing is started until the probe has been on USB for
#: `STABLE_POLLS` looks in a row, and at most `RECOVERY_POLLS` looks are taken. When tan did not see
#: it leave, it can still do so until `SETTLED_S` after the stop. Recorded: a J-Link
#: stopped while it read memory made the probe restart in 3 of 4 cases. It left USB up to about
#: 3 s later (9 stops, all while J-Link only read), for 1 to 2 s, and the slowest recovery took 5.5 s.
#: So `SETTLED_S` has a margin, and a probe that leaves just before it still has time to come back.
RECOVERY_POLL_S = 0.25
STABLE_POLLS = 13
RECOVERY_POLLS = 64
SETTLED_S = 10.0
#: The wait where tan cannot see the probe on USB.
BLIND_WAIT_S = 10.0


def time_limit_s(kind: Kind) -> float:
    return _TIME_LIMIT_S[kind]


def command_limit_s(session_limit_s: float) -> float:
    """The limit of a command with such a session: a session with a longer limit of its own
    (a large dump) also needs room for its probe check, the SW-DP check and that one's."""
    return max(COMMAND_LIMIT_S, session_limit_s + _CHECKS_S)


def needed_s(kind: Kind, limit_s: float, work_s: float = 0.0) -> float:
    """The time a session must still have when it starts: for `NEVER_CUT` its whole limit."""
    return limit_s if kind in NEVER_CUT else MIN_START_S + work_s


def cause_of(outcome: Outcome, identity: Identity | None = None) -> Cause | None:
    if outcome in (Outcome.OK, Outcome.FAILED):
        return Cause.WRONG_CHIP if identity is Identity.WRONG_CHIP and outcome is not Outcome.OK else None
    if identity is Identity.WRONG_CHIP and outcome is not Outcome.PROBE_CHANGED:
        return Cause.WRONG_CHIP
    if outcome in _HANGS:
        return Cause.JLINK_HUNG
    return Cause.JLINK_CRASHED if outcome in _CRASHES else Cause(outcome.value)


def connects(script: str) -> bool:
    return any(line.strip().lower() == "connect" for line in script.splitlines())


def next_step(
    kind: Kind, outcome: Outcome, tries: int, *, identity: Identity | None = None,
    connects: bool = False, reset_seen: bool = False, stopped: bool = True,
) -> Step:
    """What follows a session's `tries`-th attempt.

    `connects`: the script sends `connect`, whatever its kind. `reset_seen`: J-Link fell back
    to connect under reset. `stopped` is `False` when a part of J-Link may still run: it
    would still hold the probe, so a second one must not start."""
    if outcome is Outcome.OK:
        return Step.DONE
    allowed = _REPEAT[kind] & _UNTOUCHED if connects else _REPEAT[kind]
    barred = identity is not None or reset_seen or not stopped
    if barred or outcome not in allowed or tries >= _TRIES[outcome]:
        return Step.STOP
    return Step.RETRY


_WRITES = (Kind.RAM_LOAD, Kind.MRAM_WRITE)


def missing_checks(
    kind: Kind, *, probe_check: bool, expected_dpidr: bool, identify: bool, check: bool) -> list[str]:
    """What a job that changes the board lacks. Such a job is refused before any start."""
    needed = {"a probe check": probe_check}
    if kind in _WRITES:
        needed |= {"an expected SW-DP ID": expected_dpidr, "an identify step": identify,
                   "a check of the output": check}
    elif kind is not Kind.RESET:
        return []
    return [name for name, there in needed.items() if not there]


def unproven(
    kind: Kind, facts: JlinkFacts, *, expected_dpidr: str | None, wrapped: bool
) -> list[str]:
    """What a session that changes the board does not show about which board that was.
    `wrapped`: a wrapper binds the probe, and it names the USB port in every session."""
    if kind not in (*_WRITES, Kind.RESET):
        return []
    lines = {"`S/N:` line": not facts.serials,
             f"`{HANDSHAKE_PREFIX}` line of the wrapper":
                 wrapped and not parse_handshakes(facts.text),
             "SW-DP ID": kind in _WRITES and expected_dpidr is not None and not facts.dp_ids}
    return [f"no {name}" for name, missing in lines.items() if missing]


def board_problem(kind: Kind, identity: Identity | None, missing: Sequence[str]) -> str | None:
    """Why a write that J-Link ended well still failed: another board answered, or, for a RAM
    load, tan cannot tell which one did. An MRAM write that is not proven is not repeated and
    its state stays `unknown` (`write_state`)."""
    if kind in _WRITES and identity is Identity.WRONG_CHIP:
        return "another SW-DP ID than the expected one answered"
    if kind is Kind.RAM_LOAD and missing:
        return f"the output of J-Link has {', '.join(missing)}, so the board is not proven"
    return None


def write_state(kind: Kind, outcomes: Sequence[Outcome], *, read_back: bool = False) -> str | None:
    """For an MRAM write, from every attempt: `not-started` (J-Link never started, or is
    proven to have ended before the target), `done` (`read_back`: a separate read of the
    memory matched, and the output proves which board it was) or `unknown`. `None` for other
    kinds."""
    if kind is not Kind.MRAM_WRITE:
        return None
    if all(o in _UNTOUCHED or o is Outcome.JLINK_NOT_STARTED for o in outcomes):
        return "not-started"
    return "done" if outcomes[-1] is Outcome.OK and read_back else "unknown"


# ── judging a transcript ────────────────────────────────────────────────────

#: Below this the target counts as unpowered; J-Link itself needs 1.2 V on VTref.
MIN_VTREF_V = 1.0


def unpowered(facts: JlinkFacts) -> bool:
    return facts.volts is not None and facts.volts < MIN_VTREF_V


def failure_in(facts: JlinkFacts, *, probe_seen: bool, no_core: bool = False) -> Outcome:
    """Why a failed session failed, from what J-Link printed. `no_core`: see `lacks_core`."""
    if facts.probe_busy:
        return Outcome.PROBE_BUSY
    if facts.probe_error:
        if not probe_seen:
            return Outcome.NO_PROBE
        return Outcome.PROBE_LOST if facts.no_emulator else Outcome.PROBE_NOT_OPENED
    if unpowered(facts):
        return Outcome.NO_TARGET_POWER
    if facts.connect_error or facts.core_error or no_core:
        return Outcome.CORE_UNREACHABLE
    return Outcome.FAILED


def lacks_core(kind: Kind, facts: JlinkFacts) -> bool:
    """An attach session ran to its end and shows no attached core: the attach failed, however
    J-Link words it and although it exits 0."""
    return kind is Kind.ATTACH and facts.completed and facts.attached is None


def classify(
    stdout: str, stderr: str, returncode: int, *, started: bool = True, timed_out: bool = False,
    hung: bool = False, idle: bool = False, problem: str | None = None, probe_seen: bool = True,
    no_core: bool = False,
) -> Outcome:
    """How one attempt ended. `hung`: tan ended it without a sign of the target, and `idle`: nothing
    used the probe on USB just before that. The output is judged once more here, because J-Link
    can go on between tan's last look and the stop. `problem` is the caller's own objection to an
    exit-0 session."""
    if not started:
        return Outcome.JLINK_NOT_STARTED
    facts = read(f"{stdout}\n{stderr}")
    if facts.firmware_block_error:
        return Outcome.FIRMWARE_BLOCK_FAILED
    if hung:
        proven = idle and touched_no_target(stdout, stderr)
        return Outcome.HUNG_BEFORE_TARGET if proven else Outcome.HUNG
    if timed_out:
        return Outcome.TIMED_OUT
    if last_attempt_crashed(returncode):
        before = crash_stage(stdout, returncode, stderr) == BEFORE_TARGET
        return Outcome.CRASHED_BEFORE_TARGET if before else Outcome.CRASHED_AFTER_TARGET
    if returncode == 0 and problem is None:
        return Outcome.OK
    return failure_in(facts, probe_seen=probe_seen, no_core=no_core)


def identity_in(facts: JlinkFacts, expected_dpidr: str | None) -> Identity | None:
    """The wrong SW-DP ID, or the M55-HP's access port, in a transcript (also a cut one)."""
    if any(dpidr_state(expected_dpidr, found) == "mismatch" for found in facts.dp_ids):
        return Identity.WRONG_CHIP
    return Identity.HP_CORE if ap_verdict(facts.attached) == "hp" else None


# ── what is sent ────────────────────────────────────────────────────────────

#: The option that names the script file. SEGGER documents `-CommandFile` today;
#: `-CommanderScript` is the older name, which every version tan was tested with accepts.
SCRIPT_OPTION = "-CommanderScript"
#: The only options a job may add, each with one value. Any other one could open another
#: probe or run another script in front of `SCRIPT_PREAMBLE`.
ALLOWED_OPTIONS = ("-device", "-if", "-speed", "-ExitOnError")


def full_script(script: str) -> str:
    return SCRIPT_PREAMBLE + script


def session_argv(options: Sequence[str] = ()) -> list[str]:
    """The command line for `options`, up to the script path that follows: always with
    `-NoGui 1`, so that J-Link never waits on a dialog nobody sees."""
    names, values = options[::2], options[1::2]
    if len(names) != len(values) or any(n not in ALLOWED_OPTIONS for n in names) or any(
            v.startswith("-") for v in values):
        raise ValueError(f"J-Link options {list(options)} are not from the fixed list "
                         f"{', '.join(ALLOWED_OPTIONS)}")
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
    #: how often J-Link started in this attempt: a wrapper may repeat it by itself, and a probe
    #: check that ended at the USB list has 0
    starts: int = 1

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
    #: the same attempts as they ended: exit status, stdout and stderr apart
    outputs: tuple[Any, ...] = ()
    returncode: int | None = None
    #: why the session failed, in J-Link's or the caller's words
    problem: str | None = None
    #: tan's own message, where it can say more than the sentence for the cause
    words: str | None = None
    #: tan stopped before the last attempt, so J-Link did not run the script for it
    refused: bool = False
    #: `False`: a part of J-Link is known to run on, or tan cannot tell
    stopped: bool = True
    #: `stopped` rests on a complete look; without one a program that left J-Link's process
    #: group could still run
    certain: bool = True
    #: tan stopped J-Link, or a part of it that was left behind
    killed: bool = False
    #: what the output of a session that changes the board does not show (`unproven`)
    missing: tuple[str, ...] = ()
    write_state: str | None = None
    #: monotonic clock when the last started attempt ended
    ended_at: float | None = None
    limit_s: float = 0.0
    #: the J-Link program
    program: str = ""
    #: the script as last sent; `None` when none was
    script: str | None = None
    #: an answer to `exec DisableAutoUpdateFW` that tan does not know, from any start so far
    firmware_doubt: str | None = None

    @property
    def ok(self) -> bool:
        """An MRAM write also needs its proof (`write_state`)."""
        return self.outcome is Outcome.OK and (
            self.kind is not Kind.MRAM_WRITE or self.write_state == "done")

    @property
    def tried(self) -> tuple[Outcome, ...]:
        """How each attempt of the session itself ended, in the order of `outputs`."""
        return tuple(a.outcome for a in self.attempts if not a.session.startswith(CHECK_BEFORE))

    @property
    def facts(self) -> JlinkFacts:
        """The last started attempt's; all unset when none was started."""
        return self.seen[-1] if self.seen else _NOTHING

    def message(self) -> str | None:
        """What is wrong and what to do next, or `None` when the cause has no name."""
        if self.words is not None:
            return self.words
        if self.outcome is Outcome.OK and not self.ok:
            return _unproven_write(self)
        return None if self.cause is None else explain(self.cause, self)


def exit_text(returncode: int | None) -> str:
    """`exit 139`, and a Windows status in hex, the way Windows documents it."""
    return f"exit {returncode if returncode is None else status_text(returncode)}"


def _tries(result: SessionResult) -> str:
    """` on each of 2 tries` only when they all ended the same way."""
    last = result.attempts[-1] if result.attempts else None
    # Counted, because `attempt` goes on when the caller repeats a session (`Job.first_try`).
    ends = [_how(a) for a in result.attempts if last is not None and a.session == last.session]
    if len(ends) < 2:
        return ""
    return f" {'on each' if len(set(ends)) == 1 else 'in the last'} of {len(ends)} tries"


def _after_change(result: SessionResult) -> str | None:
    """The next step when a session that changes the board did not end well."""
    if result.refused:
        return None
    if result.kind is Kind.RESET:
        sent = commands(result.facts.text)
        if "r1" not in sent and ("r0" in sent or result.outcome is Outcome.TIMED_OUT):
            return MAYBE_IN_RESET
        if "r0" not in sent:
            return ("No reset command was seen in the output of J-Link, so run the command again.")
        return ("The reset pulse may already have been sent and tan does not send it twice, so "
                "check the board before you run the command again.")
    if result.write_state == "unknown":
        return ("The write state is unknown and tan does not write twice, so read the memory "
                "back before you run the command again.")
    return None


def _unproven_write(result: SessionResult) -> str:
    """J-Link reported no error for an MRAM write, but nothing proves it."""
    why = (f"its output has {' and '.join(result.missing)}" if result.missing
           else "tan did not read the memory back")
    text = f"J-Link ran the write without an error, but {why}. {_after_change(result)}"
    return text if result.stopped else f"{text} {MAY_STILL_RUN}"


#: J-Link's connect under reset, measured on the E1M-AEN803: it restarts the whole chip.
BOARD_WAS_RESET = ("The board was reset, so Linux, if it was running, restarted too. "
                   "The board needs no power cycle.")
#: For the reset pin fallback alone.
BOARD_MAY_BE_RESET = ("The board may have been reset, and Linux with it. The board needs no power "
                      "cycle.")

#: Beside a session that succeeded: the user must not repeat it.
MAY_STILL_RUN = ("A J-Link program of this command could not be stopped, so it may still hold the "
                 "probe. End the J-Link process before you use the probe again.")


def firmware_doubt_words(line: str) -> str:
    return (f"J-Link answered `{SCRIPT_PREAMBLE.strip()}` with `{line}`, which tan does not know, "
            "so it cannot confirm that the probe's firmware is protected.")


#: Commander may stop between `r0` and `r1`, and its output may be lost.
MAYBE_IN_RESET = ("The board may still be held in reset, so run `tan reset` again, which ends with "
                  "the release, or switch the board off and on.")
SURVIVOR = Words("tan could not stop all of it, so it may still hold the probe. End the J-Link process",
                 Rerun(", then run the command again"), ".")
MAY_RUN = "tan cannot tell on this system whether a J-Link still runs"
#: Recorded: the probe can restart when J-Link is stopped, and then the board reboots.
MAY_BE_RESET = "The board may have been reset."
#: Only for a stop while J-Link read data: 8 of 9 such stops reset the E1M-AEN803 (tan-cli#1745).
PROBABLY_RESET = "The board will probably restart in a few seconds, and Linux with it."
REPLUG = Words(Rerun("Unplug the probe, plug it in and run the command again."))
RUN_AGAIN = ("Run the command again, and tan first waits until the probe is stable; only if the result "
             "is the same, unplug the probe and plug it in.")


def _with_reset(text: str, result: SessionResult) -> str:
    """For the pulse of `tan reset` the words of `_after_change` say more."""
    kind = None if result.refused else result.kind
    read = kind is Kind.READ and result.outcome is Outcome.TIMED_OUT and result.stopped and result.certain
    return text if kind is Kind.RESET else sentences(text, PROBABLY_RESET if read else MAY_BE_RESET)


def _survivor(result: SessionResult) -> str:
    """The next step beside a J-Link that may still run, for a pulse with that of the board."""
    after = _after_change(result) if result.kind is Kind.RESET else None
    return f"{SURVIVOR} {MAYBE_IN_RESET}" if after == MAYBE_IN_RESET else SURVIVOR


def _crashed(result: SessionResult) -> str:
    code = f" ({exit_text(result.returncode)})" if result.returncode is not None else ""
    if not result.stopped:
        return _with_reset(Words(f"The J-Link program crashed{code} and ", _survivor(result)), result)
    advice = version_advice(result.facts.version)
    after = _after_change(result) or (f"{advice}." if advice else Words(
        Rerun("Run the command again, and update", "Update"), " the J-Link software if it keeps crashing."))
    text = f"The J-Link program crashed{code}{_tries(result)}."
    return sentences(_with_reset(text, result) if result.killed else text, after)


def _timed_out(result: SessionResult) -> str:
    late = f"The J-Link program did not finish within {result.limit_s:.0f} s"
    if not result.stopped:
        return _with_reset(Words(f"{late} and ", _survivor(result)), result)
    replug = result.refused or result.kind is Kind.RAM_LOAD
    after = _after_change(result) or (REPLUG if replug else RUN_AGAIN)
    ended = "tan stopped it" if result.certain else MAY_RUN
    return sentences(_with_reset(f"{late}{_tries(result)} and {ended}.", result), after)


def _hung(result: SessionResult) -> str:
    """`J-Link V9.74 hung ...` only with the proof, else what tan has seen. The limit is the time
    without output; for an ID session, also that of the probe check, it is the whole time."""
    version, limit = result.facts.version, f"{result.limit_s:.0f} s"
    name = "The J-Link program" if version is None else f"J-Link {version_text(version)}"
    proven, how = result.outcome is Outcome.HUNG_BEFORE_TARGET, _HOW[result.outcome]
    silent = result.kind is not Kind.IDENTIFY and not result.refused
    if not proven:
        how = f"printed nothing for {limit} and {how}" if silent else f"{how} within {limit}"
    said = f"{name} {how}"
    if not result.stopped:
        return _with_reset(Words(f"{said}, and ", _survivor(result)), result)
    if proven:
        ended = "tan stopped it" if result.certain else MAY_RUN
        after = f"{limit} without output" if silent else limit
        text, first = f"{said}{_tries(result)} and {ended} after {after}.", "Run"
    else:
        ended = "so tan stopped it" if result.certain else f"and {MAY_RUN}"
        text = (f"{said}{_tries(result)}, {ended}. It is not proven that it never reached the "
                "board.")
        first = "Run `tan reset`, then run"
    update = ", and update the J-Link software" if may_hang(version) else ""
    return sentences(_with_reset(text, result), Words(Rerun(
        f"{first} the command again{update}.", "Update the J-Link software." if update else "")))


def no_power(facts: JlinkFacts) -> str:
    return Words(f"The probe works, but the board has no power (target voltage {facts.volts:.1f} V). "
                 "Switch the board on, check the debug cable", Rerun(" and run the command again"), ".")


def no_id(facts: JlinkFacts, transcript: str | None = None) -> tuple[Cause | None, str]:
    """Cause and words for a session that ended well and gave no SW-DP ID. Only a failed read
    that J-Link shows says something about the board. Without one a newer J-Link may just word
    its answer differently. The voltage is told, but as no proof: 1.780 V was measured on a
    probe without any board."""
    if unpowered(facts):
        return Cause.NO_TARGET_POWER, no_power(facts)
    if not facts.dp_read_failed:
        where = f" The J-Link transcript is {transcript}." if transcript else ""
        return None, ("tan could not find the chip's ID in the output of J-Link. Run the command "
                      "again. If the result is the same, use another J-Link version and report "
                      f"the transcript to Alp Lab.{where}")
    volts = "" if facts.volts is None else (
        f" J-Link measured a target voltage of {facts.volts:.1f} V, but that does not prove that "
        "a board is connected or switched on.")
    return Cause.CHIP_NOT_ANSWERING, (
        "The probe works, but the chip does not answer. Check that a board is connected and "
        f"switched on, and check the debug cable, then run the command again.{volts}")


def out_of_time(limit_s: float) -> str:
    return (f"Not enough of the command's total time limit of {limit_s:.0f} s is left, so tan did "
            "not start the next J-Link step. Check the probe and its cable, then run the command "
            "again.")


#: `--probe-usb-path` reads sysfs, so it works on Linux only.
CHOOSE_PROBE = "choose the probe with --probe-serial, or on Linux with --probe-usb-path"
#: The next step after a wrong chip, in every command. With one board there is nothing to choose.
RIGHT_BOARD = ("Check that the project is for this board; if several boards are connected, "
               f"{CHOOSE_PROBE}.")

SENTENCES = {
    Cause.NO_PROBE: Words("No J-Link probe was found. Connect the probe over USB",
                          Rerun(" and run the command again"), "."),
    Cause.SEVERAL_PROBES: Words("Several J-Link probes are connected and tan cannot tell which one to "
                                "use. Choose one with --probe-usb-path or --probe-serial."),
    Cause.PROBE_LOST: Words("The J-Link probe is no longer on USB. Check ", Rerun(
        "its cable and run the command again", "the USB cable of the probe and connect it again"), "."),
    Cause.PROBE_NOT_OPENED: Words(
        "J-Link found the probe but could not open it. Close other programs that use it",
        Rerun(", or unplug it and plug it in, then run the command again"), "."),
    Cause.JLINK_NOT_STOPPED: Words(
        "A J-Link program of an earlier step could not be stopped, so it may still hold the probe. End the "
        "J-Link process", Rerun(", then run the command again"), "."),
    Cause.NOT_IDENTIFIED: Words(
        "tan could not confirm that this is the expected board, so nothing was written. Check which board "
        "is connected", Rerun(" and run the command again"), "."),
    Cause.PROBE_CHANGED: Words("J-Link does not use the probe that tan checked. Check which board is "
                               "connected", Rerun(" and run the command again"), "."),
    Cause.PROBE_BUSY: Words("Another program seems to use the J-Link probe. Close it, for example OpenOCD "
                            "or another debugger", Rerun(", and run the command again"), "."),
    Cause.CORE_UNREACHABLE: Words("The probe works, but it cannot connect to the core. Check the debug "
                                  "cable, reset the board", Rerun(" and run the command again"), "."),
    Cause.WRONG_CHIP: Words(f"The chip that answered is not the expected one. {RIGHT_BOARD}"),
    # every command's words for it (`flash_cmd._no_jlink_message` adds what tan passed over)
    Cause.JLINK_MISSING: "No J-Link binary was found in a trusted location: --jlink, TAN_JLINK, "
                         "PATH or a SEGGER install root (/opt/SEGGER/*, /Applications/SEGGER/*, "
                         "Program Files\\SEGGER). Install the SEGGER J-Link software, or name the "
                         "program with --jlink.",
}


def explain(cause: Cause, result: SessionResult) -> str:
    """One sentence with the cause, one with the next step."""
    if cause is Cause.JLINK_CRASHED:
        return _crashed(result)
    if cause is Cause.TIMED_OUT:
        return _timed_out(result)
    if cause is Cause.JLINK_HUNG:
        return _hung(result)
    if cause is Cause.WRONG_CHIP and result.kind in _WRITES:
        return ("The chip that answered is not the expected one, and it may have been changed. "
                "Check which board is connected before you run the command again.")
    if cause is Cause.NO_TARGET_POWER:
        return no_power(result.facts)
    if cause is Cause.CORE_UNREACHABLE and any(f.reset_fallback for f in result.seen):
        return ("J-Link reset the board while it connected, and could not connect to the core. "
                f"{BOARD_WAS_RESET} Run the command again. If the result is the same, check the "
                "selected core.")
    if cause is Cause.FIRMWARE_BLOCK_FAILED:
        return Words(f"J-Link refused `{SCRIPT_PREAMBLE.strip()}` ({result.problem}), so it could "
                     "change the firmware of the probe. Install another J-Link version, or name one "
                     "with --jlink.")
    if cause is Cause.JLINK_NOT_STARTED:
        return Words(f"The J-Link program {result.program} could not be started ({result.problem}). "
                     "Correct that, or name another program with --jlink.")
    return SENTENCES[cause]


_HOW = {Outcome.TIMED_OUT: "timed out", Outcome.PROBE_LOST: "lost the probe",
        Outcome.PROBE_NOT_OPENED: "could not open the probe",
        Outcome.HUNG: "showed no sign of the board",
        Outcome.HUNG_BEFORE_TARGET: "hung before it reached the board"}
CHECK_BEFORE = "probe check before "


def _how(row: Attempt) -> str:
    """How a failed attempt ended: `hung before it reached the board`, `crashed (exit 139)`."""
    if row.outcome in _HOW:
        return _HOW[row.outcome]
    return f"{'crashed' if row.outcome in _CRASHES else 'failed'} ({exit_text(row.returncode)})"


def _in(session: str) -> str:
    """`in the read session`, `in the probe check before the read session`."""
    if session.startswith(CHECK_BEFORE):
        return f"in the {CHECK_BEFORE}the {session.removeprefix(CHECK_BEFORE)} session"
    return f"in the {session} session"


def _own_repeats(name: str, tries: Sequence[Attempt]) -> list[str]:
    """What tan itself repeated in one session: J-Link, or only its look at the USB list."""
    if len(tries) < 2:
        return []
    first, ran = tries[0], [t for t in tries if t.starts]
    notes = []
    if not first.starts:
        notes.append(f"the probe was missing on USB {_in(name)}, so tan checked USB again")
    if ran:
        # Each end once, in order: a hang and a crash are not two hangs.
        ends = list(dict.fromkeys(_how(t) for t in ran[:-1] or ran))
        how, last = " and then ".join(ends), ran[-1]
        if len(ran) > 1:
            other = last.outcome is not Outcome.OK and _how(last) not in ends
            notes.append(f"JLinkExe {how} {_in(name)}, so tan ran the same script again "
                         f"({len(ran)} tries in all)"
                         f"{f', and the last try {_how(last)}' if other else ''}")
        elif first.starts:
            notes.append(f"JLinkExe {how} {_in(name)}, so tan checked USB again")
    if any(t.outcome is Outcome.TIMED_OUT for t in ran if t is not tries[-1]):
        notes.append("tan stopped J-Link after its time limit, so the board may have been reset")
    if any(t.outcome in _HANGS for t in ran if t is not tries[-1]):
        notes.append("tan stopped J-Link, so the board may have been reset")
    return notes


def retries(result: SessionResult) -> str | None:
    """Every repeat behind `result`, or `None`: tan's own, those of the probe checks and
    those a wrapper made. A `JLINK_NOT_STOPPED` row is a refusal, not a try."""
    rows: dict[str, list[Attempt]] = {}
    for row in result.attempts:
        if row.outcome is not Outcome.JLINK_NOT_STOPPED:
            rows.setdefault(row.session, []).append(row)
    notes = []
    for name, tries in rows.items():
        notes += _own_repeats(name, tries)
        starts = max(t.starts for t in tries)
        if starts > 1:
            notes.append(f"the J-Link wrapper started J-Link {starts} times {_in(name)}")
        if any(t.returncode == WRAPPER_ALL_CRASHED and t.outcome in _CRASHES for t in tries):
            notes.append(f"the J-Link wrapper itself repeated J-Link {_in(name)} and every try "
                         f"crashed (exit {WRAPPER_ALL_CRASHED})")
    if not notes:
        return None
    version = next((f.version for f in result.seen if f.version is not None), None)
    hangs = {t.outcome for t in result.attempts} & _HANGS
    if version is not None and hangs:
        how = "hung" if Outcome.HUNG_BEFORE_TARGET in hangs else _HOW[Outcome.HUNG]
        notes.append(f"J-Link {version_text(version)} {how}"
                     f"{', so update the J-Link software' if may_hang(version) else ''}")
    if result.seen and result.seen[0] is not result.facts and not result.seen[0].reached_target:
        notes.append(f"in the first try {NO_TARGET_OUTPUT}")
    return "; ".join(notes)
