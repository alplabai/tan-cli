# SPDX-License-Identifier: Apache-2.0
"""One J-Link process: start it, wait for it, and stop it with everything it started
(tan-cli#1693). `tan.commands.jlink_runner` decides what is run and what follows.

What cannot be covered on Linux: a tan that is itself killed with SIGKILL leaves J-Link
running, and a program that moves J-Link to another session (`setsid`) hides it from the
process group. Such a survivor is noticed while it holds J-Link's output open."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from tan.core import jlink_session as js
from tan.core.subprocess_env import spawn_env

#: Seconds a stopped process tree gets to end by itself, and then to be gone.
_TERM_GRACE_S = 2.0
_KILL_GRACE_S = 2.0


@dataclass
class Spawned:
    """One finished J-Link process."""

    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    started: bool = True
    timed_out: bool = False
    #: `False` when a part of the process tree survived, or tan does not know
    stopped: bool = True
    #: the system's reason when J-Link was not started
    error: str | None = None
    limit_s: float = 0.0

    @property
    def success(self) -> bool:
        return self.started and not self.timed_out and self.returncode == 0

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


def _not_started(reason: str) -> Spawned:
    return Spawned(stderr=f"could not spawn: {reason}", started=False, error=reason)


def spawn(
    argv: Sequence[str], script: str, timeout: float, exe: str, *,
    extra_env: Mapping[str, str] | None = None, script_prefix: str = "tan-jlink-",
) -> Spawned:
    """Start `exe` once on `script` (behind the fixed preamble; `argv` is `session_argv`'s)
    and wait at most `timeout` seconds."""
    path = None
    try:
        try:
            handle, path = tempfile.mkstemp(prefix=script_prefix, suffix=".jlink")
            # newline="": a `\r` would end up inside a script argument on Windows.
            with os.fdopen(handle, "w", encoding="utf-8", newline="") as fh:
                fh.write(js.full_script(script))
        except OSError as err:
            return _not_started(f"cannot write its script file: {err}")
        return run_process([*argv, path], exe, timeout, extra_env)
    finally:
        if path is not None:
            _unlink(path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class _Signals:
    """While J-Link runs, the first Ctrl-C, SIGTERM or SIGHUP raises in tan, so that tan stops
    J-Link before it ends. Later ones do nothing: they must not interrupt the stopping. A
    signal during the start of the process waits for `ready`."""

    _NAMES = ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK")

    def __init__(self) -> None:
        self._old: dict[int, Any] = {}
        self._got: int | None = None
        self._ready = self._raised = False

    def __enter__(self) -> _Signals:
        if threading.current_thread() is threading.main_thread():
            for number in (getattr(signal, n, None) for n in self._NAMES):
                # An ignored signal (`nohup`) stays ignored.
                if number is not None and signal.getsignal(number) not in (signal.SIG_IGN, None):
                    self._old[number] = signal.signal(number, self._handle)
        return self

    def __exit__(self, kind: Any, *_exc: Any) -> None:
        for number, handler in self._old.items():
            signal.signal(number, handler)
        if kind is None:
            self.ready()

    def ready(self) -> None:
        self._ready = True
        if self._got is not None and not self._raised:
            self._raise(self._got)

    def _handle(self, number: int, _frame: Any) -> None:
        if self._got is None:
            self._got = number
            if self._ready:
                self._raise(number)

    def _raise(self, number: int) -> None:
        self._raised = True
        raise KeyboardInterrupt if number == signal.SIGINT else SystemExit(128 + number)


def run_process(
    argv: list[str], exe: str, timeout: float, extra_env: Mapping[str, str] | None = None
) -> Spawned:
    """Run `exe`. An exception that ends the wait carries the output so far as `jlink_output`."""
    if exe.lower().endswith((".cmd", ".bat")):
        argv = [exe, *argv[1:]]  # cmd.exe runs argv[0], whatever `executable` says
    with _Signals() as signals:
        try:
            proc, job = _start(argv, exe, extra_env)
        except (OSError, ValueError) as err:
            return _not_started(getattr(err, "strerror", None) or str(err))
        try:
            signals.ready()
            return _wait(proc, job, timeout)
        except BaseException as err:
            # Ctrl-C reaches tan only: J-Link is in another process group and would keep the probe.
            kill_tree(proc, job)
            out, err_text, _closed = _drain(proc)
            err.jlink_output = Spawned(out, f"{err_text.rstrip()}\ntan was interrupted".lstrip())
            raise
        finally:
            if job is not None:
                job.close()


def _start(
    argv: list[str], exe: str, extra_env: Mapping[str, str] | None
) -> tuple[subprocess.Popen, Any]:
    """The process and, on Windows, the job object it runs in."""
    where: dict[str, Any] = {"start_new_session": True}  # its own process group, for `kill_tree`
    if os.name == "nt":
        from tan.commands.jlink_win_job import (  # noqa: PLC0415 -- Windows only
            CREATE_SUSPENDED, start_in_job,
        )

        where = {"creationflags": CREATE_SUSPENDED}
    proc = subprocess.Popen(  # noqa: S603 -- `exe` is the resolved trusted program
        argv, executable=exe, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        env=spawn_env(extra_env), **where)
    return proc, start_in_job(proc) if os.name == "nt" else None


def _wait(proc: subprocess.Popen, job: Any, timeout: float) -> Spawned:
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        gone = kill_tree(proc, job)
        out, err, closed = _drain(proc)
        how = "was killed" if gone and closed else "could not be stopped completely"
        note = f"timed out after {timeout:.0f}s and {how}"
        return Spawned(out, f"{err.rstrip()}\n{note}".lstrip(), -1, timed_out=True,
                       stopped=gone and closed)
    # A wrapper that crashed or gave up can leave J-Link behind.
    stopped = proc.returncode == 0 or kill_tree(proc, job)
    return Spawned(out or "", err or "", proc.returncode, stopped=stopped)


def _drain(proc: subprocess.Popen) -> tuple[str, str, bool]:
    """What the stopped process had printed, and whether its output is closed. An output that
    stays open is held by a survivor."""
    try:
        out, err = proc.communicate(timeout=_KILL_GRACE_S)
        return out or "", err or "", True
    except subprocess.TimeoutExpired as exc:
        return _text(exc.output), _text(exc.stderr), False
    except (OSError, ValueError):
        return "", "", False


def _text(raw: Any) -> str:
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw or ""


def kill_tree(proc: subprocess.Popen, job: Any = None) -> bool:
    """Stop `proc` and everything it started; whether all of it is proven to be gone."""
    if job is not None:
        return job.stop(_KILL_GRACE_S)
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
            pass  # there is something tan may not signal, so it is not known to be gone
        if time.monotonic() >= end:
            return False
        time.sleep(0.02)


def _kill_tree_windows(proc: subprocess.Popen) -> bool:
    """Without a job object. taskkill cannot find the children of a process that has ended."""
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
