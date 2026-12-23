# SPDX-License-Identifier: Apache-2.0
"""One J-Link process: start it, wait for it, and stop it with everything it started
(tan-cli#1693). `tan.commands.jlink_runner` decides what is run and what follows;
`jlink_proc_tree` (Linux, macOS) and `jlink_win_job` (Windows) know what belongs to it.

What cannot be covered: on Linux and macOS a tan that is itself killed with SIGKILL leaves
J-Link running."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from tan.commands import jlink_proc_tree as pt
from tan.core import jlink_session as js
from tan.core.jlink_crash import no_sign_of_the_target, touched_no_target
from tan.core.subprocess_env import spawn_env

#: Seconds the rest of the process tree gets to end after its first process has, then after
#: SIGTERM, and then to be gone after SIGKILL.
_SETTLE_S = 1.0
_TERM_GRACE_S = 2.0
_KILL_GRACE_S = 2.0
_POLL_S = 0.02


@dataclass
class Spawned:
    """One finished J-Link process."""

    stdout: str = ""
    stderr: str = ""
    returncode: int = -1
    started: bool = True
    timed_out: bool = False
    #: `False` when a part of the process tree is known to run on, or may do so
    stopped: bool = True
    #: tan can see every process that belongs to this start, so `stopped` is proven (Linux,
    #: and Windows with a job object)
    certain: bool = True
    #: tan stopped J-Link, or a part of it that was left behind
    killed: bool = False
    #: tan ended it before its time limit, because it showed no sign of the target (`HangWatch`)
    hung: bool = False
    #: and until then nothing used the probe on USB
    idle: bool = False
    #: the system's reason when J-Link was not started
    error: str | None = None
    limit_s: float = 0.0

    @property
    def success(self) -> bool:
        return self.started and not self.timed_out and self.returncode == 0

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


@dataclass(frozen=True)
class HangWatch:
    """End a session after `limit_s` when its output shows no sign of the target by then
    (`jlink_crash.no_sign_of_the_target`). Only for a session that may be ended.

    `traffic` counts the USB transfers of the probe, `None` when the system does not tell. The
    same number `idle_s` apart shows that J-Link did nothing with the probe, and with an output
    that ends while the probe is opened (`touched_no_target`) that is the proof of a hang before
    the target. `only_proven`: without the proof the session goes on to its time limit."""

    limit_s: float
    traffic: Callable[[], int | None]
    only_proven: bool = False
    idle_s: float = js.IDLE_S


def _not_started(reason: str) -> Spawned:
    return Spawned(stderr=f"could not spawn: {reason}", started=False, error=reason)


def spawn(
    argv: Sequence[str], script: str, timeout: float, exe: str, *,
    extra_env: Mapping[str, str] | None = None, script_prefix: str = "tan-jlink-",
    watch: HangWatch | None = None,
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
        return run_process([*argv, path], exe, timeout, extra_env, watch)
    finally:
        if path is not None:
            _unlink(path)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


class _Signals:
    """While J-Link runs, the first Ctrl-C, SIGTERM, SIGHUP or SIGQUIT raises in tan, so that
    tan stops J-Link before it ends. Later ones do nothing: they must not interrupt the
    stopping. A signal during the start of the process waits for `ready`."""

    _NAMES = ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK")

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
    argv: list[str], exe: str, timeout: float, extra_env: Mapping[str, str] | None = None,
    watch: HangWatch | None = None,
) -> Spawned:
    """Run `exe`. An exception that ends the wait carries the output so far, and whether
    J-Link was stopped, as `jlink_output`."""
    if exe.lower().endswith((".cmd", ".bat")):
        argv = [exe, *argv[1:]]  # cmd.exe runs argv[0], whatever `executable` says
    with _Signals() as signals:
        try:
            run = _start(argv, exe, extra_env)
        except (OSError, ValueError) as err:
            return _not_started(getattr(err, "strerror", None) or str(err))
        try:
            signals.ready()
            return run.wait(timeout, watch)
        except BaseException as err:
            # Ctrl-C reaches tan only: J-Link is in another process group and would keep the probe.
            stopped = run.stop()
            err.jlink_output = run.result(stopped, "tan was interrupted")
            raise
        finally:
            if run.job is not None:
                run.job.close()


def _start(argv: list[str], exe: str, extra_env: Mapping[str, str] | None) -> _Run:
    marker, job = pt.new_marker(), None
    where: dict[str, Any] = {"start_new_session": True}  # its own process group, for `Tree`
    if os.name == "nt":
        from tan.commands.jlink_win_job import (  # noqa: PLC0415 -- Windows only
            CREATE_SUSPENDED, start_in_job,
        )

        where = {"creationflags": CREATE_SUSPENDED}
    proc = subprocess.Popen(  # noqa: S603 -- `exe` is the resolved trusted program
        argv, executable=exe, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=spawn_env({**(extra_env or {}), **marker}), **where)
    if os.name == "nt":
        job = start_in_job(proc)
    return _Run(proc, job, pt.Tree(proc, marker[pt.MARKER]))


class _Output:
    """Reads both pipes in threads, so that waiting for the process and for the end of its
    output are two things: a program that runs on can hold the pipes open."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self._parts: tuple[list[bytes], list[bytes]] = ([], [])
        self._threads = [
            threading.Thread(target=self._read, args=(pipe, parts), daemon=True)
            for pipe, parts in zip((proc.stdout, proc.stderr), self._parts)]
        for thread in self._threads:
            thread.start()

    @staticmethod
    def _read(pipe: Any, parts: list[bytes]) -> None:
        try:
            with pipe:
                while chunk := os.read(pipe.fileno(), 65536):
                    parts.append(chunk)
        except (OSError, ValueError):
            pass

    def closed(self, grace_s: float) -> bool:
        end = time.monotonic() + grace_s
        for thread in self._threads:
            thread.join(max(0.0, end - time.monotonic()))
        return not any(thread.is_alive() for thread in self._threads)

    def texts(self) -> list[str]:
        return [b"".join(parts).decode("utf-8", errors="replace").replace("\r\n", "\n")
                .replace("\r", "\n") for parts in self._parts]


class _Run:
    """One running J-Link with everything it started."""

    def __init__(self, proc: subprocess.Popen, job: Any, tree: pt.Tree) -> None:
        self.proc, self.job, self.tree = proc, job, tree
        self.output = _Output(proc)
        self.certain = pt.SEES_ALL if os.name != "nt" else job is not None
        self.killed = False

    def wait(self, timeout: float, watch: HangWatch | None = None) -> Spawned:
        left = timeout
        if watch is not None and watch.limit_s <= timeout:
            if self._exited(watch.limit_s - watch.idle_s):
                return self.result(self._settle())
            before = watch.traffic()
            if self._exited(watch.idle_s):
                return self.result(self._settle())
            idle, texts = before is not None and before == watch.traffic(), self.output.texts()
            proven = idle and touched_no_target(*texts)
            if proven or (not watch.only_proven and no_sign_of_the_target(*texts)):
                return self._end(f"no sign of the target after {watch.limit_s:.0f}s, so it",
                                 hung=True, idle=idle)
            left -= watch.limit_s
        if not self._exited(left):
            return self._end(f"timed out after {timeout:.0f}s and")
        return self.result(self._settle())

    def _end(self, why: str, *, hung: bool = False, idle: bool = False) -> Spawned:
        """Stop it and say why."""
        stopped = self.stop()
        how = ("could not be stopped completely" if not stopped else "was killed"
               if self.certain else "a part of it may still run")
        result = self.result(stopped, f"{why} {how}")
        result.timed_out, result.returncode, result.hung, result.idle = True, -1, hung, idle
        return result

    def _exited(self, timeout: float) -> bool:
        """Wait for the first process, where possible without reaping it (see `Tree`)."""
        if not hasattr(os, "waitid"):  # Windows, and macOS before Python 3.13
            try:
                self.proc.wait(timeout=timeout)
                return True
            except subprocess.TimeoutExpired:
                return False
        end = time.monotonic() + timeout
        try:
            while not pt.exited(self.proc.pid):
                if time.monotonic() >= end:
                    return False
                time.sleep(_POLL_S)
        except ChildProcessError:  # tan runs with SIGCHLD ignored: the system has reaped it
            self.proc.poll()
        return True

    def _settle(self) -> bool:
        """After the first process has ended: is everything gone? A wrapper can leave J-Link
        behind when it crashes or gives up, and also when it exits 0."""
        if os.name == "nt":
            if self.proc.returncode == 0 and self.output.closed(_SETTLE_S):
                return True
            left = self.job is None or self.job.busy()
            stopped, self.killed = self.stop(), left
            return stopped
        if self.tree.ended(_SETTLE_S) and self.output.closed(_SETTLE_S):
            return self.tree.reap(_KILL_GRACE_S)
        return self.stop()

    def stop(self) -> bool:
        """Stop all of it. An output that stays open is held by a program that still runs."""
        self.killed = True
        gone = kill_tree(self)
        return self.output.closed(_KILL_GRACE_S) and gone

    def result(self, stopped: bool, note: str = "") -> Spawned:
        out, err = self.output.texts()
        code = self.proc.poll()
        return Spawned(out, f"{err.rstrip()}\n{note}".lstrip() if note else err,
                       -1 if code is None else code, stopped=stopped, certain=self.certain,
                       killed=self.killed)


def kill_tree(run: _Run) -> bool:
    """Stop the process and everything it started; whether nothing is known to run any more."""
    if run.job is not None:
        return run.job.stop(_KILL_GRACE_S)
    if os.name == "nt":
        return _kill_tree_windows(run.proc)
    return run.tree.stop(_TERM_GRACE_S, _KILL_GRACE_S)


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
