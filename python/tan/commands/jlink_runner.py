# SPDX-License-Identifier: Apache-2.0
"""The one place that runs J-Link sessions, for the commands that moved here
(tan-cli#1693): `tan probe` and `tan reset` today.

`JlinkRunner` runs one `Job` after the other for one command: it checks the selected probe
before each attempt, starts J-Link (`tan.commands.jlink_process`), checks that the session
used the same probe, applies the policy of `tan.core.jlink_session`, keeps the transcript
and records every attempt for `data.connection`."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from tan.commands.jlink_process import Spawned, spawn
from tan.core import jlink_session as js
from tan.core.jlink_binary import JlinkBinary, resolve_jlink
from tan.core.jlink_output import JlinkFacts, read
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS,
    CODE_NOT_FOUND,
    CODE_VERIFY_FAILED,
    HANDSHAKE_PREFIX,
    ProbeEnumerationError,
    canon_serial,
    parse_handshakes,
    parse_show_emu_list,
    probe_set,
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
    #: the SW-DP ID the board must show, for the "never repeat on a wrong chip" rule
    expected_dpidr: str | None = None
    timeout_s: float | None = None
    #: runs before every attempt (clear what an earlier attempt left on the host)
    prepare: Callable[[], None] | None = None
    #: runs once before the first attempt: is it the expected board? Needed for a write.
    identify: Callable[[], bool] | None = None
    #: MRAM write only: does a separate read of the memory match? Without it the write state
    #: is never `done`.
    read_back: Callable[[], bool] | None = None

    @property
    def limit_s(self) -> float:
        return self.timeout_s or js.time_limit_s(self.kind)


@dataclass
class _Tally:
    """The attempts one `run` started."""

    first_row: int
    seen: list[JlinkFacts] = field(default_factory=list)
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
    #: the total time limit of the command and when it ends (`js.command_limit_s`)
    limit_s: float = 0.0
    started: float | None = None

    def connection(self) -> dict[str, Any]:
        """The envelope's `data.connection`."""
        return connection_data(self.cause, self.attempts, self.transcript_path)

    def _left(self) -> float:
        return self.started + self.limit_s - _clock() if self.started is not None else 0.0

    def _too_late(self) -> bool:
        """Too little time is left for another start (`js.MIN_START_S`)."""
        return self._left() < js.MIN_START_S

    def run(self, job: Job) -> js.SessionResult:
        """The session, with the repeats its kind allows."""
        missing = js.missing_checks(
            job.kind, probe_check=self.guard is not None, identify=job.identify is not None,
            expected_dpidr=job.expected_dpidr is not None, check=job.check is not None)
        if missing:
            raise ValueError(f"a {job.kind} session needs {', '.join(missing)}")
        self.started = _clock() if self.started is None else self.started
        self.limit_s = max(self.limit_s, js.command_limit_s(job.limit_s))
        tally = _Tally(len(self.attempts))
        if job.identify is not None and not job.identify():
            return self._result(job, Outcome.FAILED, self.cause, tally, refused=True,
                                problem="the board was not identified, so nothing was written")
        tries = 0
        while True:
            tries += 1
            if job.prepare is not None:
                job.prepare()
            label = job.label if tries == 1 else f"{job.label} (retry)"
            stop = self._verify(label)
            if stop is not None:
                return self._refused(job, stop, tally)
            step, result = self._attempt(job, label, tries, tally)
            if step is not Step.RETRY or self._too_late():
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
        words, problem = self._other_probe(job.kind, facts), _problem(out, job, facts)
        outcome = Outcome.PROBE_CHANGED if words else self._judge(out, problem)
        self._row(job.label, job.kind, n, outcome, out)
        tally.outcomes.append(outcome)
        if out.started:
            tally.seen.append(facts)
        self.probe_seen = self.probe_seen or facts.probe_opened
        identity = js.identity_in(facts, job.expected_dpidr)
        step = js.next_step(
            job.kind, outcome, n, identity=identity, connects=js.connects(job.script),
            reset_seen=facts.reset_fallback is not None, stopped=out.stopped)
        matched = outcome is Outcome.OK and job.read_back is not None and job.read_back()
        if outcome is Outcome.OK and job.read_back is not None and not matched:
            outcome, problem = Outcome.FAILED, "the memory does not have the written content"
        return step, self._result(
            job, outcome, js.cause_of(outcome, identity), tally, problem=problem, words=words,
            returncode=out.returncode, stopped=out.stopped, limit_s=out.limit_s, read_back=matched)

    def _spawn(
        self, label: str, script: str, kind: Kind, limit_s: float, options: Sequence[str] = ()
    ) -> Spawned:
        """Start J-Link once and add it to the transcript, also when tan is interrupted."""
        argv = js.session_argv(options)
        if kind not in (Kind.RAM_LOAD, Kind.MRAM_WRITE):  # never cut a write short
            limit_s = min(limit_s, self._left())
        try:
            out = spawn(argv, script, limit_s, self.binary.path,
                        extra_env=self.guard.env() if self.guard is not None else None,
                        script_prefix=self.script_prefix)
        except BaseException as err:
            cut = getattr(err, "jlink_output", None) or Spawned(stderr="tan was interrupted")
            self._log(f"{label} (interrupted)", script, cut)
            raise
        out.limit_s = limit_s
        self._log(label, script, out)
        return out

    def _judge(self, out: Spawned, problem: str | None) -> Outcome:
        return js.classify(
            out.stdout, out.stderr, out.returncode, started=out.started, timed_out=out.timed_out,
            problem=problem, probe_seen=self.probe_seen)

    def _row(
        self, label: str, kind: Kind, n: int, outcome: Outcome, out: Spawned | None = None
    ) -> None:
        ran = out is not None and out.started
        self.attempts.append(js.Attempt(
            label, kind, n, outcome, out.returncode if ran else None,
            starts=read(out.text).starts if ran else 1))

    def _refused(self, job: Job, check: _Check, tally: _Tally) -> js.SessionResult:
        """The result when the probe check stopped the run: it describes that check."""
        return self._result(
            job, check.outcome, js.cause_of(check.outcome), tally, refused=True,
            problem=check.problem, words=check.words, returncode=self.attempts[-1].returncode,
            stopped=check.out.stopped, limit_s=check.out.limit_s)

    def _result(
        self, job: Job, outcome: Outcome, cause: Cause | None, tally: _Tally, *,
        read_back: bool = False, **facts: Any
    ) -> js.SessionResult:
        self.cause = cause
        state = js.write_state(job.kind, tally.outcomes, read_back=read_back)
        return js.SessionResult(
            job.kind, outcome, cause, tuple(self.attempts[tally.first_row:]), self.transcript_path,
            seen=tuple(tally.seen), write_state=state, ended_at=tally.ended_at,
            program=self.binary.path, script=tally.script, **facts)

    # -- the same probe, before and after each attempt --

    def _verify(self, label: str) -> _Check | None:
        """`None` when the selected probe, and only it, would be opened. The check reads
        only, so it follows the `identify` policy whatever the session does."""
        guard = self.guard
        if guard is None:
            return None
        guard.tripped = guard.tripped_code = None
        tries = 0
        while True:
            tries += 1
            check = self._check_probe(label, tries)
            step = js.next_step(Kind.IDENTIFY, check.outcome, tries, stopped=check.out.stopped)
            if step is Step.DONE:
                return None
            if step is Step.STOP or self._too_late():
                guard.tripped, guard.tripped_code = check.words or check.problem, check.code
                return check
            _sleep(js.RETRY_DELAY_S)

    def _check_probe(self, label: str, n: int) -> _Check:
        """One probe check: the USB list, `ShowEmuList`, and the USB list again, because the
        listing can take most of a minute."""
        name = f"probe check before {label}"
        late = _Check(Outcome.TIMED_OUT, CODE_VERIFY_FAILED, js.out_of_time(self.limit_s))
        check = late if self._too_late() else _usb_change(self.guard)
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
                check = late if self._too_late() else _usb_change(self.guard) or check
        else:
            check = _Check(outcome, CODE_VERIFY_FAILED, problem=problem)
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
            self.usb_path = places[0] if places else self.usb_path
            if guard.echo is not None and isolation is not None:
                guard.echo["isolation"] = isolation
            return _Check(Outcome.OK)
        if code == CODE_AMBIGUOUS:
            if len(places) == 1 and path is not None and places != [path]:
                return _Check(Outcome.PROBE_CHANGED, code, (
                    f"The J-Link wrapper shows the probe at USB path {places[0]}, but {path} was "
                    "selected. Set the wrapper to that path, or select the other one."))
            return _Check(Outcome.SEVERAL_PROBES, code, self._several(serials, places))
        if serials and not self.probe_seen:
            return _Check(Outcome.NO_PROBE, code, (
                f"J-Link does not find the probe with serial {want}. Check --probe-serial and the "
                f"cable, then run the command again. Found: {', '.join(serials)}."))
        if serials and chosen.serial is None:
            return _Check(Outcome.PROBE_CHANGED, code, (
                f"J-Link now finds another probe (serial {serials[0]}) than the one tan checked "
                f"first (serial {want}). Check which board is connected and run the command again."))
        if chosen.serial is not None and chosen.visible:  # `_usb_change` has just seen it
            return _Check(Outcome.PROBE_LOST, code, (
                f"The probe with serial {want} is on USB, but J-Link does not find it. Check that "
                "your user may open USB devices (the SEGGER udev rules), then run the command "
                "again."))
        return _Check(Outcome.PROBE_LOST if self.probe_seen else Outcome.NO_PROBE, code)

    def _several(self, serials: list[str], places: list[str]) -> str:
        chosen, program = self.guard.selection, f"J-Link program: {self.binary.path}."
        if chosen.serial is None:
            return f"{js.SENTENCES[Cause.SEVERAL_PROBES]} Found: {', '.join(serials)}."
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

    def _log(self, label: str, script: str, out: Spawned) -> None:
        """Add one attempt to the transcript file now, so it survives whatever comes next."""
        if self.transcript_error is not None:
            return
        chunk = (f"## {label} script (exactly as sent)\n{js.full_script(script)}\n"
                 f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n")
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
        from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

        return fc._capture_tail(out) or "J-Link failed"
    return job.check(facts) if job is not None and job.check is not None else None


def _probes(found: Any) -> str:
    """`3-4.1 (serial 1), 3-4.2 (serial 2)` from a `probe_set`."""
    return ", ".join(f"{path} (serial {sn})" for path, sn in sorted(found or ())) or "none"


def _usb_change(guard: Any) -> _Check | None:
    """A change of the visible probes since the selection, or `None`. A probe that is only
    missing may be re-enumerating; a new or another one is a different bench."""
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
    if now is not None and now < guard.snapshot:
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
            return f"{js.SENTENCES[Cause.SEVERAL_PROBES]} {found}"
        return (f"Several J-Link probes have the serial {selection.serial}. Choose one with "
                f"--probe-usb-path. {found}")
    if selection.refusal_code == CODE_NOT_FOUND and selection.visible is not None:
        what, option = ((f"at USB path {selection.usb_path}", "the path") if selection.usb_path
                        else (f"with serial {selection.serial}", "the serial"))
        return (f"There is no J-Link probe {what}. Check {option} and the cable, then run the "
                f"command again. {found}")
    if selection.source == "cli-usb-path" and selection.visible is None:
        return (f"tan cannot find a probe by USB path on this computer, so --probe-usb-path "
                f"{selection.usb_path} does not work here. Use --probe-serial.")
    return selection.refusal or ""
