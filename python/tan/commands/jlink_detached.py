# SPDX-License-Identifier: Apache-2.0
"""A J-Link write that goes on when tan ends (tan-cli#1731).

Stopping a write half way can leave the board unable to start. So nothing here stops J-Link:
there is no time limit, no repeat and no kill. `jlink_process.start_detached` starts it, with its
output in files instead of pipes, because a pipe breaks when tan ends.

Each write has its own session folder. Nothing here deletes it: J-Link may still use it.

    session.json   the ID of this session
    session.jlink  the script
    started        created right before the start; the reason why a ticket works only once
    stdout.log     J-Link's output; held as long as J-Link runs (`jlink_token`)
    stderr.log
    process.json   the process, written right after the start

Not covered: logging off, a shutdown, and a service manager or CI runner that stops everything
below it. On macOS and Windows also a wrapper that gives J-Link another stdout and then ends."""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Sequence

from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_process as jp
from tan.commands import jlink_token
from tan.core import jlink_session as js
from tan.core.jlink_crash import no_sign_of_the_target

#: After this many seconds tan says once that it still waits.
NOTE_AFTER_S = js.HANG_LIMIT_S
#: Short steps: on Windows a longer wait would hide a Ctrl-C.
_STEP_S = 0.1


class Runs(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class End(StrEnum):
    #: nothing was started, so nothing was written
    NOT_STARTED = "not-started"
    #: no part of J-Link runs any more. Whether the write is good is another question.
    ENDED = "ended"
    #: a second Ctrl-C ended the waiting; J-Link goes on
    STILL_RUNNING = "still-running"
    #: the first process has ended, but tan cannot tell whether a part of it still runs
    UNPROVEN = "unproven"


class TicketUsed(RuntimeError):
    """A second start with the same ticket. The first J-Link may still be writing."""


class Ticket:
    """The right to start J-Link once. Only `open_session` makes one."""

    def __init__(self, folder: Path, run_id: str, argv: list[str], stdout: int) -> None:
        self.folder, self.run_id, self.argv = folder, run_id, argv
        #: the held stdout file (`jlink_token`), until the start
        self.stdout: int | None = stdout

    def use(self) -> None:
        try:
            os.close(os.open(self.folder / "started", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            raise TicketUsed(f"J-Link was already started once for {self.folder}") from None

    def close(self) -> None:
        """Close tan's copy of the stdout file. The one of J-Link stays."""
        if self.stdout is not None:
            os.close(self.stdout)
            self.stdout = None


def open_session(root: str | os.PathLike[str], script: str, options: Sequence[str] = ()) -> Ticket:
    """Make a new session folder below `root`. `OSError`: do not write."""
    argv, run_id = js.session_argv(options), uuid.uuid4().hex
    os.makedirs(root, mode=0o700, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix="jlink-", dir=root)).absolute()
    path = folder / "session.jlink"
    # newline="": a `\r` would end up inside a script argument on Windows.
    with open(path, "x", encoding="utf-8", newline="") as fh:
        fh.write(js.full_script(script))
    ticket = Ticket(folder, run_id, [*argv, str(path)], jlink_token.take(
        str(folder / "stdout.log")))
    try:
        # Last: without this file nobody looks at the others.
        _record(folder / "session.json", {"schemaVersion": 1, "runId": run_id})
    except BaseException:
        ticket.close()
        raise
    return ticket


def _record(path: Path, data: dict[str, Any]) -> None:
    """Write `path` once, so that a reader sees all of it or nothing."""
    part = path.with_suffix(".part")
    part.write_text(json.dumps(data), encoding="utf-8")
    os.replace(part, path)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def session_runs(folder: str | os.PathLike[str]) -> Runs:
    """Whether a J-Link of this session still runs, for any tan at any time."""
    folder = Path(folder)
    run_id = _read(folder / "session.json").get("runId")
    if not isinstance(run_id, str) or not run_id:
        return Runs.UNKNOWN
    held = jlink_token.held(str(folder / "stdout.log"))  # before the other files are read
    process = _read(folder / "process.json")
    if held is not True and (process.get("started") is False or _never_started(folder)):
        return Runs.NO
    return _judge(held, run_id, process.get("tokenWorks") is True)


def _never_started(folder: Path) -> bool:
    try:
        os.stat(folder / "started")
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _judge(held: bool | None, run_id: str, token_works: bool) -> Runs:
    # A wrapper can give J-Link another stdout. On Linux the marker finds that one too.
    if held or pt.marked_runs(run_id):
        return Runs.YES
    return Runs.NO if held is False and token_works else Runs.UNKNOWN


@dataclass(frozen=True)
class WriteResult:
    end: End
    folder: Path
    stdout: str = ""
    stderr: str = ""
    #: of the process that tan started; it may be a wrapper
    returncode: int | None = None
    pid: int | None = None
    #: `False`: a Windows job around tan may end J-Link together with tan
    survives_parent: bool = True
    #: the first signal that tan got while it waited. The caller must end with it.
    interrupted: int | None = None
    #: why J-Link was not started
    error: str | None = None


class _Signals:
    """Counts Ctrl-C, SIGTERM and SIGHUP instead of ending tan. An ignored one stays ignored."""

    def __init__(self) -> None:
        self.got: list[int] = []
        self._old: dict[int, Any] = {}

    def __enter__(self) -> _Signals:
        if threading.current_thread() is threading.main_thread():
            for number in (getattr(signal, n, None) for n in ("SIGINT", "SIGTERM", "SIGHUP")):
                if number is not None and signal.getsignal(number) not in (signal.SIG_IGN, None):
                    self._old[number] = signal.signal(number, lambda n, _: self.got.append(n))
        return self

    def __exit__(self, *_exc: Any) -> None:
        for number, handler in self._old.items():
            signal.signal(number, handler)


def run_write(ticket: Ticket, exe: str) -> WriteResult:
    """Start `exe` once and wait until J-Link has ended, however long that takes. Only a second
    Ctrl-C ends the waiting earlier."""
    with _Signals() as signals:
        try:
            running = start(ticket, exe)
        except (OSError, ValueError) as err:
            return WriteResult(End.NOT_STARTED, ticket.folder, error=str(err),
                               interrupted=next(iter(signals.got), None))
        return running.wait(signals.got)


def start(ticket: Ticket, exe: str) -> Running:
    """Start J-Link. `OSError` or `ValueError`: nothing was started."""
    try:
        proc, survives = jp.start_detached(exe, ticket)
    except (OSError, ValueError):
        with contextlib.suppress(OSError):
            _record(ticket.folder / "process.json", {"started": False})
        ticket.close()
        raise
    ticket.close()
    # J-Link runs from here on: nothing below may raise. It must hold the token by itself now.
    # `poll` comes second: a J-Link that has ended in between has let it go rightly.
    held = jlink_token.held(str(ticket.folder / "stdout.log"))
    works = held is True or (held is False and proc.poll() is not None)
    with contextlib.suppress(OSError):
        _record(ticket.folder / "process.json", {
            "started": True, "pid": proc.pid, "survivesParent": survives, "tokenWorks": works})
    return Running(ticket, proc, survives, works)


class Running:
    """A J-Link that was started detached."""

    def __init__(self, ticket: Ticket, proc: subprocess.Popen, survives: bool,
                 token_works: bool) -> None:
        self.folder, self.proc, self.survives = ticket.folder, proc, survives
        self._run_id, self._token_works = ticket.run_id, token_works

    def runs(self) -> Runs:
        """Also right when `process.json` could not be written."""
        if self.proc.poll() is None:
            return Runs.YES
        return _judge(jlink_token.held(str(self.folder / "stdout.log")), self._run_id,
                      self._token_works)

    def wait(self, got: list[int]) -> WriteResult:
        """`got`: the signals so far; it grows while tan waits."""
        end = time.monotonic() + NOTE_AFTER_S
        told: set[str] = set()

        def tell(what: str, text: str) -> None:
            if what not in told:
                told.add(what)
                _say(text)

        while (runs := self.runs()) is Runs.YES:
            ctrl_c = got.count(signal.SIGINT)
            if ctrl_c:
                tell("ctrl-c", "J-Link goes on: stopping a write half way can leave the board "
                     "unable to start. tan waits for it. Press Ctrl-C again to end only tan.")
            if ctrl_c > 1:
                tell("leaving", f"tan ends, J-Link goes on (started as PID {self.proc.pid}). Keep "
                     "the board and the probe powered and connected until it has ended. Its "
                     f"output: {self.folder / 'stdout.log'}")
                return self._result(End.STILL_RUNNING, got)
            if len(got) > ctrl_c:
                tell("signal", "tan was told to end. It does so when J-Link has ended, because "
                     "stopping a write half way can leave the board unable to start.")
            if time.monotonic() >= end:
                tell("long", self._long())
            time.sleep(_STEP_S)
        return self._result(End.ENDED if runs is Runs.NO else End.UNPROVEN, got)

    def _long(self) -> str:
        where = f"Its output: {self.folder / 'stdout.log'}"
        if no_sign_of_the_target(self._text("stdout.log"), self._text("stderr.log")):
            return (f"J-Link has not reached the board after {NOTE_AFTER_S:.0f}s. tan keeps "
                    "waiting, because stopping a write can harm the board. If this happens again, "
                    f"update J-Link. {where}")
        return f"J-Link is still at work after {NOTE_AFTER_S:.0f}s. tan keeps waiting. {where}"

    def _text(self, name: str) -> str:
        try:
            text = (self.folder / name).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return ""
        return text.replace("\r\n", "\n").replace("\r", "\n")

    def _result(self, end: End, got: list[int]) -> WriteResult:
        return WriteResult(
            end, self.folder, self._text("stdout.log"), self._text("stderr.log"),
            self.proc.poll(), self.proc.pid, self.survives, next(iter(got), None))


def _say(text: str) -> None:
    # The terminal may be closed. That must not end the waiting.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)
