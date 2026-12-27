# SPDX-License-Identifier: Apache-2.0
"""A J-Link write that goes on when tan ends (tan-cli#1731).

Stopping a write half way can leave the board unable to start. So nothing here stops J-Link:
there is no time limit, no repeat and no kill. `jlink_process.start_detached` starts it, with its
output in files instead of pipes, because a pipe breaks when tan ends.

A read session after a write that is not proven good runs here too (`run_read`): the end of its J-Link
could reset a chip with an incomplete program. It has a time limit, but at that limit only tan stops
waiting (tan-cli#1693).

Each write has its own session folder. Nothing here deletes it: J-Link may still use it.

    session.json   the ID of this session, and the system it runs on (`system_identity`)
    session.jlink  the script
    started        created right before the start; the reason why a ticket works only once. It says
                   whether the program is J-Link itself (`direct`, see `is_jlink_itself`), or `west`,
                   which starts its own J-Link (`flash_west`)
    stdout.log     J-Link's output; held as long as J-Link runs (`jlink_token`)
    stderr.log
    process.json   the process, written right after the start, or that there was none
    exited.json    the return code of that process
    ended.json     tan saw the proof that J-Link has ended

What counts as the end: nobody holds stdout.log, and no process has the marker of this session (only
Linux shows it). Behind anything but J-Link itself, its output must prove the end too
(`jlink_ending.session_end`): J-Link can run on another computer or in a container, or go on after
its wrapper has died. Neither a crash of the wrapper nor a restart of this computer ends it then.

The marker goes first when a process dies, before its files are closed. The held file covers that
moment for a J-Link that has it as its own stdout, if it is freed after the probe, which J-Link
opened later. That order was measured on Linux only (6.18) and is no promise of the system. Not
covered is a J-Link that writes to a pipe of its wrapper when the wrapper is killed: its last line
shows that the write is over, but it may still be closing the probe.

Not covered: the write itself does not survive logging off, a shutdown, or a service manager or CI
runner that stops everything below it."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Sequence

from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_process as jp
from tan.commands import jlink_running, jlink_token, system_identity
from tan.core import jlink_session as js
from tan.core.jlink_crash import crashed, no_sign_of_the_target
from tan.core.flow_d_messages import HANGS_AFTER_MIN, end_a_hanging_one
from tan.core.jlink_ending import counted, ended_cleanly, session_end
from tan.core.west_jlink_messages import build_failed

#: After this many seconds tan says once that it still waits.
NOTE_AFTER_S = js.HANG_LIMIT_S
#: And when nothing new came for so long, it says once what the user can do.
SILENT_S = HANGS_AFTER_MIN * 60.0
#: J-Link Commander itself ends with one of these.
_JLINK_CODES = (0, 1)
#: Short steps: on Windows a longer wait would hide a Ctrl-C.
_STEP_S = 0.1
#: How often tan looks for the programs of J-Link while the first one runs.
_REMEMBER_S = 1.0
#: "Cannot tell" must stay the answer this long. A virus scanner can block a file for a moment.
_DOUBT_S = 2.0
_WINDOWS = os.name == "nt"


class Runs(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class End(StrEnum):
    #: nothing was started, so nothing was written
    NOT_STARTED = "not-started"
    #: J-Link has ended, also when it crashed. Whether the write is good is another question.
    ENDED = "ended"
    #: a second Ctrl-C, or the time limit of a read session, ended the waiting; J-Link goes on
    STILL_RUNNING = "still-running"
    #: the process that tan started has ended, but nothing proves that J-Link has: it may go on
    #: behind ssh, in a container or behind a wrapper, and may still write
    UNPROVEN = "unproven"


class TicketUsed(RuntimeError):
    """A second start with the same ticket, or one with a closed ticket. The first J-Link may still
    be writing."""


class NotStarted(Exception):
    """The start itself failed: no J-Link runs."""


class Ticket:
    """The right to start J-Link once. Only `open_session` makes one."""

    def __init__(self, folder: Path, run_id: str, argv: list[str],
                 stdout: int | None) -> None:
        self.folder, self.run_id, self.argv = folder, run_id, argv
        #: the held stdout file (`jlink_token`), until the start
        self.stdout: int | None = stdout
        #: this very ticket created `started`
        self.used = False
        #: the program that `use` named is J-Link itself
        self.direct = False
        #: for the start: more environment variables, and the folder to run in
        self.env: dict[str, str] = {}
        self.cwd: str | None = None
        #: a session that only reads: how long tan waits for it. `None`: it writes.
        self.limit_s: float | None = None
        #: what J-Link gets, for `jlink_process.refused_here`
        self.script: str | None = None
        #: seconds, for `WriteResult.ended_at`
        self.clock: Callable[[], float] = time.monotonic
        #: the program is `west`, which starts J-Link by itself and waits for its end
        self.west = False

    def use(self, exe: str) -> None:
        """For the start of `exe`, which must follow at once."""
        if self.stdout is None:
            raise TicketUsed(f"the ticket for {self.folder} is closed")
        try:
            fd = os.open(self.folder / "started", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise TicketUsed(f"J-Link was already started once for {self.folder}") from None
        self.used = True
        self.direct = is_jlink_itself(exe)
        try:
            os.write(fd, json.dumps({
                "direct": self.direct, "program": os.path.basename(exe),
                **({"west": True} if self.west else {})}).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync_folder(self.folder)

    def close(self) -> None:
        """Close tan's copy of the stdout file. The one of J-Link stays. Never raises: J-Link may
        run already."""
        fd, self.stdout = self.stdout, None
        if fd is not None:
            with contextlib.suppress(OSError):  # a full disk quota can show up here
                os.close(fd)


def open_session(root: str | os.PathLike[str], script: str, options: Sequence[str] = ()) -> Ticket:
    """Make a new session folder below `root`. `OSError`: do not write; no folder is left."""
    argv, run_id = js.session_argv(options), uuid.uuid4().hex
    try:
        os.makedirs(root, mode=0o700, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="jlink-", dir=root)).absolute()
    except PermissionError as err:
        if owner := foreign_owner(root):
            raise PermissionError(owner) from err
        raise
    ticket = Ticket(folder, run_id, [*argv, str(folder / "session.jlink")], None)
    ticket.script = script
    try:
        # newline="": a `\r` would end up inside a script argument on Windows.
        with open(folder / "session.jlink", "x", encoding="utf-8", newline="") as fh:
            fh.write(js.full_script(script))
        ticket.stdout = jlink_token.take(str(folder / "stdout.log"))
        # Last: without this file nobody trusts the others.
        _record(folder / "session.json", {
            "schemaVersion": 1, "runId": run_id, "system": system_identity.current()})
        _sync_folder(folder.parent)
    except BaseException:
        ticket.close()  # Windows does not delete an open file
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return ticket


def is_jlink_itself(exe: str) -> bool:
    """`exe` is SEGGER's program and no wrapper, so J-Link ends with the process that tan starts.
    In doubt `False`."""
    name, magic = {
        "win32": ("jlink.exe", (b"MZ",)), "linux": ("JLinkExe", (b"\x7fELF",)),
        "darwin": ("JLinkExe", (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")),
    }.get(sys.platform, ("", ()))
    try:
        path, wrapper = os.path.realpath(exe, strict=True), os.environ.get("TAN_JLINK_WRAPPER")
        found = os.path.basename(path)
        if (found.lower() if os.name == "nt" else found) != name:
            return False
        if wrapper and os.path.exists(wrapper) and os.path.samefile(path, wrapper):
            return False
        with open(path, "rb") as fh:
            return fh.read(4).startswith(magic)
    except (OSError, ValueError):
        return False


def foreign_owner(folder: str | os.PathLike[str]) -> str | None:
    """What to tell the user when `folder` belongs to another user, for example after a run with
    `sudo`; else `None`. Always `None` on Windows."""
    if os.name == "nt":
        return None
    try:
        uid = os.stat(folder).st_uid
    except OSError:
        return None
    if uid == os.geteuid():
        return None
    try:
        import pwd  # noqa: PLC0415 -- not on Windows

        name = pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        name = f"with the ID {uid}"
    return (f"{os.fspath(folder)} belongs to the user {name}, not to you, so tan cannot use it. "
            "Run tan as that user, or have the folder given to you")


def _record(path: Path, data: dict[str, Any]) -> None:
    """Write `path` once and to the disk, so that a reader sees all of it or nothing."""
    if path.exists():
        raise FileExistsError(f"{path} is there already")
    part = path.with_suffix(".part")
    with open(part, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(part, path)
    _sync_folder(path.parent)


def _sync_folder(folder: Path) -> None:
    """New names in `folder` are on the disk too. Windows has no such call."""
    if os.name == "nt":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as err:
        if err.errno not in (errno.EINVAL, errno.ENOTSUP):  # this file system cannot do it
            raise
    finally:
        os.close(fd)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def session_runs(folder: str | os.PathLike[str]) -> Runs:
    """Whether a J-Link of this session still runs, for any tan at any time. For `UNKNOWN`,
    `foreign_owner` may know the reason."""
    folder = Path(folder)
    session = _read(folder / "session.json")
    run_id, system = session.get("runId"), session.get("system")
    known = isinstance(run_id, str) and bool(run_id) and isinstance(system, dict)
    if not known and _never_started(folder):
        # Perhaps another tan is making this session. A look at the lock now would come too early
        # for a "no", and could keep that tan from taking it.
        return Runs.UNKNOWN
    looks = _Looks(folder, run_id if known else "")
    held = looks.held()
    if held:
        return Runs.YES  # also seen from another system, where only "not held" means nothing
    if not known:
        return Runs.UNKNOWN
    if (folder / "ended.json").is_file() or _read(folder / "process.json").get("started") is False:
        return Runs.NO  # true on every system
    here = system_identity.current()
    if not (system_identity.same(system, here) or system_identity.restarted(system, here)):
        return Runs.UNKNOWN  # neither the lock nor the marker can be seen from here
    if held is False and _never_started(folder):
        return Runs.NO
    code = _read(folder / "exited.json").get("returncode")
    return looks.judge(held, _read(folder / "started").get("direct") is True,
                       code if isinstance(code, int) else None)


def program(folder: str | os.PathLike[str]) -> str | None:
    """The name of the program that tan started for this session."""
    name = _read(Path(folder) / "started").get("program")
    return name if isinstance(name, str) and name.isprintable() else None


def programs(folder: str | os.PathLike[str]) -> list[str]:
    """For a message about a session that still runs: its programs, or the one that tan started."""
    names, *_ = left_by(folder)
    pid, name = _read(Path(folder) / "process.json").get("pid"), program(folder)
    return names or [f"PID {pid} ({name})" if name else f"PID {pid}"] if pid else names


def left_by(folder: str | os.PathLike[str]) -> tuple[list[str], str, bool]:
    """For a message about a session that still runs: its programs (Linux), the file with its
    output, and whether the write is provably over, as for the tan that waits (`_only_held`)."""
    folder = Path(folder)
    looks = _Looks(folder, str(_read(folder / "session.json").get("runId") or ""))
    marked, code = looks.marked(), _read(folder / "exited.json").get("returncode")
    code = code if isinstance(code, int) else None
    first = _read(folder / "process.json").get("pid")
    over = looks.proves_the_end(code)
    if _read(folder / "started").get("direct") is True:
        # Nobody saw J-Link end: then only the list of the programs shows that it did (Linux).
        over = looks.last_line() and (
            code is not None or bool(marked) and isinstance(first, int) and first not in marked)
    return pt.named(marked or ()), str(folder / "stdout.log"), over


def ended_well(folder: str | os.PathLike[str]) -> bool:
    """For a session that has ended: tan saw it end by itself, so the probe does not restart."""
    folder = Path(folder)
    if _never_started(folder) or _read(folder / "process.json").get("started") is False:
        return True
    code = _read(folder / "exited.json").get("returncode")
    return ended_cleanly(_text(folder, "stdout.log"), _text(folder, "stderr.log"),
                         code if isinstance(code, int) else None)


def _never_started(folder: Path) -> bool:
    try:
        os.stat(folder / "started")
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


class _Looks:
    """tan's looks at the J-Link of one session. J-Link may be writing, and an error of tan must
    not end the waiting for it: it means "cannot tell"."""

    def __init__(self, folder: Path, run_id: str, reads: bool = False) -> None:
        self.folder, self.run_id, self.reads = folder, run_id, reads
        #: the first error, for the user
        self.error: str | None = None
        self._seen: dict[int, str] = {}
        #: the helpers of `west` in the last look (`_works_for_west`)
        self._helpers: set[int] = set()

    def safely(self, otherwise: Any, look: Callable[..., Any], *args: Any) -> Any:
        try:
            return look(*args)
        except Exception as err:  # noqa: BLE001 -- see above
            self.error = self.error or f"{type(err).__name__}: {err}"
            return otherwise

    def held(self) -> bool | None:
        return self.safely(None, jlink_token.held, str(self.folder / "stdout.log"))

    def marked(self) -> list[int] | None:
        """The programs with the marker, and those that had it. A program that dies loses the
        marker before it closes the probe, so one that was seen counts until it has ended
        (or see `_forget_helpers`)."""
        return self.safely(None, self._marked)

    def _marked(self) -> list[int] | None:
        pids, self._helpers = pt.marked_pids(self.run_id), set()
        if pids and self._is_west():
            self._helpers = {pid for pid in pids if not self._works_for_west(pid)}
            pids = [pid for pid in pids if pid not in self._helpers]
        for pid in pids or ():
            if (start := pt.start_time(pid)) is not None:
                self._seen[pid] = start
        left = {pid for pid, start in self._seen.items() if pt.start_time(pid) == start}
        return sorted({*(pids or ()), *left}) if pids is not None or left else None

    def _forget_helpers(self, marked: list[int]) -> list[int]:
        """`marked` without the helpers. An earlier look can have come before the `setsid` of a helper, and
        then it was remembered. A program without the marker may be a J-Link that dies, so it stays."""
        for pid in self._helpers:
            self._seen.pop(pid, None)
        return [pid for pid in marked if pid not in self._helpers]

    def _works_for_west(self, pid: int) -> bool:
        """`False` for a helper that a rebuild of `west` left, for example the server of sccache or of git
        fsmonitor: it opens its own session (`setsid`), and what `west` waits for does not. A program whose
        name cannot be read may be J-Link. One limit stays: a wrapper of the user (`--commander`) that opens
        its own session under another name looks like a helper. That matters when `west` or tan is killed
        and no look of this tan came before the `setsid`, and when the wrapper ends with its own error
        before its J-Link, because then `west` ends with an error too."""
        first = _read(self.folder / "process.json").get("pid")
        try:
            if first is None or os.getsid(pid) == first:
                return True
            (text,) = pt.named([pid])
            return "(" not in text or any(f"({name})" in text for name in jlink_running.NAMES)
        except ProcessLookupError:
            return False  # gone
        except OSError:
            return True

    def judge(self, held: bool | None, direct: bool, returncode: int | None) -> Runs:
        """`returncode` of the first process, `None` when nobody was there to see it."""
        if self._west_ended(returncode):
            return Runs.NO  # also when a helper of its rebuild runs on
        if _WINDOWS and returncode is not None and self._is_west():
            return self._west_on_windows(held)
        marked = self.marked()
        # `west` ended by itself, so it did wait for its J-Link. After a signal it did not, and a signal can
        # also be 128 + N (a shell) or 256 - N (`west`, when the program that it started got it).
        if marked and returncode is not None and 0 < returncode < 129:
            marked = self._forget_helpers(marked)
        if held or marked:
            return Runs.YES  # also for `direct`: J-Link can start helpers that might use the probe
        # What `west` starts are programs of this PC, and the look was complete.
        gone = direct or pt.SEES_ALL and self._is_west() or self.proves_the_end(returncode)
        return Runs.UNKNOWN if held is None or marked is None or not gone else Runs.NO

    def _is_west(self) -> bool:
        return _read(self.folder / "started").get("west") is True

    def _west_ended(self, returncode: int | None) -> bool:
        """`west` ended by itself, and its J-Link had ended before. An error does not prove that: a wrapper
        (`--commander`) can end before its J-Link, and on Windows somebody can have ended only `west`
        (`taskkill`: 1). Then the programs decide, but not on macOS, where tan cannot see them. When the
        build failed, `west` never came to J-Link. Still open on macOS: 255 counts as an end although J-Link
        can go on, for example from a wrapper whose ssh connection broke or whose terminal was closed."""
        if returncode is None or returncode < 0 or crashed(returncode) or not self._is_west():
            return False
        if 225 <= returncode <= 254:  # 256 - N, see `judge`. `crashed` is also for J-Link and its wrappers.
            return False
        return returncode == 0 or not (_WINDOWS or pt.SEES_ALL) or build_failed(
            _text(self.folder, "stderr.log"))

    def _west_on_windows(self, held: bool | None) -> Runs:
        """After another code than 0. The output file alone proves nothing: `west` hides the output of
        J-Link, which then does not hold it."""
        listed = self.safely(None, jlink_running.running)
        if held and listed:
            return Runs.YES
        return Runs.NO if held is False and listed is False else Runs.UNKNOWN

    def proves_the_end(self, returncode: int | None) -> bool:
        """`returncode` of a wrapper. J-Link's last line is a proof only when the wrapper saw it end:
        it counted its starts, or it ended with a code of J-Link itself. A broken connection (255),
        a signal, or no code at all is not that. Any code will do when J-Link never ran. For a session
        that only reads, the code of a crash is enough, as for every other read session."""
        if self._is_west():
            return self._west_ended(returncode)  # `west` can hide J-Link's output
        out, err = _text(self.folder, "stdout.log"), _text(self.folder, "stderr.log")
        crash = returncode is not None and crashed(returncode)
        knows = counted(f"{out}\n{err}") or crash and self.reads
        code = 0 if returncode is None or crash and not self.reads else returncode
        end = self.safely(None, session_end, out, err, code)
        return end is not None and end.ended and (
            knows or returncode in _JLINK_CODES or not end.started)

    def last_line(self) -> bool:
        """J-Link's output is complete, so the write is over."""
        end = self.safely(None, session_end, _text(self.folder, "stdout.log"),
                          _text(self.folder, "stderr.log"), 0)
        return end is not None and end.ended


def _text(folder: Path, name: str) -> str:
    try:
        text = (folder / name).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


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
    #: all signals that tan got while it waited
    signals: tuple[int, ...] = ()
    #: `End.ENDED` is known only from J-Link's output. It may still be closing the probe.
    by_output: bool = False
    #: the first unexpected error of tan while it looked at J-Link
    look_error: str | None = None
    #: only for `End.ENDED`: `Ticket.clock` at the proof, before tan noted the end on the disk
    ended_at: float | None = None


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


def run_write(ticket: Ticket, exe: str, show: Callable[[], None] | None = None) -> WriteResult:
    """Start `exe` once and wait until J-Link has ended, however long that takes. Only a second
    Ctrl-C ends the waiting earlier. `show` is called again and again meanwhile, and at the end."""
    return _run(ticket, exe, show)


def run_read(ticket: Ticket, exe: str, limit_s: float, ctrl_c: bool = False) -> WriteResult:
    """The same for a session that only reads, after a write that is not proven good. tan waits at most
    `limit_s`. `ctrl_c`: the user has pressed Ctrl-C in this run before, so the next one is the second."""
    ticket.limit_s = limit_s
    return _run(ticket, exe, before=(signal.SIGINT,) if ctrl_c else ())


def _run(
    ticket: Ticket, exe: str, show: Callable[[], None] | None = None, before: Sequence[int] = (),
) -> WriteResult:
    with _Signals() as signals:
        signals.got += before
        try:
            running = start(ticket, exe)
        except NotStarted as err:
            return WriteResult(End.NOT_STARTED, ticket.folder, error=str(err),
                               interrupted=next(iter(signals.got), None),
                               signals=tuple(signals.got))
        return running.wait(signals.got, show)


def start(ticket: Ticket, exe: str) -> Running:
    """Start J-Link, or raise `NotStarted` or `TicketUsed`."""
    try:
        proc = jp.start_detached(exe, ticket)
    except (OSError, ValueError) as err:
        if ticket.used:
            with contextlib.suppress(OSError):
                _record(ticket.folder / "process.json", {"started": False})
        ticket.close()
        raise NotStarted(str(err)) from err
    # J-Link runs from here on: nothing below may raise.
    ticket.close()
    survives = True
    if os.name == "nt":
        from tan.commands.jlink_win_job import outside_every_job  # noqa: PLC0415 -- Windows only

        survives = outside_every_job(proc)
    with contextlib.suppress(OSError):
        _record(ticket.folder / "process.json", {
            "started": True, "pid": proc.pid, "survivesParent": survives})
    return Running(ticket, proc, survives)


@dataclass(frozen=True)
class _Words:
    """What tan says while it waits."""

    session: str
    #: why tan does not stop J-Link
    why: str
    #: the same when Windows can end J-Link together with tan
    tied: str
    #: what tan started
    who: str = "J-Link"


_WRITE = _Words(
    "write", "stopping a write half way can leave the board unable to start",
    "that would stop the write half way")
_READ = _Words(
    "read", "the write before it is not known to be good, and the end of J-Link can reset the board",
    "that can reset a board with an incomplete program")
_WEST = replace(_WRITE, who="`west flash`")


class Running:
    """A J-Link that was started detached."""

    def __init__(self, ticket: Ticket, proc: subprocess.Popen, survives: bool) -> None:
        self.folder, self.proc, self.survives = ticket.folder, proc, survives
        self._limit_s, self._words = ticket.limit_s, _WEST if ticket.west else (
            _WRITE if ticket.limit_s is None else _READ)
        self._direct, self._exit_seen = ticket.direct, False
        self._looks = _Looks(ticket.folder, ticket.run_id, ticket.limit_s is not None)
        self._next_look, self._clock = 0.0, ticket.clock
        self._ended_at: float | None = None

    def runs(self) -> Runs:
        code = self.proc.poll()
        if code is None:
            if time.monotonic() >= self._next_look:  # to know them when they lose the marker
                self._looks.marked()
                self._next_look = time.monotonic() + _REMEMBER_S
            return Runs.YES
        first, self._exit_seen = not self._exit_seen, True
        try:
            runs = self._looks.judge(self._looks.held(), self._direct, code)
            if runs is Runs.NO:
                # After the proof: behind a wrapper, J-Link can end later than `proc`. And before the
                # notes: a busy disk can take longer than `flow_d_uptime.UPTIME_SLACK_SECONDS`.
                self._ended_at = self._clock()
            return runs
        finally:
            if first:
                self._note("exited.json", {"returncode": code})

    def _note(self, name: str, data: dict[str, Any]) -> None:
        with contextlib.suppress(OSError):
            _record(self.folder / name, data)

    def wait(self, got: list[int], show: Callable[[], None] | None = None) -> WriteResult:
        """`got`: the signals so far; it grows while tan waits. `show`: see `run_write`."""
        def show_more() -> None:
            with contextlib.suppress(Exception):  # it must not end the waiting
                if show is not None:
                    show()

        result = self._wait(got, show_more)
        show_more()
        return result

    def _wait(self, got: list[int], show: Callable[[], None]) -> WriteResult:
        words, size, grew = self._words, self._size(), (start := time.monotonic())
        told: set[str] = set()

        def tell(what: str, text: str) -> None:
            if what not in told:
                told.add(what)
                _say(text)

        if not self.survives:
            tell("tied", f"Windows may end {words.who} together with tan here, and {words.tied}. Do not "
                 f"close this window and do not end tan until the {words.session} is over.")
        doubt = held = None  # since when tan cannot tell, and since when only the file is held
        while (runs := self.runs()) is not Runs.NO:
            show()
            now = time.monotonic()
            doubt = None if runs is Runs.YES else doubt or now
            if doubt is not None and now - doubt >= _DOUBT_S:
                return self._result(End.UNPROVEN, got)
            ctrl_c = got.count(signal.SIGINT)
            if ctrl_c:
                tell("ctrl-c", f"{words.who} goes on: {words.why}. tan waits for it. " + (
                         "Press Ctrl-C again to end only tan." if self.survives else
                         "tan cannot end alone here, so another Ctrl-C does nothing."))
            if ctrl_c > 1 and self.survives:
                tell("leaving", f"tan ends, {self._goes_on()}")
                return self._result(End.STILL_RUNNING, got)
            if len(got) > ctrl_c:
                tell("signal", f"tan was told to end. It does so when {words.who} has ended, because "
                     f"{words.why}.")
            if self._limit_s is not None and now - start >= self._limit_s:
                tell("limit", f"J-Link did not end within {self._limit_s:.0f}s. tan waits no longer and "
                     f"does not stop it, because {words.why}. {self._goes_on()}")
                return self._result(End.STILL_RUNNING, got)
            if now - start >= NOTE_AFTER_S and self._limit_s is None:
                tell("long", self._long())
            if (new := self._size()) != size:
                size, grew = new, now
            if now - grew >= SILENT_S and "held" not in told and words is not _READ:
                tell("silent", self._silent())
            if not told & {"held", "left"}:
                over = self._only_held()
                left = over or words is _WEST and self.proc.poll() is not None
                held = held or now if runs is Runs.YES and left else None
                if held is not None and now - held >= _DOUBT_S:
                    tell(*(("held", self._held_text()) if over else ("left", self._left_text())))
            time.sleep(_STEP_S)
        self._note("ended.json", {"returncode": self.proc.poll()})
        return self._result(End.ENDED, got)

    def _goes_on(self) -> str:
        return (f"{self._words.who} goes on (started as PID {self.proc.pid}). Keep the board and the probe "
                f"powered and connected until it has ended. Its output: {self.folder / 'stdout.log'}")

    def _only_held(self) -> bool:
        code = self.proc.poll()
        return code is not None and (self._direct or self._looks.proves_the_end(code))

    def _held_text(self) -> str:
        return (f"J-Link itself has ended, but a program that was started with it still runs{self._who()} or "
                f"has {self.folder / 'stdout.log'} open. tan waits until that is over. The "
                f"{self._words.session} is over, so you may end that program.")

    def _left_text(self) -> str:
        """`west` has ended with an error, and what it started runs on."""
        looks = self._looks
        names = pt.named(looks.marked() or looks.safely(None, pt.marked_pids, looks.run_id) or ())
        what = f"{', '.join(names)} still runs" if names else (
            f"a program still has {self.folder / 'stdout.log'} open")
        return (f"`west` has ended with an error, but {what}. It may be a J-Link that writes to the board, "
                "so tan waits for its end: leave it alone if it can be J-Link, and end it yourself only if you "
                "know that it is just a helper of the build.")

    def _who(self) -> str:
        names = pt.named(self._looks.marked() or ())
        return f" ({', '.join(names)})" if names else ""

    def _size(self) -> int:
        """How much output there is."""
        total = 0
        for name in ("stdout.log", "stderr.log"):
            with contextlib.suppress(OSError):
                total += os.stat(self.folder / name).st_size
        return total

    def _silent(self) -> str:
        leave = " Press Ctrl-C two times to end only tan first." if self.survives else ""
        return (
            f"{end_a_hanging_one(self._who() or f' (started as PID {self.proc.pid})')}{leave} "
            f"Its output: {self.folder / 'stdout.log'}")

    def _long(self) -> str:
        where = f"Its output: {self.folder / 'stdout.log'}"
        # `west` can build first, and it can hide J-Link's output.
        if self._words is not _WEST and self._looks.safely(False, no_sign_of_the_target, *self._texts()):
            return (f"J-Link has not reached the board after {NOTE_AFTER_S:.0f}s. tan keeps "
                    "waiting, because stopping a write can harm the board. If this happens again, "
                    f"update J-Link. {where}")
        return f"{self._words.who} is still at work after {NOTE_AFTER_S:.0f}s. tan keeps waiting. {where}"

    def _texts(self) -> tuple[str, str]:
        return _text(self.folder, "stdout.log"), _text(self.folder, "stderr.log")

    def _result(self, end: End, got: list[int]) -> WriteResult:
        return WriteResult(
            end, self.folder, *self._texts(),
            self.proc.poll(), self.proc.pid, self.survives, next(iter(got), None),
            signals=tuple(got), by_output=end is End.ENDED and not self._direct,
            look_error=self._looks.error, ended_at=self._ended_at if end is End.ENDED else None)


def _say(text: str) -> None:
    # The terminal may be closed. That must not end the waiting.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)
