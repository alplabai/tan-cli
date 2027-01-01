# SPDX-License-Identifier: Apache-2.0
"""Runs the J-Link sessions of `tan probe`, `tan reset`, `tan doctor` and `tan flash --ram`
(tan-cli#1693). The other `tan flash` paths run theirs in `flash_jlink` and `flash_detached`. Every one
of them starts J-Link in `tan.commands.jlink_process`. `tried` has their repeats, apart from one: the second
write session, after old data that changed (`flash_sector_guard.SectorGuard.write`), stays there, because
`tried` can start no write.

`JlinkRunner` runs one `Job` after the other for one command: it checks the selected probe
before each attempt, starts J-Link (`tan.commands.jlink_process`), checks that the session
used the same probe, applies the policy of `tan.core.jlink_session`, keeps the transcript
and records every attempt for `data.connection`."""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence, TypeVar

from tan.commands import jlink_choice as choice
from tan.commands import jlink_process, jlink_transcript
from tan.commands.jlink_choice import selection_cause, selection_words  # noqa: F401 -- for the commands
from tan.commands.jlink_process import HangWatch, Listener, Spawned, spawn, without_output
from tan.core import jlink_session as js
from tan.core import jlink_stop_messages as stops
from tan.core.jlink_binary import JlinkBinary, named_refusal, resolve_jlink
from tan.core.jlink_ending import refused_start
from tan.core.jlink_output import JlinkFacts, commands, read
from tan.core.jlink_probe import (
    CODE_VERIFY_FAILED,
    ProbeEnumerationError,
    canon_serial,
    parse_handshakes,
    parse_show_emu_list,
    probe_set,
    urb_count,
    verify_listing,
)
from tan.core.jlink_read_script import Only
from tan.core.jlink_session import Cause, Kind, Outcome, Step
from tan.core.jlink_words import Rerun, Words

#: The probe check's script; `tan probe` reports it as `data.guard.script`.
LISTING = "ShowEmuList\nexit\n"
_sleep = time.sleep
_clock = time.monotonic
#: After these, tan waits before the next try. A failed halt leaves nothing to wait for.
_WAITS = frozenset({js.Again.CRASHED_OR_HUNG})
T = TypeVar("T")


def tried(
    only: Only, once: Callable[[int], T], again: Callable[[T], js.Again | None],
    more: Callable[[T], None] = lambda _result: None,
) -> T:
    """The result of `once(1)`, or of the last `once(n)` when `again` names a reason for one more try and
    `jlink_session.most` allows it. `more` gets each result that another try follows.

    No J-Link session that changes the board can run in here, not even once: `Only` has no word for it, and
    `jlink_process` starts no such session as long as `once` runs. It looks at the script, not at what the
    caller says. It does not see other programs, such as SETOOLS, OpenOCD or a `west` that starts something
    else than J-Link. It holds for the thread that called this, so `once` must not hand its session to
    another one."""
    if not isinstance(only, Only):
        raise ValueError(f"tan repeats only a session that reads or halts, not {only!r}")
    tries = 0
    while True:
        tries += 1
        with jlink_process.only(only):
            result = once(tries)
        why = again(result)
        if why is None or tries >= js.most(why):
            return result
        more(result)
        if why in _WAITS:
            _sleep(js.RETRY_DELAY_S)


def find_jlink(cli_path: str | None, project_dir: str | None) -> JlinkBinary | None:
    """The trusted J-Link program (`resolve_jlink`: never the project's `.venv`)."""
    return resolve_jlink(cli_path, project_dir=project_dir)


def no_jlink_words(cli_path: str | None, project_dir: str | None, origin: str = "--jlink") -> str:
    """Why `find_jlink` found nothing; `origin` is where `cli_path` came from."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    return named_refusal(cli_path, origin=origin) or fc._no_jlink_message(cli_path, project_dir)


# ── the transcript file ─────────────────────────────────────────────────────

transcript_file = jlink_transcript.run_file


def _create(path: str, text: str) -> str:
    """A new transcript of a run (`jlink_transcript.create`)."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    return jlink_transcript.create(path, text, fc._LOG_KEEP)


# ── sessions ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Job:
    """One session to run."""

    kind: Kind
    label: str
    script: str
    #: J-Link options beside the ones every session gets, from `js.ALLOWED_OPTIONS`
    options: Sequence[str] = ()
    #: may object to a session that exited 0
    check: Callable[[JlinkFacts], str | None] | None = None
    #: the same for a caller that must tell J-Link's own output from a wrapper's on stderr
    check_output: Callable[[Spawned], str | None] | None = None
    #: for a read: J-Link failed, but the output already holds all that the caller must have
    enough: Callable[[Spawned], bool] | None = None
    #: the SW-DP ID the board must show, for the "never repeat on a wrong chip" rule
    expected_dpidr: str | None = None
    timeout_s: float | None = None
    #: how long J-Link itself may work when nothing is wrong (a large dump). It is not started
    #: with less time than that left, because `COMMAND_LIMIT_S` would stop it half way.
    work_s: float = 0.0
    #: runs before every attempt (clear what an earlier attempt left on the host)
    prepare: Callable[[], None] | None = None
    #: runs once before the first attempt: is it the expected board? Needed for a write.
    identify: Callable[[], bool] | None = None
    #: MRAM write only: does a separate read of the memory match? Without it the write state
    #: is never `done`.
    read_back: Callable[[], bool] | None = None
    #: `False`: one try, also where the kind allows more
    repeat: bool = True
    #: the number of the first try in `data.connection`, when the caller repeats the session
    first_try: int = 1
    #: the result of the try before, when the caller repeats the session: the answer when too little time
    #: is left for another one
    before: js.SessionResult | None = None

    @property
    def limit_s(self) -> float:
        return self.timeout_s or js.time_limit_s(self.kind)


@dataclass
class _Tally:
    """The attempts one `run` started."""

    first_row: int
    seen: list[JlinkFacts] = field(default_factory=list)
    outputs: list[Spawned] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    ended_at: float | None = None
    script: str | None = None


@dataclass
class _Check:
    """One probe check. `words`: tan's own message; `problem`: why it failed, in J-Link's."""

    outcome: Outcome
    code: str | None = None
    words: str | None = None
    problem: str | None = None
    out: Spawned = field(default_factory=Spawned)
    #: nothing is wrong with the probe: only the time of the command is used up
    late: bool = False


@dataclass
class JlinkRunner:
    """The J-Link sessions of one command run. `guard` is a `flash_cmd._ProbeGuard`; a
    refusal sets its `tripped` / `tripped_code`. `list_probes=False` skips the `ShowEmuList`
    session, for a wrapper that binds the probe before it starts J-Link (`tan reset` with a
    reserved place); everything else is still checked."""

    binary: JlinkBinary
    title: str
    log_path: str
    guard: Any = None
    script_prefix: str = "tan-jlink-"
    list_probes: bool = True
    attempts: list[js.Attempt] = field(default_factory=list)
    cause: Cause | None = None
    transcript_path: str | None = None
    transcript_error: str | None = None
    #: a probe answered in this run, so a missing one is lost rather than never there
    probe_seen: bool = False
    #: the probe of the first check; every later check and session must have the same
    serial: str | None = None
    usb_path: str | None = None
    #: a wrapper names the USB port it binds, so every session must show that line
    wrapped: bool = False
    #: a J-Link of this run may still run, so nothing else is started
    survivor: bool = False
    #: tan stopped a J-Link of this run, and since then it did not wait for the probe
    unsettled: bool = False
    #: when that was, and the notes of such sessions for the next `tan flash` (`jlink_notes`)
    stopped_at: float = 0.0
    notes: list[str] = field(default_factory=list)
    #: the lock of the probe, from the first session to `close` (`jlink_lease.Lease`)
    lease: Any = None
    #: why the sessions of this command must not start, from the names of the probe that tan has found
    refuses: Callable[[Any], str | None] | None = None
    #: the question before the first J-Link, from the same names: why the user does not want to go on
    #: (`open_flash.OpenFlash`)
    asks: Callable[[Any], str | None] | None = None
    #: tan stopped a J-Link of this run at some time
    killed: bool = False
    #: the first answer to `exec DisableAutoUpdateFW` in this run that tan does not know
    firmware_doubt: str | None = None
    #: the total time limit of the command and when it ends (`js.command_limit_s`)
    limit_s: float = 0.0
    started: float | None = None
    #: the time the job in hand needs at least
    need_s: float = js.MIN_START_S

    def connection(self) -> dict[str, Any]:
        """The envelope's `data.connection`."""
        return connection_data(self.cause, self.attempts, self.transcript_path)

    def report_serial(self, data: dict[str, Any]) -> None:
        """Put the serial number that tan used into `data.probe.serial`: without a selector and
        without a USB list only the probe check tells it."""
        if self.serial is not None:
            data["probe"] = {**(data.get("probe") or {}), "serial": self.serial}

    def _left(self) -> float:
        return self.started + self.limit_s - _clock() if self.started is not None else 0.0

    def _too_late(self) -> bool:
        """Too little time is left for the job (`js.needed_s`)."""
        return self._left() < self.need_s

    def run(self, job: Job) -> js.SessionResult:
        """The session, with the repeats its kind allows."""
        missing = js.missing_checks(
            job.kind, probe_check=self.guard is not None, identify=job.identify is not None,
            expected_dpidr=job.expected_dpidr is not None,
            check=job.check is not None or job.check_output is not None)
        if missing:
            raise ValueError(f"a {job.kind} session needs {', '.join(missing)}")
        tally = _Tally(len(self.attempts))
        if job.kind in js.NEVER_CUT and (why := jlink_process.refused_here(None)) is not None:
            self._row(job.label, job.kind, 1, Outcome.JLINK_NOT_STARTED)
            return self._refused(job, _Check(Outcome.JLINK_NOT_STARTED, problem=why), tally)
        if (stop := self._leased(job.label) or self._asked()) is not None:
            return self._refused(job, stop, tally)
        self.started = _clock() if self.started is None else self.started
        self.limit_s = max(self.limit_s, js.command_limit_s(job.limit_s))
        if job.identify is not None and not job.identify():
            return self._result(job, Outcome.NOT_IDENTIFIED, Cause.NOT_IDENTIFIED, tally,
                                refused=True)
        self.need_s, tries = js.needed_s(job.kind, job.limit_s, job.work_s), 0
        result = job.before
        if result is not None and self._too_late():
            return result
        while True:
            tries += 1
            if job.prepare is not None:
                job.prepare()
            # Every try has its own label: two probe checks with one name look like a repeated one.
            number = job.first_try + tries - 1
            again = {1: "", 2: " (retry)"}.get(number, f" (retry {number - 1})")
            label = f"{job.label}{again}"
            stop = self._verify(label) or self._leased(label) or self._held()
            if stop is not None and stop.late and result is not None:
                # No time for the repeat: what went wrong is how the attempt before it ended.
                if self.guard is not None:
                    self.guard.tripped = self.guard.tripped_code = None
                return result
            if stop is not None:
                return self._refused(job, stop, tally)
            step, result = self._attempt(job, label, tries, tally)
            if step is not Step.RETRY or not job.repeat or self._too_late():
                return result
            _sleep(js.RETRY_DELAY_S)

    def _attempt(
        self, job: Job, label: str, n: int, tally: _Tally
    ) -> tuple[Step, js.SessionResult]:
        """Start the session once and judge it."""
        script = self._pinned(job.script)
        out = self._spawn(label, script, job.kind, job.limit_s, job.options)
        tally.ended_at, tally.script = time.monotonic(), js.full_script(script)
        facts = read(out.text)
        identity = js.identity_in(facts, job.expected_dpidr)
        missing = js.unproven(job.kind, facts, expected_dpidr=job.expected_dpidr,
                              wrapped=self.wrapped or not self.list_probes)
        words = self._other_probe(job.kind, facts)
        problem = _problem(out, job, facts) or js.board_problem(job.kind, identity, missing)
        no_core = js.lacks_core(job.kind, facts)
        outcome = Outcome.PROBE_CHANGED if words else self._judge(out, problem, no_core)
        if (job.enough is not None and job.kind is Kind.READ and identity is None
                and outcome in (Outcome.FAILED, Outcome.CORE_UNREACHABLE) and job.enough(out)):
            outcome, problem = Outcome.OK, None
        if words is None:
            outcome, words = self._where_is_it(outcome)
        # In a session that changes the board, its state matters more, unless J-Link never started.
        if job.kind not in js.NEVER_CUT or refused_start(out.stdout, out.stderr):
            words = words or self._stopped_early(outcome, out)
        self._row(job.label, job.kind, job.first_try + n - 1, outcome, out)
        tally.outcomes.append(outcome)
        if out.started:
            tally.seen.append(facts)
            tally.outputs.append(out)
        self.probe_seen = self.probe_seen or facts.probe_opened
        step = js.next_step(
            job.kind, outcome, n, identity=identity, connects=js.connects(job.script),
            reset_seen=facts.reset_fallback is not None, stopped=out.stopped)
        # The read-back is a J-Link start too, so not beside one that may still run.
        reads = outcome is Outcome.OK and job.read_back is not None and out.stopped
        matched = reads and job.read_back()
        if reads and not matched:
            outcome, problem = Outcome.FAILED, "the memory does not have the written content"
        elif outcome is Outcome.FAILED and out.killed:
            problem = f"{problem}; tan stopped what was left of J-Link. {js.MAY_BE_RESET}"
        return step, self._result(
            job, outcome, js.cause_of(outcome, identity), tally, problem=problem, words=words,
            returncode=out.returncode, stopped=out.stopped, certain=out.certain,
            killed=out.killed, limit_s=out.limit_s, missing=tuple(missing),
            read_back=matched and not missing)

    def _spawn(
        self, label: str, script: str, kind: Kind, limit_s: float, options: Sequence[str] = ()
    ) -> Spawned:
        """Start J-Link once and add it to the transcript, also when tan is interrupted."""
        argv = js.session_argv(options)
        if kind not in js.NEVER_CUT:
            limit_s = min(limit_s, self._left())
        watch = None
        if kind is Kind.IDENTIFY or kind in js.ENDED_WHEN_HUNG:
            watch = HangWatch(js.HANG_LIMIT_S, self._traffic, kind not in js.ENDED_WHEN_HUNG)
        note = _notes().Session(self._names(), script, self.binary.path, self.guard is not None)
        try:
            out = spawn(argv, script, limit_s, self.binary.path,
                        extra_env={**(self.guard and self.guard.env() or {}), **note.marker},
                        listener=Listener(
                            note.started, self._heard if kind is Kind.RAM_LOAD else None),
                        script_prefix=self.script_prefix, watch=watch)
        except BaseException as err:
            cut = getattr(err, "jlink_output", None) or without_output(err, note.begun)
            self.survivor = not cut.stopped
            self._ended(note, cut)
            from tan.commands.flash_ram_halt import without_restart  # noqa: PLC0415 -- it imports this module
            said = without_restart(self.guard, stops.interrupted(kind, cut.stopped, cut.certain, cut.cut))
            self._log(f"{label} (interrupted)", script, cut, f"## result\n{said}\n")
            _tell(f"{self.title}: {said}")
            raise
        out.limit_s = out.limit_s if out.hung else limit_s
        self.survivor = self.survivor or not out.stopped
        self.firmware_doubt = self.firmware_doubt or read(out.text).firmware_block_doubt
        self.unsettled = out.timed_out or out.killed
        if self.unsettled:
            self.stopped_at = _clock()
        self._ended(note, out)
        self.killed = self.killed or self.unsettled
        self._log(label, script, out)
        return out

    def _ended(self, note: Any, out: Spawned) -> None:
        """After a session without a normal end, the next command must wait too."""
        if (run_id := note.ended(out)) is not None:
            self.notes.append(run_id)

    def _names(self) -> tuple[str | None, str | None]:
        """The serial number and the USB path of the probe, as far as they are known now."""
        if self.guard is None:
            return None, None
        chosen = self.guard.selection
        return chosen.serial or self.serial, chosen.usb_path or self.usb_path

    def _heard(self, stdout: str) -> bool:
        """The RAM load has started the program: from here on, that session only reads."""
        started = "go" in commands(stdout)
        if started and self.lease is not None:
            self.lease.only_reads()
        return started

    def _leased(self, label: str) -> _Check | None:
        """The refusal while another command, or the J-Link of an earlier one, has the probe."""
        if self.guard is None:  # this session opens no probe
            return None
        from tan.commands import jlink_lease as jl  # noqa: PLC0415 -- it imports this module

        self.lease = self.lease or jl.Lease(self.title, self.guard, self.binary.path)
        refused = self.lease.take(self._names())
        if refused is None:
            return None
        self.guard.tripped, self.guard.tripped_code = refused.message, refused.code
        outcome = {jl.CODE_BUSY: Outcome.PROBE_BUSY, jl.CODE_STILL_RUNNING:
                   Outcome.JLINK_NOT_STOPPED}.get(refused.code, Outcome.PROBE_LOST)
        self._row(f"{js.CHECK_BEFORE}{label}", Kind.IDENTIFY, 1, outcome)
        return _Check(outcome, refused.code, refused.message)

    def _asked(self) -> _Check | None:
        """`asks`, until there is a yes. With the lock of the probe, so no flash can start during the question.
        No J-Link has started, so this has no row."""
        said = self.asks(self._names()) if self.asks is not None and self.guard is not None else None
        if said is None:
            self.asks = None
            return None
        self.guard.tripped, self.guard.tripped_code = said, EARLIER_OPEN
        return _Check(Outcome.FAILED, EARLIER_OPEN, said)

    def ask_first(self, label: str, kind: Kind) -> js.SessionResult | None:
        """`asks` now, for a command that has to do something between it and its first session. The refusal,
        or `None`. It starts no J-Link."""
        stop = self._leased(label) or self._asked()
        return None if stop is None else self._refused(
            Job(kind, label, ""), stop, _Tally(len(self.attempts)))

    def _held(self) -> _Check | None:
        """`refuses`. With the lock of the probe, so no flash can halt a core after it. The probe itself is
        fine, so this has no row of its own."""
        said = self.refuses(self._names()) if self.refuses is not None and self.guard is not None else None
        if said is None:
            return None
        self.guard.tripped, self.guard.tripped_code = said, OTHER_CORE_HELD
        return _Check(Outcome.FAILED, OTHER_CORE_HELD, said)

    def close(self) -> None:
        """The command starts no J-Link any more: others may use the probe."""
        if self.lease is not None:
            self.lease.close()

    def _judge(self, out: Spawned, problem: str | None, no_core: bool = False) -> Outcome:
        if no_core and problem is None:
            problem = "J-Link attached to no core"
        on_usb = self.guard is not None and bool(self.guard.snapshot)
        return js.classify(
            out.stdout, out.stderr, out.returncode, started=out.started, timed_out=out.timed_out,
            hung=out.hung, idle=out.idle, problem=problem, probe_seen=self.probe_seen or on_usb,
            no_core=no_core)

    def _traffic(self) -> int | None:
        """The USB transfers of the selected probe so far, or `None` when tan cannot tell."""
        path = (self.guard and self.guard.selection.usb_path) or self.usb_path
        return urb_count(path) if path else None

    def _where_is_it(self, outcome: Outcome) -> tuple[Outcome, str | None]:
        return where_is_it(self.guard, outcome, self.serial)

    def _stopped_early(self, outcome: Outcome, out: Spawned) -> str | None:
        """tan's words when the program failed before J-Link started, as a wrapper can."""
        if outcome is not Outcome.FAILED:
            return None
        if stops.refused_without_reason(out.stdout, out.stderr):
            return stops.no_reason(self.binary.path, out.returncode)
        line = read(out.text).foreign_line
        if out.success or line is None:
            return None
        on_usb = self.guard is not None and bool(self.guard.snapshot)
        return stops.stopped_early(self.binary.path, out.returncode, line, on_usb)

    def _row(
        self, label: str, kind: Kind, n: int, outcome: Outcome, out: Spawned | None = None
    ) -> None:
        ran = out is not None and out.started
        self.attempts.append(js.Attempt(
            label, kind, n, outcome, out.returncode if ran else None,
            starts=read(out.text).starts if ran else 0))

    def _refused(self, job: Job, check: _Check, tally: _Tally) -> js.SessionResult:
        """The result when the probe check stopped the run: it describes that check."""
        return self._result(
            job, check.outcome, js.cause_of(check.outcome), tally, refused=True,
            problem=check.problem, words=check.words,
            returncode=self.attempts[-1].returncode if self.attempts else None,
            stopped=check.out.stopped, certain=check.out.certain, killed=check.out.killed,
            limit_s=check.out.limit_s)

    def _result(
        self, job: Job, outcome: Outcome, cause: Cause | None, tally: _Tally, *,
        read_back: bool = False, **facts: Any
    ) -> js.SessionResult:
        self.cause = cause
        state = js.write_state(job.kind, tally.outcomes, read_back=read_back)
        return js.SessionResult(
            job.kind, outcome, cause, tuple(self.attempts[tally.first_row:]), self.transcript_path,
            seen=tuple(tally.seen), outputs=tuple(tally.outputs), write_state=state,
            ended_at=tally.ended_at,
            program=self.binary.path, script=tally.script, firmware_doubt=self.firmware_doubt,
            **facts)

    # -- the same probe, before and after each attempt --

    def _verify(self, label: str) -> _Check | None:
        """`None` when the selected probe, and only it, would be opened. The check reads
        only, so it follows the `identify` policy whatever the session does."""
        guard, tries = self.guard, 0
        if guard is None:
            self._recover()
            late = self.unsettled and not self.survivor  # no time was left to wait
            if late:
                self._row(f"{js.CHECK_BEFORE}{label}", Kind.IDENTIFY, 1, Outcome.TIMED_OUT)
            return self._late() if late else self._blocked(label, 1)
        guard.tripped = guard.tripped_code = None
        while True:
            tries += 1
            self._recover()
            check = self._blocked(label, tries) or self._check_probe(label, tries)
            step = js.next_step(Kind.IDENTIFY, check.outcome, tries, stopped=check.out.stopped)
            if step is Step.DONE and self.survivor:  # the listing itself left one behind
                check, step = self._blocked(label, tries), Step.STOP  # no try of its own
            if step is Step.DONE:
                return None
            if step is Step.STOP or self._too_late():
                guard.tripped, guard.tripped_code = check.words or check.problem, check.code
                return check
            if self.killed and check.outcome in (Outcome.PROBE_LOST, Outcome.PROBE_NOT_OPENED):
                self.unsettled = True  # it restarts only now
            _sleep(js.RETRY_DELAY_S)

    def _recover(self) -> None:
        """After tan stopped a J-Link: wait until the probe is on USB and stays there. The probe
        can restart some seconds later (`js.STABLE_POLLS`), and a session that starts before
        that fails. The probe check that follows reports a probe that did not come back."""
        if not self.unsettled or self.survivor or self._too_late():
            return
        self.unsettled = False
        if wait_until_stable(self.guard, _clock() - self.stopped_at):
            _notes().forget(self.notes)
            self.notes.clear()

    def _blocked(self, label: str, n: int) -> _Check | None:
        """The refusal while a J-Link of this run may still hold the probe."""
        if not self.survivor:
            return None
        self._row(f"{js.CHECK_BEFORE}{label}", Kind.IDENTIFY, n, Outcome.JLINK_NOT_STOPPED)
        return _Check(Outcome.JLINK_NOT_STOPPED, CODE_VERIFY_FAILED,
                      js.SENTENCES[Cause.JLINK_NOT_STOPPED])

    def _late(self) -> _Check:
        return _Check(
            Outcome.TIMED_OUT, CODE_VERIFY_FAILED, js.out_of_time(self.limit_s), late=True)

    def _check_probe(self, label: str, n: int) -> _Check:
        """One probe check: the USB list, `ShowEmuList`, and the USB list again, because the
        listing can take most of a minute. When tan had to stop what the listing left behind, it
        waits for the probe before that second look, so no session starts right after a stop."""
        name = f"{js.CHECK_BEFORE}{label}"
        check = self._late() if self._too_late() else _usb_change(self.guard)
        if check is not None:
            self._row(name, Kind.IDENTIFY, n, check.outcome)
            return check
        if not self.list_probes:
            return _Check(Outcome.OK)
        out = self._spawn(f"guard before {label}: ShowEmuList", LISTING, Kind.IDENTIFY,
                          js.time_limit_s(Kind.IDENTIFY))
        problem = _problem(out, None, read(out.text))
        outcome = self._judge(out, problem)
        if outcome is Outcome.OK:
            check = self._judge_listing(out.text)
            if check.outcome is Outcome.OK:
                self._recover()
                check = self._late() if self._too_late() else _usb_change(self.guard) or check
        else:
            outcome, words = self._where_is_it(outcome)
            words = words or self._stopped_early(outcome, out)
            check = _Check(outcome, CODE_VERIFY_FAILED, words, problem)
        check.out = out
        self._row(name, Kind.IDENTIFY, n, check.outcome, out)
        return check

    def _judge_listing(self, listing: str) -> _Check:
        guard, chosen = self.guard, self.guard.selection
        want, path = chosen.serial or self.serial, chosen.usb_path or self.usb_path
        code, isolation = verify_listing(want, path, chosen.candidates, listing)
        if code is not None:
            outcome, words = choice.list_problem(
                code, chosen, listing, want=want, path=path, seen=self.probe_seen,
                program=self.binary.path)
            return _Check(outcome, code, words)
        places = parse_handshakes(listing)
        self.serial, self.probe_seen = want or parse_show_emu_list(listing)[0], True
        self.usb_path, self.wrapped = (places[0], True) if places else (self.usb_path, self.wrapped)
        if guard.echo is not None and isolation is not None:
            guard.echo["isolation"] = isolation
        return _Check(Outcome.OK)

    def _pinned(self, script: str) -> str:
        """The script, with the probe of the check when the caller had none to select."""
        if self.serial is None or self.guard.selection.serial is not None:
            return script
        return f"SelectEmuBySN {self.serial}\n{script}"

    def _other_probe(self, kind: Kind, facts: JlinkFacts) -> str | None:
        """tan's words when the session itself names another probe than the checked one."""
        if self.guard is None:
            return None
        chosen = self.guard.selection
        serial, path = self.serial or chosen.serial, chosen.usb_path or self.usb_path
        others = [f"serial {s}" for s in facts.serials
                  if serial is not None and canon_serial(s) != canon_serial(serial)]
        others += [f"USB path {p}" for p in parse_handshakes(facts.text)
                   if path is not None and p != path]
        if not others:
            return None
        harm = (" The wrong board may have been changed."
                if kind in (Kind.RESET, Kind.RAM_LOAD, Kind.MRAM_WRITE) else "")
        wanted = f"serial {serial}" + (f", USB path {path}" if path else "")
        return (f"J-Link opened another probe ({others[0]}) than the one tan checked ({wanted})."
                f"{harm} Check which board is connected before you run the command again.")

    # -- transcript --

    def _log(self, label: str, script: str, out: Spawned, more: str = "") -> None:
        """Add one attempt to the transcript file now, so it survives whatever comes next."""
        if self.transcript_error is not None:
            return
        chunk = jlink_transcript.of_session(label, script, out, more)
        try:
            if self.transcript_path is None:
                self.transcript_path = _create(self.log_path, f"# {self.title}\n{chunk}")
            else:
                jlink_transcript.append(self.transcript_path, chunk)
        except OSError as err:
            self.transcript_error = str(err)


def _problem(out: Spawned, job: Job | None, facts: JlinkFacts) -> str | None:
    """Why the attempt failed, in J-Link's last words or the caller's; `None` when it passed."""
    if out.error is not None or facts.firmware_block_error:
        return out.error or facts.firmware_block_error
    if not out.success:
        from tan.commands import flash_read_session  # noqa: PLC0415 -- it imports this module

        return flash_read_session.tail(out) or f"J-Link failed ({js.exit_text(out.returncode)})"
    if job is None:
        return None
    if job.check_output is not None:
        return job.check_output(out)
    return job.check(facts) if job.check is not None else None


def _notes() -> Any:
    from tan.commands import jlink_notes  # noqa: PLC0415 -- it imports this module

    return jlink_notes


def refusal(guard: Any) -> str:
    """The end of the `flash.probe-*` code when tan refused to start a session. Only the probe check
    and the lease set `tripped_code`; other refusals count as "not verified"."""
    return (guard.tripped_code if guard is not None else None) or CODE_VERIFY_FAILED


#: The end while the J-Link of an earlier command runs: the code is `flash.jlink-still-running`.
STILL_RUNNING = "still-running"
#: The end while tan holds a core of the board (`JlinkRunner.refuses`): the code is `probe.other-core-held`.
OTHER_CORE_HELD = "other-core-held"
#: The end without a yes to `JlinkRunner.asks`: the code is `flash.earlier-flash-open`.
EARLIER_OPEN = "earlier-flash-open"


def _tell(text: str) -> None:
    """A line on stderr for a command that ends without an envelope."""
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # the terminal is gone (SIGHUP)


def wait_until_stable(guard: Any, since_s: float = 0.0) -> bool:
    """Wait until the selected probe is on USB and stays there. `False`: it did not within the time
    limit. `since_s`: the time since J-Link was stopped. A probe that did not leave USB yet may still
    do so until `js.SETTLED_S` after that. Where tan does not see it on USB, only a fixed time
    (`js.BLIND_WAIT_S`)."""
    if guard is None or not guard.snapshot:
        _sleep(js.BLIND_WAIT_S)
        return True
    there, restarted = 0, False
    for n in range(js.RECOVERY_POLLS):
        change = _usb_change(guard)
        there = there + 1 if change is None else 0
        restarted = restarted or change is not None and change.outcome is Outcome.PROBE_LOST
        if there >= js.STABLE_POLLS and (
                restarted or since_s + n * js.RECOVERY_POLL_S >= js.SETTLED_S):
            return True
        _sleep(js.RECOVERY_POLL_S)
    return False


def where_is_it(
    guard: Any, outcome: Outcome, serial: str | None, opened: bool = False,
) -> tuple[Outcome, str | None]:
    """The outcome when J-Link did not open the probe `serial`, and tan's words when those of the outcome do
    not fit, after a look at the USB devices. Only a probe that is not there any more is `probe-lost`.
    `opened`: J-Link has opened it before in this run."""
    if guard is None or outcome not in (
            Outcome.PROBE_LOST, Outcome.PROBE_NOT_OPENED, Outcome.PROBE_BUSY):
        return outcome, None
    change = _usb_change(guard)
    if change is not None and change.outcome is Outcome.PROBE_LOST:
        return change.outcome, None
    if outcome is Outcome.PROBE_LOST and guard.snapshot:
        words = change.words if change is not None else None
        return Outcome.FAILED, words or (
            choice.BACK_ON_USB if opened else choice.not_in_the_list(serial or guard.selection.serial))
    return outcome, None


def _usb_change(guard: Any) -> _Check | None:
    """What happened on USB to the selected probe since the selection, or `None`. Other probes
    may come and go as long as the serial number still names only this one. A probe that is only
    missing may be re-enumerating; another one in its place is a different bench."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    try:
        now = probe_set((guard.enumerate_probes or fc.enumerate_jlinks)())
    except ProbeEnumerationError as err:
        # Not "lost": tan does not know which probes are there.
        return _Check(Outcome.FAILED, CODE_VERIFY_FAILED, Words(
            f"tan cannot read the list of USB devices ({err}), so it does not know which probe is "
            "connected. Correct that", Rerun(" and run the command again"), "."))
    if guard.snapshot is None or now == guard.snapshot:
        return None
    serial, path = guard.selection.serial, guard.selection.usb_path
    if now is not None and serial is not None and path is not None:
        mine = (path, canon_serial(serial))
        same = {(p, s) for p, s in now if s == mine[1]}
        if same == {mine} or (mine in same and same == {
                (p, s) for p, s in guard.snapshot if s == mine[1]}):
            return None
        if not same and all(p != path for p, _s in now):
            return _Check(Outcome.PROBE_LOST, CODE_VERIFY_FAILED)
    return _Check(Outcome.PROBE_CHANGED, CODE_VERIFY_FAILED, Words(
        "The J-Link probes on USB changed after tan selected one. Check which board is connected",
        Rerun(" and run the command again"), f". Before: {choice.probes(guard.snapshot)}. "
        f"Now: {choice.probes(now)}."))


def connection_data(
    cause: Cause | None, attempts: Sequence[js.Attempt] = (), transcript_path: str | None = None
) -> dict[str, Any]:
    return {"cause": cause.value if cause else None, "attempts": [a.as_dict() for a in attempts],
            "transcriptPath": transcript_path}
