# SPDX-License-Identifier: Apache-2.0
"""The one place that starts J-Link for the commands that use `tan.core.jlink_session`
(tan-cli#1693): `tan probe` and `tan reset` today.

A `JlinkRunner` serves one command run. For every session it checks the selected probe
again (`ShowEmuList` and the USB device list, the check `tan flash` does), starts J-Link
with `-NoGui 1`, keeps the script and the output in the transcript file, and repeats the
session only when `jlink_session.next_step` allows it. A session over its time limit is
stopped with its whole process tree: on a test bench J-Link runs below a wrapper script,
and a J-Link that survives the wrapper keeps the probe."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from tan.core import jlink_session as js
from tan.core.jlink_binary import JlinkBinary, resolve_jlink
from tan.core.jlink_output import JlinkFacts, read
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS,
    CODE_NOT_FOUND,
    CODE_VERIFY_FAILED,
    ProbeEnumerationError,
    parse_show_emu_list,
    probe_set,
    snapshot_drift,
    verify_listing,
)
from tan.core.jlink_session import Cause, Kind, Outcome, Step
from tan.core.subprocess_env import spawn_env

#: The probe check's script; `tan probe` reports it as `data.guard.script`.
LISTING = "ShowEmuList\nexit\n"
#: Seconds a stopped process tree gets to end by itself, and then to be gone.
_TERM_GRACE_S = 2.0
_KILL_GRACE_S = 2.0
_sleep = time.sleep


def find_jlink(cli_path: str | None, project_dir: str | None) -> JlinkBinary | None:
    """The trusted J-Link program (`resolve_jlink`: never the project's `.venv`)."""
    return resolve_jlink(cli_path, project_dir=project_dir)


# ── one process ─────────────────────────────────────────────────────────────


@dataclass
class Spawned:
    """One finished J-Link process."""

    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    started: bool = True
    timed_out: bool = False
    #: `False` when a timed-out process tree could not be stopped completely
    stopped: bool = True

    @property
    def success(self) -> bool:
        return self.started and not self.timed_out and self.returncode == 0

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


def spawn(
    argv: Sequence[str], script: str, timeout: float, exe: str, *,
    extra_env: Mapping[str, str] | None = None, script_prefix: str = "tan-jlink-",
) -> Spawned:
    """Start `exe` once on `script` (behind the fixed preamble; `argv` is `session_argv`'s)
    and wait at most `timeout` seconds."""
    try:
        handle, path = tempfile.mkstemp(prefix=script_prefix, suffix=".jlink")
    except OSError as err:
        return Spawned(stderr=f"could not write the J-Link Commander script: {err}")
    try:
        # newline="": a `\r` would end up inside a script argument on Windows.
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as fh:
            fh.write(js.full_script(script))
        return run_process([*argv, path], exe, timeout, extra_env)
    except OSError as err:
        return Spawned(stderr=f"could not write the J-Link Commander script: {err}")
    finally:
        _unlink(path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def run_process(
    argv: list[str], exe: str, timeout: float, extra_env: Mapping[str, str] | None = None
) -> Spawned:
    if exe.lower().endswith((".cmd", ".bat")):
        argv = [exe, *argv[1:]]  # cmd.exe runs argv[0], whatever `executable` says
    try:
        proc = subprocess.Popen(  # noqa: S603 -- `exe` is the resolved trusted program
            argv, executable=exe, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            env=spawn_env(extra_env),
            start_new_session=True,  # its own process group, for `kill_tree`; no-op on Windows
        )
    except (OSError, ValueError) as err:
        return Spawned(stderr=f"could not spawn: {err}", started=False)
    try:
        out, err_text = proc.communicate(timeout=timeout)
        return Spawned(out or "", err_text or "", proc.returncode)
    except subprocess.TimeoutExpired:
        stopped = kill_tree(proc)
        out, err_text = _drain(proc)
        how = "was killed" if stopped else "could not be stopped completely"
        note = f"timed out after {timeout:.0f}s and {how}"
        return Spawned(out, f"{err_text.rstrip()}\n{note}".lstrip(), -1, timed_out=True,
                       stopped=stopped)
    except BaseException:
        # Ctrl-C reaches tan only: J-Link is in another process group and would keep the probe.
        kill_tree(proc)
        raise


def _drain(proc: subprocess.Popen) -> tuple[str, str]:
    """What the stopped process had printed. Bounded: a survivor can hold the pipe open."""
    try:
        out, err = proc.communicate(timeout=_KILL_GRACE_S)
        return out or "", err or ""
    except subprocess.TimeoutExpired as exc:
        return _text(exc.output), _text(exc.stderr)
    except (OSError, ValueError):
        return "", ""


def _text(raw: Any) -> str:
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or ""


def kill_tree(proc: subprocess.Popen) -> bool:
    """Stop `proc` and everything it started; whether all of it is gone."""
    if os.name == "nt":
        return _kill_tree_windows(proc)
    # `start_new_session` made `proc.pid` the group's ID, also after `proc` itself has ended.
    for sig, grace in ((signal.SIGTERM, _TERM_GRACE_S), (signal.SIGKILL, _KILL_GRACE_S)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass  # all gone, or some run as another user: `_group_ended` tells which
        if _group_ended(proc, grace):
            return True
    return False


def _group_ended(proc: subprocess.Popen, grace_s: float) -> bool:
    end = time.monotonic() + grace_s
    while True:
        proc.poll()  # reap it, or it still counts as a member
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            if sys.platform == "darwin":  # what macOS answers for ended, unreaped members
                return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)


def _kill_tree_windows(proc: subprocess.Popen) -> bool:
    from tan.commands.build.execute import _taskkill_program  # noqa: PLC0415

    taskkill = _taskkill_program()
    try:
        if taskkill is not None:
            done = subprocess.run(  # noqa: S603
                [taskkill, "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                env=spawn_env(), timeout=30, check=False)
            proc.wait(timeout=_KILL_GRACE_S)
            return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    proc.kill()  # reaches only the direct child, so the tree is not known to be gone
    return False


# ── the transcript file ─────────────────────────────────────────────────────


def transcript_file(name: str, build_root: str | None = None) -> str:
    """Where a command run keeps its J-Link transcript: `<build root>/flash-logs`, or without
    a build root one stable cache directory (`$XDG_CACHE_HOME/tan/probe-logs`, else
    `~/.cache/tan/probe-logs`); the oldest files are pruned in both."""
    if build_root and os.path.isdir(build_root):
        directory = os.path.join(build_root, "flash-logs")
    else:
        root = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        directory = os.path.join(root, "tan", "probe-logs")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    return os.path.join(directory, re.sub(r"[^A-Za-z0-9._-]", "_", f"{name}-{stamp}.log"))


def _append(path: str, text: str) -> None:
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


# ── sessions ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Job:
    """One session to run."""

    kind: Kind
    label: str
    script: str
    #: J-Link options beside the ones every session gets
    options: Sequence[str] = ()
    #: may object to a session that exited 0
    check: Callable[[JlinkFacts], str | None] | None = None
    #: the SW-DP ID the board must show, for the "never repeat on a wrong chip" rule
    expected_dpidr: str | None = None
    #: the session halts the core, so it is repeated only when it never reached the target
    halts: bool = False
    timeout_s: float | None = None
    #: runs before every attempt (clear what an earlier attempt left on the host)
    prepare: Callable[[], None] | None = None
    #: MRAM write only: identify the board again; without it a write is never repeated
    identify: Callable[[], bool] | None = None
    extra_env: Mapping[str, str] | None = None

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


@dataclass
class JlinkRunner:
    """The J-Link sessions of one command run. `guard` is a `flash_cmd._ProbeGuard` (or
    `None` when there is nothing to check); a refusal sets its `tripped` / `tripped_code`."""

    binary: JlinkBinary
    title: str
    log_path: str
    guard: Any = None
    script_prefix: str = "tan-jlink-"
    attempts: list[js.Attempt] = field(default_factory=list)
    cause: Cause | None = None
    transcript_path: str | None = None
    transcript_error: str | None = None
    #: a probe answered in this run, so a missing one is lost rather than never there
    probe_seen: bool = False

    def connection(self) -> dict[str, Any]:
        """The envelope's `data.connection`."""
        return connection_data(self.cause, self.attempts, self.transcript_path)

    def run(self, job: Job) -> js.SessionResult:
        """The session, with the repeats its kind allows."""
        tally = _Tally(len(self.attempts))
        tries = 0
        while True:
            tries += 1
            label = job.label if tries == 1 else f"{job.label} (retry)"
            refused = self._verify(label)
            if refused is not None:
                return self._refused(job, refused, tally)
            if job.prepare is not None:
                job.prepare()
            out = self._start(job)
            tally.ended_at = time.monotonic()
            facts = read(out.text)
            problem = _problem(out, job, facts)
            outcome = self._note(job.label, job.kind, tries, out, problem)
            tally.seen.append(facts)
            tally.outcomes.append(outcome)
            self._log(label, job.script, out)
            self.probe_seen = self.probe_seen or facts.probe_opened
            identity = js.identity_in(facts, job.expected_dpidr)
            step = js.next_step(job.kind, outcome, tries, identity=identity, halts=job.halts,
                                stopped=out.stopped)
            if step in (Step.RETRY, Step.IDENTIFY_THEN_RETRY):
                _sleep(js.RETRY_DELAY_S)
                if step is Step.RETRY or (job.identify is not None and job.identify()):
                    continue
            return self._result(job, outcome, js.cause_of(outcome, identity), tally,
                                problem=problem, returncode=out.returncode, stopped=out.stopped)

    def _start(self, job: Job) -> Spawned:
        guard_env = self.guard.env() if self.guard is not None else None
        env = {**(guard_env or {}), **(job.extra_env or {})}
        return spawn(js.session_argv(job.options), job.script, job.limit_s, self.binary.path,
                     extra_env=env or None, script_prefix=self.script_prefix)

    def _note(self, label: str, kind: Kind, n: int, out: Spawned, problem: str | None) -> Outcome:
        outcome = js.classify(
            out.stdout, out.stderr, out.returncode, started=out.started, timed_out=out.timed_out,
            problem=problem, probe_seen=self.probe_seen)
        self._row(label, kind, n, outcome, out.returncode if out.started else None)
        return outcome

    def _row(self, label: str, kind: Kind, n: int, outcome: Outcome, rc: int | None) -> None:
        self.attempts.append(js.Attempt(label, kind, n, outcome, rc))

    def _refused(self, job: Job, outcome: Outcome, tally: _Tally) -> js.SessionResult:
        """The result when the probe check stopped the run: it describes that check."""
        return self._result(
            job, outcome, js.cause_of(outcome), tally, refused=True, problem=self.guard.tripped,
            returncode=self.attempts[-1].returncode, limit_s=js.time_limit_s(Kind.IDENTIFY))

    def _result(
        self, job: Job, outcome: Outcome, cause: Cause | None, tally: _Tally, **facts: Any
    ) -> js.SessionResult:
        self.cause = cause
        return js.SessionResult(
            job.kind, outcome, cause, tuple(self.attempts[tally.first_row:]), self.transcript_path,
            seen=tuple(tally.seen), write_state=js.write_state(job.kind, tally.outcomes),
            ended_at=tally.ended_at, **{"limit_s": job.limit_s, **facts})

    # -- the probe check before each attempt --

    def _verify(self, label: str) -> Outcome | None:
        """`None` when the selected probe, and only it, would be opened. The check reads
        only, so it follows the `identify` policy whatever the session does."""
        guard = self.guard
        if guard is None:
            return None
        guard.tripped = guard.tripped_code = None
        tries = 0
        while True:
            tries += 1
            outcome, code, message, stopped = self._check_probe(label, tries)
            step = js.next_step(Kind.IDENTIFY, outcome, tries, stopped=stopped)
            if step is Step.DONE:
                self.probe_seen = True
                return None
            if step is Step.STOP:
                guard.tripped, guard.tripped_code = message, code
                return outcome
            _sleep(js.RETRY_DELAY_S)

    def _check_probe(self, label: str, n: int) -> tuple[Outcome, str | None, str | None, bool]:
        """One probe check: `(outcome, flash.probe-* suffix, message, stopped)`."""
        name = f"probe check before {label}"
        moved = _usb_change(self.guard)
        if moved is not None:
            self._row(name, Kind.IDENTIFY, n, moved[0], None)
            return moved[0], CODE_VERIFY_FAILED, moved[1], True
        out = spawn(js.session_argv(), LISTING, js.time_limit_s(Kind.IDENTIFY), self.binary.path,
                    extra_env=self.guard.env(), script_prefix=self.script_prefix)
        self._log(f"guard before {label}: ShowEmuList", LISTING, out)
        if not out.success:
            tail = (out.stderr.strip() or out.stdout.strip())[-300:]
            message = (f"the read-only J-Link listing did not complete cleanly (rc {out.returncode}: "
                       f"{tail or 'no output'}); a partial listing proves nothing about which probe "
                       "would be opened. Refusing to go on.")
            outcome = self._note(name, Kind.IDENTIFY, n, out, message)
            return outcome, CODE_VERIFY_FAILED, message, out.stopped
        outcome, code, message = self._judge_listing(out.text)
        self._row(name, Kind.IDENTIFY, n, outcome, out.returncode)
        return outcome, code, message, True

    def _judge_listing(self, listing: str) -> tuple[Outcome, str | None, str | None]:
        from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

        guard, chosen = self.guard, self.guard.selection
        code, message, isolation = verify_listing(
            chosen.serial, chosen.usb_path, chosen.candidates, listing)
        if code is None:
            if guard.echo is not None and isolation is not None:
                guard.echo["isolation"] = isolation
            return Outcome.OK, None, None
        if code == CODE_AMBIGUOUS:
            hinted = fc._usb_path_hint(code, message, guard, self.binary.path)
            return Outcome.SEVERAL_PROBES, code, hinted
        # Not listed: gone when tan had seen it (or its serial on USB), else never there.
        seen = self.probe_seen or chosen.serial is not None or bool(parse_show_emu_list(listing))
        return (Outcome.PROBE_LOST if seen else Outcome.NO_PROBE), code, message

    # -- transcript --

    def _log(self, label: str, script: str, out: Spawned) -> None:
        """Add one attempt to the transcript file now, so it survives whatever comes next."""
        from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

        if self.transcript_error is not None:
            return
        chunk = (f"## {label} script (exactly as sent)\n{js.full_script(script)}\n"
                 f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n")
        try:
            if self.transcript_path is None:
                self.transcript_path = fc._write_transcript(
                    self.log_path, f"# {self.title}\n{chunk}")
            else:
                _append(self.transcript_path, chunk)
        except OSError as err:
            self.transcript_error = str(err)


def _problem(out: Spawned, job: Job, facts: JlinkFacts) -> str | None:
    """Why the attempt failed, in J-Link's last words or the caller's; `None` when it passed."""
    if not out.success:
        from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

        return fc._capture_tail(out) or "J-Link failed"
    return job.check(facts) if job.check is not None else None


def _usb_change(guard: Any) -> tuple[Outcome, str] | None:
    """A change of the visible probes since the selection, or `None`. A probe that is only
    missing may be re-enumerating; a new or another one is a different bench."""
    from tan.commands import flash_cmd as fc  # noqa: PLC0415 -- flash will import this module

    try:
        now = (guard.enumerate_probes or fc.enumerate_jlinks)()
    except ProbeEnumerationError as err:
        # Not "lost": tan does not know which probes are there.
        return Outcome.FAILED, f"cannot read the USB device tree reliably ({err}); refusing to go on."
    drift = snapshot_drift(guard.snapshot, now)
    if drift is None:
        return None
    current = probe_set(now)
    only_missing = current is not None and current < guard.snapshot
    return (Outcome.PROBE_LOST if only_missing else Outcome.PROBE_CHANGED), drift


def connection_data(
    cause: Cause | None, attempts: Sequence[js.Attempt] = (), transcript_path: str | None = None
) -> dict[str, Any]:
    return {"cause": cause.value if cause else None, "attempts": [a.as_dict() for a in attempts],
            "transcriptPath": transcript_path}


def selection_cause(selection: Any) -> Cause | None:
    """The cause when the probe selection itself refused, before any session."""
    return {CODE_AMBIGUOUS: Cause.SEVERAL_PROBES, CODE_NOT_FOUND: Cause.NO_PROBE}.get(
        selection.refusal_code)
