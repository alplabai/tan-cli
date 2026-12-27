# SPDX-License-Identifier: Apache-2.0
"""One J-Link process: start it, wait for it, and stop it with everything it started
(tan-cli#1693). `tan.commands.jlink_runner` decides what is run and what follows;
`jlink_proc_tree` (Linux, macOS) and `jlink_win_job` (Windows) know what belongs to it.

What cannot be covered: on Linux and macOS a tan that is itself killed with SIGKILL leaves
J-Link running."""
from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping, Sequence

from tan.commands import jlink_proc_tree as pt
from tan.core import jlink_session as js
from tan.core.jlink_crash import no_sign_of_the_target, touched_no_target
from tan.core.jlink_ending import session_end
from tan.core.jlink_read_script import NotAllowed, Only, refuse_others
from tan.core.jlink_stop_messages import TAN_ERROR, Cut
from tan.core.subprocess_env import spawn_env

if TYPE_CHECKING:
    from tan.commands.jlink_detached import Ticket

#: Seconds the rest of the process tree gets to end after its first process has, then after
#: SIGTERM, and then to be gone after SIGKILL.
_SETTLE_S = 1.0
_TERM_GRACE_S = 2.0
_KILL_GRACE_S = 2.0
_POLL_S = 0.02
#: How often tan looks which programs belong to a running J-Link (see `Tree.look`).
_LOOK_S = 1.0
_clock = time.monotonic


class _Marks(threading.local):
    """Of this thread alone. More than one when a repeat runs inside of another one."""

    now: tuple[Only, ...] = ()


_marks = _Marks()


@contextlib.contextmanager
def only(what: Only) -> Iterator[None]:
    """In here, each start of J-Link by this thread must be a session that does no more than `what`: `spawn`
    and `start_detached` start no other one. For `jlink_runner.tried`."""
    before = _marks.now
    try:
        _marks.now = (*before, what)
        yield
    finally:
        _marks.now = before


#: An option that hands J-Link a script. SEGGER has `-CommandFile`, `-CommanderScript`, `-JLinkScriptFile`.
_SCRIPT_ARG = re.compile(r"[-/]+\w*(command|script)", re.I)


def refused_here(script: str | None, options: Sequence[str] = ()) -> str | None:
    """Why no session with `script` may start inside of `only`, or `None`. `script`: `None` for one that
    changes the board. `options`: the arguments between the program and the one that names `script`; none
    of them may name another script."""
    if not _marks.now:
        return None
    if other := next((arg for arg in options if _SCRIPT_ARG.match(arg)), None):
        return f"{TAN_ERROR}: it repeats this step, so J-Link must not get a second script ({other})"
    if script is None:
        return f"{TAN_ERROR}: it repeats this step, so it must not write, load a program or reset the board"
    try:
        for what in _marks.now:
            refuse_others(script, "session", what)
    except NotAllowed as err:
        return f"{TAN_ERROR}: {err}"
    return None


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
    #: tan ended it because it showed no sign of the target (`HangWatch`)
    hung: bool = False
    #: and nothing used the probe on USB just before that
    idle: bool = False
    #: the system's reason when J-Link was not started
    error: str | None = None
    #: the limit that ended it: its time limit, or for `hung` that of the `HangWatch`
    limit_s: float = 0.0
    #: the marker in the environment of its programs (`jlink_proc_tree.MARKER`)
    run_id: str = ""
    #: when a signal ended tan: what the program did at that moment
    cut: Cut = Cut.RUNNING

    @property
    def success(self) -> bool:
        return self.started and not self.timed_out and self.returncode == 0

    @property
    def text(self) -> str:
        return f"{self.stdout}\n{self.stderr}"


@dataclass(frozen=True)
class HangWatch:
    """End a session that has printed nothing for `limit_s` and shows no sign of the target
    (`jlink_crash.no_sign_of_the_target`). Only for a session that may be ended. The time counts
    from the last output, so a slow wrapper, or one that starts J-Link again, takes none of it.

    `traffic` counts the USB transfers of the probe, `None` when the system does not tell. tan
    looks every `idle_s`; while the number changes, J-Link is at work and gets `busy_limit_s`.

    The proof of a hang before the target is the output, which must end while the probe is opened
    (`touched_no_target`). A number that stayed the same for `idle_s` (`Spawned.idle`) is asked for
    as well, and proves nothing alone: a good session that sleeps has no transfers either.

    `only_proven`: the whole session has no more than `limit_s`. It is ended at its time limit
    anyway, and called a hang only with the proof and when it printed nothing for `start_s`."""

    limit_s: float
    traffic: Callable[[], int | None]
    only_proven: bool = False
    idle_s: float = js.IDLE_S
    busy_limit_s: float = js.BUSY_LIMIT_S
    start_s: float = js.SLOWEST_START_S

    def passed(self, silent_s: float, count: int | None, idle: bool, texts: list[str],
               over_s: float | None) -> tuple[float, str] | None:
        """The limit that makes this session a hung one and why, or `None`. `over_s`: its time
        limit, once that is over."""
        if self.only_proven:
            proven = over_s is not None and idle and touched_no_target(*texts)
            return (over_s, f"no sign of the target after {over_s:.0f}s, so it") if (
                proven and silent_s >= self.start_s) else None
        limit_s = self.limit_s if count is None or idle else self.busy_limit_s
        return (limit_s, f"no output for {limit_s:.0f}s and no sign of the target, so it") if (
            silent_s >= limit_s and no_sign_of_the_target(*texts)) else None


@dataclass(frozen=True)
class Listener:
    """Learns what happens while J-Link runs. Nothing here may raise."""

    #: gets the number of the program right after its start
    started: Callable[[int], None]
    #: gets all of stdout so far each time there is more, until it says `True`
    heard: Callable[[str], bool] | None = None


def _not_started(reason: str) -> Spawned:
    return Spawned(stderr=f"could not spawn: {reason}", started=False, error=reason)


def without_output(err: BaseException, begun: bool) -> Spawned:
    """For an `err` without `jlink_output`. A signal waits while the program starts (`_Signals`), so when
    it had not begun, nothing was started. In every other case tan cannot tell."""
    never = isinstance(err, (KeyboardInterrupt, SystemExit)) and not begun
    return Spawned(stderr="tan was interrupted", stopped=never, started=not never,
                   cut=Cut.NOT_STARTED if never else Cut.RUNNING)


def spawn(
    argv: Sequence[str], script: str, timeout: float, exe: str, *,
    extra_env: Mapping[str, str] | None = None, script_prefix: str = "tan-jlink-",
    watch: HangWatch | None = None, listener: Listener | None = None, cwd: str | None = None,
) -> Spawned:
    """Start `exe` once on `script` (behind the fixed preamble; `argv` is `session_argv`'s)
    and wait at most `timeout` seconds. `cwd`: the folder to run in."""
    if (why := refused_here(script, argv[1:-1])) is not None:
        return Spawned(stderr=why, started=False, error=why)
    path = None
    try:
        try:
            handle, path = tempfile.mkstemp(prefix=script_prefix, suffix=".jlink")
            # newline="": a `\r` would end up inside a script argument on Windows.
            with os.fdopen(handle, "w", encoding="utf-8", newline="") as fh:
                fh.write(js.full_script(script))
        except OSError as err:
            return _not_started(f"cannot write its script file: {err}")
        where = {"cwd": cwd} if cwd else {}
        return run_process([*argv, path], exe, timeout, extra_env, watch, listener, **where)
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
    watch: HangWatch | None = None, listener: Listener | None = None, cwd: str | None = None,
) -> Spawned:
    """Run `exe`. An exception that ends the wait carries the output so far, and whether
    J-Link was stopped, as `jlink_output`."""
    with _Signals() as signals:
        try:
            run = _start(*_command(argv, exe), extra_env, listener, cwd)
        except (OSError, ValueError) as err:
            return _not_started(getattr(err, "strerror", None) or str(err))
        try:
            if listener is not None:
                listener.started(run.proc.pid)
            signals.ready()
            return run.wait(timeout, watch)
        except BaseException as err:
            # Ctrl-C reaches tan only: J-Link is in another process group and would keep the probe.
            err.jlink_output = run.interrupted()
            raise
        finally:
            if run.job is not None:
                run.job.close()


def _command(argv: list[str], exe: str) -> tuple[list[str] | str, str]:
    """`(command line, program)` for `Popen`. A batch file on Windows is run by cmd.exe, which acts
    on characters like `&` and `!` outside quotes, so its whole line is written here: no AutoRun
    (`/d`), no `!name!` (`/v:off`), and quotes around all but plain arguments. Those stay as they
    are for a wrapper that compares `%1`. `ValueError` for what cmd.exe changes between quotes
    too."""
    if os.name != "nt" or not exe.lower().endswith((".cmd", ".bat")):
        return argv, exe
    parts = [exe, *argv[1:]]
    for text in parts:
        if found := sorted(set(text) & set('%"\r\n')):
            raise ValueError(
                f"{exe} is a batch file, and cmd.exe would change {' '.join(map(repr, found))} in "
                f"{text!r}. Name JLink.exe itself, with TAN_JLINK or --jlink, or use a path "
                "without that. The path of a J-Link script comes from %TEMP% or from the session "
                "folder")
    cmd = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    # The program always in quotes: cmd.exe reads `tools/x.cmd` as `tools` with an option.
    line = " ".join([f'"{exe}"', *map(_quoted, argv[1:])])
    return f'cmd.exe /d /v:off /s /c "{line}"', cmd


def _quoted(text: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_.:\\/-]+", text):
        return text
    # A single backslash before the last quote would make that quote a part of the text.
    return f'"{text}{chr(92) * (len(text) - len(text.rstrip(chr(92))))}"'


def _start(
    argv: list[str] | str, exe: str, extra_env: Mapping[str, str] | None,
    listener: Listener | None = None, cwd: str | None = None,
) -> _Run:
    job, given = None, (extra_env or {}).get(pt.MARKER)
    marker = {pt.MARKER: given} if given else pt.new_marker()
    where: dict[str, Any] = {"start_new_session": True}  # its own process group, for `Tree`
    if os.name == "nt":
        from tan.commands.jlink_win_job import (  # noqa: PLC0415 -- Windows only
            CREATE_SUSPENDED, start_in_job,
        )

        where = {"creationflags": CREATE_SUSPENDED}
    proc = subprocess.Popen(  # noqa: S603 -- `exe` is the resolved trusted program
        argv, executable=exe, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, cwd=cwd,
        stderr=subprocess.PIPE, env=spawn_env({**(extra_env or {}), **marker}), **where)
    if os.name == "nt":
        job = start_in_job(proc)
    return _Run(proc, job, pt.Tree(proc, marker[pt.MARKER]), listener.heard if listener else None)


def start_detached(exe: str, ticket: Ticket) -> subprocess.Popen:
    """Start `exe` for a session that tan must not stop, once per `ticket`, so that it goes on whatever
    happens to tan (tan-cli#1731). `jlink_detached` waits for it. Nothing may stop it: no job and no
    kill belongs here.
    `OSError` and `ValueError`: nothing was started. Once it runs, nothing here may raise.
    Inside of `only`, the script of the ticket counts. Its arguments are not checked: `open_session` makes
    them, and `flash_jlink` puts those of the plan in."""
    if (why := refused_here(None if ticket.limit_s is None else ticket.script)) is not None:
        raise ValueError(why)
    ticket.use(exe)
    argv, exe = _command(ticket.argv, exe)
    # No buffer, so that closing it has nothing to write.
    stderr = open(ticket.folder / "stderr.log", "xb", buffering=0)  # noqa: SIM115
    try:

        def start(flags: int) -> subprocess.Popen:
            # Files, no pipes: a pipe breaks when tan ends. `close_fds`: J-Link gets these three
            # only. The wrapper must not repeat a write either.
            once = {"JLINK_RUN_MAX_ATTEMPTS": "1"} if ticket.limit_s is None else {}
            return subprocess.Popen(  # noqa: S603 -- `exe` is the resolved trusted program
                argv, executable=exe, stdin=subprocess.DEVNULL, stdout=ticket.stdout,
                stderr=stderr, close_fds=True, start_new_session=True, creationflags=flags,
                cwd=ticket.cwd, env=spawn_env({**ticket.env, pt.MARKER: ticket.run_id, **once}))

        if os.name != "nt":
            return start(0)
        from tan.commands import jlink_win_job as wj  # noqa: PLC0415 -- Windows only

        try:
            return start(wj.OWN_CONSOLE | wj.CREATE_BREAKAWAY_FROM_JOB)
        except OSError as err:
            # Only when Windows refused to create the process: then nothing runs yet.
            if err.winerror != wj.ERROR_ACCESS_DENIED:
                raise
            return start(wj.OWN_CONSOLE)
    finally:
        with contextlib.suppress(OSError):  # a full disk quota can show up here
            stderr.close()


class _Output:
    """Reads both pipes in threads, so that waiting for the process and for the end of its
    output are two things: a program that runs on can hold the pipes open."""

    def __init__(self, proc: subprocess.Popen, heard: Callable[[str], bool] | None = None) -> None:
        #: when the last output came, on either pipe; until then the start
        self.changed = _clock()
        self._parts: tuple[list[bytes], list[bytes]] = ([], [])
        self._heard = heard
        self._threads = [
            threading.Thread(target=self._read, args=(pipe, parts), daemon=True)
            for pipe, parts in zip((proc.stdout, proc.stderr), self._parts)]
        for thread in self._threads:
            thread.start()

    def _read(self, pipe: Any, parts: list[bytes]) -> None:
        try:
            with pipe:
                while chunk := os.read(pipe.fileno(), 65536):
                    self.changed = _clock()  # first, so no text is there without its time
                    parts.append(chunk)
                    if self._heard is not None and parts is self._parts[0] and self._heard(
                            self.texts()[0]):
                        self._heard = None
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

    def __init__(self, proc: subprocess.Popen, job: Any, tree: pt.Tree, heard: Any = None) -> None:
        self.proc, self.job, self.tree = proc, job, tree
        self.output = _Output(proc, heard)
        self.certain = pt.SEES_ALL if os.name != "nt" else job is not None
        self.killed = False

    def wait(self, timeout: float, watch: HangWatch | None = None) -> Spawned:
        end = _clock() + timeout
        seen, since = None, 0.0  # the USB transfers at the last look, and since when
        while True:
            left = max(0.0, end - _clock())
            if self._exited(left if watch is None else min(left, watch.idle_s)):
                return self.result(self._settle())
            over = watch is None or _clock() >= end
            if watch is not None:
                count, now = watch.traffic(), _clock()
                if count != seen:
                    seen, since = count, now
                idle = count is not None and now - since >= watch.idle_s
                texts = self.output.texts()  # before `changed`: see `_Output._read`
                passed = watch.passed(now - self.output.changed, count, idle, texts,
                                      timeout if over else None)
                if passed is not None:
                    limit_s, why = passed
                    return self._end(why, limit_s, hung=True, idle=idle)
            if over:
                return self._end(f"timed out after {timeout:.0f}s and", timeout)

    def _end(
        self, why: str, limit_s: float, *, hung: bool = False, idle: bool = False
    ) -> Spawned:
        """Stop it and say why."""
        stopped = self.stop()
        how = ("could not be stopped completely" if not stopped else
               "was killed with every program that it had started on this PC" if self.certain
               else "a part of it may still run")
        result = self.result(stopped, f"{why} {how}")
        result.timed_out, result.returncode, result.hung, result.idle = True, -1, hung, idle
        result.limit_s = limit_s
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
        look = 0.0
        try:
            while not pt.exited(self.proc.pid):
                if time.monotonic() >= end:
                    return False
                if time.monotonic() >= look:
                    self.tree.look()  # before J-Link and its wrapper can end together
                    look = time.monotonic() + _LOOK_S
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

    def _over(self) -> bool:
        """The program has ended by itself, with everything it started and with its output."""
        if not self._exited(0.0) or not self.output.closed(_SETTLE_S):
            return False
        if os.name == "nt":
            return self.proc.returncode == 0 or self.job is not None and not self.job.busy()
        return self.tree.ended(_SETTLE_S)

    def interrupted(self) -> Spawned:
        """A signal ended the wait: stop what still runs, and note what that was."""
        over = self._over()
        out, err = self.output.texts()
        cut = Cut.ENDED if over else Cut.SILENT if not (out.strip() or err.strip()) else (
            Cut.DONE if session_end(out, err, 0).ended else Cut.RUNNING)
        result = self.result(self._settle() if over else self.stop(), "tan was interrupted")
        result.cut = cut
        return result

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
                       killed=self.killed, run_id=self.tree.marker)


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
