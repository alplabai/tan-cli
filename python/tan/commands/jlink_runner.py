# SPDX-License-Identifier: Apache-2.0
"""The one place that runs J-Link sessions, for the commands that moved here
(tan-cli#1693): `tan probe`, `tan reset`, `tan doctor` and `tan flash --ram` today.

`JlinkRunner` runs one `Job` after the other for one command: it checks the selected probe
before each attempt, starts J-Link (`tan.commands.jlink_process`), checks that the session
used the same probe, applies the policy of `tan.core.jlink_session`, keeps the transcript
and records every attempt for `data.connection`."""
from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from tan.commands.jlink_process import HangWatch, Listener, Spawned, spawn, without_output
from tan.core import jlink_session as js
from tan.core import jlink_stop_messages as stops
from tan.core.jlink_binary import JlinkBinary, named_refusal, resolve_jlink
from tan.core.jlink_ending import refused_start
from tan.core.jlink_output import JlinkFacts, commands, read
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS,
    CODE_CONFLICT,
    CODE_NOT_FOUND,
    CODE_VERIFY_FAILED,
    HANDSHAKE_PREFIX,
    ProbeEnumerationError,
    canon_serial,
    parse_handshakes,
    parse_show_emu_list,
    probe_set,
    urb_count,
    verify_listing,
)
from tan.core.jlink_session import Cause, Kind, Outcome, Step

#: The probe check's script; `tan probe` reports it as `data.guard.script`.
LISTING = "ShowEmuList\nexit\n"
_sleep = time.sleep
_clock = time.monotonic


def find_jlink(cli_path: str | None, project_dir: str | None) -> JlinkBinary | None:
    """The trusted J-Link program (`resolve_jlink`: never the project's `.venv`)."""
    return resolve_jlink(cli_path, project_dir=project_dir)


def no_jlink_words(cli_path: str | None, project_dir: str | None, origin: str = "--jlink") -> str:
    """Why `find_jlink` found nothing; `origin` is where `cli_path` came from."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    return named_refusal(cli_path, origin=origin) or fc._no_jlink_message(cli_path, project_dir)


# ── the transcript file ─────────────────────────────────────────────────────

#: A file younger than this may belong to a command that still runs (`js.command_limit_s`),
#: so it is never removed.
_LOG_MIN_AGE_S = 24 * 3600.0


def transcript_file(name: str, build_root: str | None = None) -> str:
    """Where a command run keeps its J-Link transcript: `<build root>/flash-logs`, or without
    a build root one stable cache directory (`$XDG_CACHE_HOME/tan/probe-logs`, else
    `~/.cache/tan/probe-logs`); old files are pruned in both."""
    if build_root and os.path.isdir(build_root):
        directory = os.path.join(build_root, "flash-logs")
    else:
        root = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        directory = os.path.join(root, "tan", "probe-logs")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return os.path.join(directory, re.sub(r"[^A-Za-z0-9._-]", "_", f"{name}-{stamp}.log"))


def _write(path: str, flags: int, text: str) -> None:
    flags |= os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _create(path: str, text: str) -> str:
    """Write `text` to a new file, `path` or `path` with `-1`, `-2` ... before `.log`; its
    name. The exclusive open makes sure that two runs in one second never share a file."""
    directory = os.path.dirname(path)
    if os.path.islink(directory):
        raise OSError(f"{directory} is a symlink; not writing the transcript through it")
    os.makedirs(directory, exist_ok=True)
    final, n = path, 0
    while True:
        try:
            _write(final, os.O_CREAT | os.O_EXCL, text)
            break
        except FileExistsError:
            n += 1
            final = f"{path[:-4]}-{n}.log"
    _prune(directory, os.path.basename(path))
    return final


def _prune(directory: str, name: str) -> None:
    """Remove the oldest finished transcripts of the same command beyond `fc._LOG_KEEP`."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    family = re.match(r"^(.*)-\d{8}T\d{6}Z\.log$", name)
    if family is None:
        return
    own = re.compile(re.escape(family.group(1)) + r"-\d{8}T\d{6}Z(?:-\d+)?\.log")
    try:
        mine = sorted(n for n in os.listdir(directory) if own.fullmatch(n))
        for stale in (os.path.join(directory, n) for n in mine[: -fc._LOG_KEEP]):
            if time.time() - os.path.getmtime(stale) > _LOG_MIN_AGE_S:
                os.unlink(stale)
    except OSError:
        pass  # another run may be pruning the same files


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
        if (stop := self._leased(job.label)) is not None:
            return self._refused(job, stop, tally)
        self.started = _clock() if self.started is None else self.started
        self.limit_s = max(self.limit_s, js.command_limit_s(job.limit_s))
        if job.identify is not None and not job.identify():
            return self._result(job, Outcome.NOT_IDENTIFIED, Cause.NOT_IDENTIFIED, tally,
                                refused=True)
        self.need_s, tries = js.needed_s(job.kind, job.limit_s, job.work_s), 0
        result: js.SessionResult | None = None
        while True:
            tries += 1
            if job.prepare is not None:
                job.prepare()
            # Every try has its own label: two probe checks with one name look like a repeated one.
            number = job.first_try + tries - 1
            again = {1: "", 2: " (retry)"}.get(number, f" (retry {number - 1})")
            label = f"{job.label}{again}"
            stop = self._verify(label) or self._leased(label)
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
            said = stops.interrupted(kind, cut.stopped, cut.certain, cut.cut)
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
        """The outcome when J-Link did not open the probe, after a look at the USB list. Only a
        probe that is not listed any more is `probe-lost`."""
        if self.guard is None or outcome not in (
                Outcome.PROBE_LOST, Outcome.PROBE_NOT_OPENED, Outcome.PROBE_BUSY):
            return outcome, None
        change = _usb_change(self.guard)
        if change is not None and change.outcome is Outcome.PROBE_LOST:
            return change.outcome, None
        if outcome is Outcome.PROBE_LOST and self.guard.snapshot:
            return Outcome.FAILED, _not_in_the_list(self.serial or self.guard.selection.serial)
        return outcome, None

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
            problem=check.problem, words=check.words, returncode=self.attempts[-1].returncode,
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
        want, serials = chosen.serial or self.serial, parse_show_emu_list(listing)
        path = chosen.usb_path or self.usb_path
        code, _message, isolation = verify_listing(want, path, chosen.candidates, listing)
        places = parse_handshakes(listing)
        if code is None:
            self.serial, self.probe_seen = want or serials[0], True
            self.usb_path, self.wrapped = (places[0], True) if places else (
                self.usb_path, self.wrapped)
            if guard.echo is not None and isolation is not None:
                guard.echo["isolation"] = isolation
            return _Check(Outcome.OK)
        if code == CODE_AMBIGUOUS:
            if len(places) == 1 and path is not None and places != [path]:
                return _Check(Outcome.PROBE_CHANGED, code, (
                    f"The J-Link wrapper shows the probe at USB path {places[0]}, but {path} was "
                    "selected. Set the wrapper to that path, or select the other one."))
            return _Check(Outcome.SEVERAL_PROBES, code, self._several(serials, places))
        if chosen.serial is not None and chosen.visible:  # `_usb_change` has just seen it
            return _Check(Outcome.FAILED, code, _not_in_the_list(want))
        if serials and not self.probe_seen:
            return _Check(Outcome.NO_PROBE, code, (
                f"J-Link does not find the probe with serial {want}. Check {_option(chosen)} and "
                f"the cable, then run the command again. Found: {', '.join(serials)}."))
        if serials and chosen.serial is None:
            return _Check(Outcome.PROBE_CHANGED, code, another_serial(serials[0], want))
        return _Check(Outcome.PROBE_LOST if self.probe_seen else Outcome.NO_PROBE, code)

    def _several(self, serials: list[str], places: list[str]) -> str:
        chosen, program = self.guard.selection, f"J-Link program: {self.binary.path}."
        if chosen.serial is None:  # tan could not list the USB devices, so a USB path is no help
            words = js.SENTENCES[Cause.SEVERAL_PROBES]
            if len({canon_serial(s) for s in serials}) == 1:
                words = ("Several J-Link probes have the same serial, and J-Link cannot tell them "
                         "apart. Unplug the others, or use a J-Link wrapper that shows only the "
                         "wanted probe.")
            return f"{words} Found: {', '.join(serials)}."
        found = ", ".join(chosen.candidates or places or serials)
        path = chosen.usb_path or "<its USB path>"
        return ("Several J-Link probes have the same serial, and J-Link cannot tell them apart. Use "
                "a J-Link wrapper that shows only the wanted probe and prints "
                f"{HANDSHAKE_PREFIX}{path}. Found: {found}. {program}")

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
        chunk = (f"## {label} script (exactly as sent)\n{js.full_script(script)}\n"
                 f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n{more}")
        try:
            if self.transcript_path is None:
                self.transcript_path = _create(self.log_path, f"# {self.title}\n{chunk}")
            else:
                _write(self.transcript_path, os.O_APPEND, chunk)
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


def _tell(text: str) -> None:
    """A line on stderr for a command that ends without an envelope."""
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # the terminal is gone (SIGHUP)


def _not_in_the_list(serial: str | None) -> str:
    return (f"The probe with serial {serial} is on USB, but J-Link does not find it. Check that "
            "your user may open USB devices (the SEGGER udev rules), then run the command again.")


def _option(selection: Any) -> str:
    """Where the serial number of `selection` came from."""
    return ("`jlink_serial` in the build's system manifest"
            if selection.source == "flash_args.jlink_serial" else "--probe-serial")


def _probes(found: Any) -> str:
    """`3-4.1 (serial 1), 3-4.2 (serial 2)` from a `probe_set`."""
    return ", ".join(f"{path} (serial {sn})" for path, sn in sorted(found or ())) or "none"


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


def another_serial(now: str, before: str | None) -> str:
    return (f"J-Link now finds another probe (serial {now}) than the one tan checked first "
            f"(serial {before}). Check which board is connected and run the command again.")


def _usb_change(guard: Any) -> _Check | None:
    """What happened on USB to the selected probe since the selection, or `None`. Other probes
    may come and go as long as the serial number still names only this one. A probe that is only
    missing may be re-enumerating; another one in its place is a different bench."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    try:
        now = probe_set((guard.enumerate_probes or fc.enumerate_jlinks)())
    except ProbeEnumerationError as err:
        # Not "lost": tan does not know which probes are there.
        return _Check(Outcome.FAILED, CODE_VERIFY_FAILED, (
            f"tan cannot read the list of USB devices ({err}), so it does not know which probe is "
            "connected. Correct that and run the command again."))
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
    return _Check(Outcome.PROBE_CHANGED, CODE_VERIFY_FAILED, (
        "The J-Link probes on USB changed after tan selected one. Check which board is connected "
        f"and run the command again. Before: {_probes(guard.snapshot)}. Now: {_probes(now)}."))


def connection_data(
    cause: Cause | None, attempts: Sequence[js.Attempt] = (), transcript_path: str | None = None
) -> dict[str, Any]:
    return {"cause": cause.value if cause else None, "attempts": [a.as_dict() for a in attempts],
            "transcriptPath": transcript_path}


# ── a selection that refused, before any session ────────────────────────────


def selection_cause(selection: Any) -> Cause | None:
    """`None` when tan could not even list the USB devices: it does not know the reason."""
    if selection.refusal_code == CODE_AMBIGUOUS:
        return Cause.SEVERAL_PROBES
    known = selection.refusal_code == CODE_NOT_FOUND and selection.visible is not None
    return Cause.NO_PROBE if known else None


def selection_words(selection: Any, snapshot: Any) -> str:
    """The message for it. `selection.refusal` is worded for `tan flash`, which writes."""
    found = f"Found: {_probes(snapshot)}."
    if selection.refusal_code == CODE_AMBIGUOUS:
        if selection.serial is None:
            if len({serial for _path, serial in snapshot or ()}) == 1:
                return ("Several J-Link probes with the same serial are connected and tan cannot "
                        f"tell which one to use. Choose one with --probe-usb-path. {found}")
            return f"{js.SENTENCES[Cause.SEVERAL_PROBES]} {found}"
        return (f"Several J-Link probes have the serial {selection.serial}. Choose one with "
                f"--probe-usb-path. {found}")
    if selection.refusal_code == CODE_NOT_FOUND and selection.visible is not None:
        what, option = ((f"at USB path {selection.usb_path}", "the path") if selection.usb_path
                        else (f"with serial {selection.serial}", "the serial"))
        return (f"There is no J-Link probe {what}. Check {option} and the cable, then run the "
                f"command again. {found}")
    if selection.refusal_code == CODE_CONFLICT:
        return (f"The probe at USB path {selection.usb_path} has the serial {selection.serial}, but "
                "--probe-serial names another one. Give only one of the two options, or matching "
                f"ones. {found}")
    if selection.source == "cli-usb-path":
        return (f"tan cannot find a probe by USB path on this computer, so --probe-usb-path "
                f"{selection.usb_path} does not work here. Use --probe-serial.")
    if selection.source == "cli-serial":
        return ("The value of --probe-serial is not a J-Link serial number. Give the number that "
                "is printed on the probe.")
    why = (selection.refusal or "").partition("; refusing")[0]
    return (f"tan {why}, so it does not know which probe is connected. Correct that and run the "
            "command again.")
