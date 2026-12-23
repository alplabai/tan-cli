# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: a J-Link write goes on when tan is interrupted or killed. No J-Link here:
`fake_jlink.py` stops half way until the test lets it go on, so no test depends on timing."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_process as jp
from tan.commands import jlink_token, system_identity
from tan.core import jlink_session as js

HERE = Path(__file__).resolve()
PROGRAMS = HERE.parents[1] / "fixtures" / "detached_jlink"
#: Not the `python.exe` of a Windows venv: that one starts the real one and ends together with it.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
WAIT_S = 40.0
FLASH = b"".join(bytes([n]) * 1024 for n in range(64))
Runs, End = jd.Runs, jd.End

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and terminals")
windows = pytest.mark.skipif(os.name != "nt", reason="Windows consoles and jobs")
sees_all = pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")


def _until(what, why: str) -> None:
    end = time.monotonic() + WAIT_S
    while not what():
        assert time.monotonic() < end, f"waited {WAIT_S:.0f}s for: {why}"
        time.sleep(0.01)


class Write:
    """One detached write below `folder`."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.tan = folder, None

    def start(self, *how: str, mode: str = "write", note_after: float = 1000, **popen):
        env = {**os.environ, "PYTHONPATH": str(HERE.parents[2])}
        with open(self.folder / "tan.err", "wb") as err:
            self.tan = subprocess.Popen(
                [PYTHON, str(PROGRAMS / "detached_tan.py"), str(self.folder), mode,
                 str(note_after), *how],
                **{"env": env, "stdin": subprocess.DEVNULL, "stdout": err, "stderr": err, **popen})
        return self

    def half(self):
        """J-Link is in the middle of the write, and tan has recorded that it runs."""
        _until(lambda: (self.folder / "half").exists() and list(
            self.folder.glob("sessions/*/process.json")), f"half of the write; {self.said()}")
        return self

    @property
    def session(self) -> Path:
        (found,) = self.folder.glob("sessions/*")
        return found

    def said(self) -> str:
        return "\n".join(self.lines("tan.err"))

    def hears(self, text: str) -> None:
        _until(lambda: text in self.said(), f"{text!r} from tan")

    def lines(self, name: str) -> list[str]:
        path = self.folder / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def go(self) -> None:
        (self.folder / "go").touch()

    def ends_well(self) -> None:
        """The heart of each test: J-Link was in the middle and still ran, finished, was started
        once, got no signal, and let the token go at its end and not before."""
        assert len((self.folder / "flash.bin").read_bytes()) == len(FLASH) // 2
        assert jd.session_runs(self.session) is Runs.YES
        self.go()
        _until(lambda: jd.session_runs(self.session) is not Runs.YES, "the end of J-Link")
        assert self.lines("signals") == []
        assert (self.folder / "flash.bin").read_bytes() == FLASH
        assert (self.folder / "done").exists()  # it ended before the token was free
        assert len(self.lines("starts")) == 1
        assert jd.session_runs(self.session) is Runs.NO
        out = (self.session / "stdout.log").read_text(encoding="utf-8")
        assert out.endswith("Script processing completed.\n") and "no input" in out

    def result(self) -> dict:
        _until((self.folder / "result").exists, "the result of tan")
        self.tan.wait(WAIT_S)
        return json.loads((self.folder / "result").read_text(encoding="utf-8"))


@pytest.fixture
def write(tmp_path):
    run = Write(tmp_path)
    yield run
    (tmp_path / "release").touch()
    run.go()  # a fake that still waits comes to its end by itself
    if run.tan is not None and run.tan.poll() is None:
        run.tan.kill()
        run.tan.wait(WAIT_S)


# ── tan is interrupted ──────────────────────────────────────────────────────


def test_a_write_without_a_disturbance(write):
    write.start().half().ends_well()
    result = write.result()
    assert (result["end"], result["interrupted"], result["returncode"]) == (End.ENDED, None, 0)
    assert result["stderr"].count("progress") == 64 and "progress" not in result["stdout"]
    assert write.said() == ""
    assert write.lines("starts")[0].endswith(" 1")  # and the wrapper must not repeat it


@contextlib.contextmanager
def _terminal(write, *how: str, stderr_too: bool = False):
    """tan as the foreground program of a real terminal; yields the other side of it."""
    ours, theirs = os.openpty()
    try:
        more = {"stderr": theirs} if stderr_too else {}
        write.start("tty", *how, stdin=theirs, start_new_session=True, **more)
        os.close(theirs)
        write.half()
        with open(ours, "wb", buffering=0) as terminal:
            yield terminal
    finally:
        with contextlib.suppress(OSError):
            os.close(ours)


@posix
def test_ctrl_c_in_a_terminal(write):
    with _terminal(write) as terminal:
        terminal.write(b"\x03")
        write.hears("J-Link goes on")
        write.ends_well()
        result = write.result()
    assert (result["end"], result["interrupted"]) == (End.ENDED, signal.SIGINT)


@posix
def test_a_second_ctrl_c_ends_only_tan(write):
    with _terminal(write) as terminal:
        terminal.write(b"\x03")
        write.hears("J-Link goes on")
        terminal.write(b"\x03")
        result = write.result()
        assert (result["end"], result["interrupted"]) == (End.STILL_RUNNING, signal.SIGINT)
        assert write.tan.returncode == 130 and str(write.session) in write.said()
        write.ends_well()


@posix
def test_a_closed_terminal(write):
    with _terminal(write, "shell", stderr_too=True):
        pass  # leaving closes it: the "shell" dies, and its group with tan gets SIGHUP
    write.tan.wait(WAIT_S)
    write.ends_well()
    # tan still waited for the end, although it could not say anything any more.
    result = write.result()
    assert (result["end"], result["interrupted"]) == (End.ENDED, signal.SIGHUP)


@posix
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_that_ends_tan_waits_for_the_write(write, name):
    number = getattr(signal, name)
    write.start(start_new_session=True).half()
    os.killpg(write.tan.pid, number)  # all of the group, as a shell or `timeout` does it
    write.hears("tan was told to end")
    assert write.tan.poll() is None
    write.ends_well()
    result = write.result()
    assert (result["end"], result["interrupted"]) == (End.ENDED, number)


@posix
def test_a_killed_tan(write):
    write.start(start_new_session=True).half()
    os.killpg(write.tan.pid, signal.SIGKILL)
    write.tan.wait(WAIT_S)
    write.ends_well()


#: Sends Ctrl-C to the console of a process, or closes its window.
CONSOLE = """
import ctypes, sys
from ctypes import wintypes
pid, what = int(sys.argv[1]), sys.argv[2]
k, u = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("user32")
k.FreeConsole()
if not k.AttachConsole(pid):
    sys.exit(f"AttachConsole: {ctypes.get_last_error()}")
if what == "ctrl-c":
    k.SetConsoleCtrlHandler(None, True)
    sys.exit(0 if k.GenerateConsoleCtrlEvent(0, 0) else "GenerateConsoleCtrlEvent")
k.GetConsoleWindow.restype = wintypes.HWND
window = k.GetConsoleWindow()
k.FreeConsole()
u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
sys.exit(0 if window and u.PostMessageW(window, 0x10, 0, 0) else "no window")
"""


def _own_console(write) -> None:
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    write.start(creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden).half()


def _console(write, what: str) -> None:
    done = subprocess.run([PYTHON, "-c", CONSOLE, str(write.tan.pid), what], capture_output=True,
                          text=True, timeout=WAIT_S, creationflags=subprocess.CREATE_NO_WINDOW)
    assert done.returncode == 0, done.stderr


@windows
def test_ctrl_c_in_a_console(write):
    _own_console(write)
    _console(write, "ctrl-c")
    write.hears("J-Link goes on")
    write.ends_well()
    result = write.result()
    assert (result["end"], result["interrupted"]) == (End.ENDED, signal.SIGINT)


@windows
def test_a_second_ctrl_c_in_a_console_ends_only_tan(write):
    _own_console(write)
    _console(write, "ctrl-c")
    write.hears("J-Link goes on")
    _console(write, "ctrl-c")
    assert write.result()["end"] == End.STILL_RUNNING
    write.ends_well()


@windows
def test_a_closed_console(write):
    _own_console(write)
    _console(write, "close")
    write.tan.wait(WAIT_S)
    write.ends_well()


@windows
def test_taskkill_of_tan(write):
    write.start().half()
    taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
    subprocess.run([str(taskkill), "/F", "/PID", str(write.tan.pid)], check=True,
                   capture_output=True, timeout=WAIT_S)
    write.tan.wait(WAIT_S)
    write.ends_well()


@windows
def test_a_job_that_lets_j_link_leave_cannot_end_it(write, monkeypatch):
    from tan.commands import jlink_win_job as wj

    monkeypatch.setattr(wj, "_KILL_ON_JOB_CLOSE", 0x2000 | 0x800)  # with BREAKAWAY_OK
    write.start("wait")
    job = wj.WindowsJob.create(write.tan)
    assert job is not None
    (write.folder / "begin").touch()
    write.half()
    job.close()
    write.tan.wait(WAIT_S)
    write.ends_well()


@windows
def test_a_job_that_keeps_j_link_is_reported_and_starts_it_once(write):
    from tan.commands import jlink_win_job as wj

    write.start("wait")
    job = wj.WindowsJob.create(write.tan)
    assert job is not None
    try:
        (write.folder / "begin").touch()
        write.half().ends_well()
        assert write.result()["survives"] is False
    finally:
        job.close()


# ── waiting ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("mode, text", [
    ("write", "J-Link is still at work after 0s"),
    ("quiet", "J-Link has not reached the board after 0s"),
])
def test_a_long_write_is_mentioned_once(write, mode, text):
    write.start(mode=mode, note_after=0.3).half()
    write.hears(text)
    time.sleep(5 * jd._STEP_S)  # time for a second line, which must not come
    write.ends_well()
    assert write.result()["end"] == End.ENDED
    assert len(write.said().splitlines()) == 1


@pytest.mark.parametrize("mode, end, runs", [
    ("leave", End.ENDED, Runs.NO),
    # The marker shows that J-Link has gone, but there is no output that proves the end.
    pytest.param("leave-other-stdout", End.UNPROVEN, Runs.UNKNOWN, marks=sees_all)])
def test_a_wrapper_that_ends_first_does_not_end_the_waiting(write, mode, end, runs):
    write.start(mode=mode).half()
    wrapper = json.loads((write.session / "process.json").read_text(encoding="utf-8"))["pid"]
    assert int(write.lines("starts")[0].split()[0]) != wrapper
    time.sleep(5 * jd._STEP_S)
    assert write.tan.poll() is None and jd.session_runs(write.session) is Runs.YES
    write.go()
    assert write.result()["end"] == end
    assert (write.folder / "flash.bin").read_bytes() == FLASH
    assert jd.session_runs(write.session) is runs


def test_a_j_link_out_of_sight_is_not_called_ended(write):
    """The connection to it was lost: nobody holds the output, and no marker is there."""
    write.start(mode="dies").half()
    result = write.result()
    assert (result["end"], result["returncode"]) == (End.UNPROVEN, 255)
    exited = json.loads((write.session / "exited.json").read_text(encoding="utf-8"))
    assert exited == {"returncode": 255}  # for a later tan
    assert jd.session_runs(write.session) is Runs.UNKNOWN
    assert len((write.folder / "flash.bin").read_bytes()) == len(FLASH) // 2  # it still writes
    write.go()
    _until((write.folder / "done").exists, "the end of J-Link")
    assert jd.session_runs(write.session) is Runs.UNKNOWN


def test_a_program_that_holds_the_output_is_named_and_waited_for(write):
    write.start(mode="background").half()
    write.go()
    write.hears("J-Link has written its last line")
    assert write.tan.poll() is None and jd.session_runs(write.session) is Runs.YES
    (write.folder / "release").touch()
    assert write.result()["end"] == End.ENDED
    assert len(write.said().splitlines()) == 1
    assert jd.session_runs(write.session) is Runs.NO


# ── the start, in this process ──────────────────────────────────────────────


def _ticket(write, mode: str = "write") -> jd.Ticket:
    ticket = jd.open_session(write.folder / "sessions", "r\n")
    ticket.argv[:] = [PYTHON, str(PROGRAMS / "fake_jlink.py"), str(write.folder), mode]
    return ticket


def test_the_command_line_is_that_of_every_session(tmp_path):
    ticket = jd.open_session(tmp_path, "loadbin x, 0x0\n", ["-if", "SWD"])
    script = ticket.folder / "session.jlink"
    assert ticket.argv == [*js.session_argv(["-if", "SWD"]), str(script)]
    assert script.read_bytes().decode() == js.full_script("loadbin x, 0x0\n")
    ticket.close()


def test_a_ticket_starts_j_link_only_once(write):
    ticket = _ticket(write)
    copy = jd.Ticket(ticket.folder, ticket.run_id, ticket.argv, os.dup(ticket.stdout))
    running = jd.start(ticket, PYTHON)
    for again in (ticket, copy):
        with pytest.raises(jd.TicketUsed):
            jd.run_write(again, PYTHON)
    copy.close()
    write.half().ends_well()
    assert running.wait([]).end is End.ENDED


def test_of_many_starts_at_once_one_wins(write):
    ticket, barrier, won = _ticket(write), threading.Barrier(8), []

    def race():
        barrier.wait()
        with contextlib.suppress(jd.TicketUsed):
            ticket.use()
            won.append(1)

    threads = [threading.Thread(target=race) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    ticket.close()
    assert won == [1]


def test_j_link_gets_no_other_handle_of_tan(write):
    reader, writer = os.pipe()
    if os.name == "nt":
        os.set_handle_inheritable(__import__("msvcrt").get_osfhandle(writer), True)
    else:
        os.set_inheritable(writer, True)
    running = jd.start(_ticket(write), PYTHON)
    os.close(writer)
    seen: list[bytes] = []
    thread = threading.Thread(target=lambda: seen.append(os.read(reader, 1)), daemon=True)
    thread.start()
    thread.join(WAIT_S)  # the end of the pipe comes at once, unless J-Link holds the other side
    assert seen == [b""]
    write.half().ends_well()
    assert running.wait([]).end is End.ENDED
    os.close(reader)


def test_a_program_that_cannot_be_started(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    result = jd.run_write(ticket, str(tmp_path / "missing"))
    assert result.end is End.NOT_STARTED and result.error and result.pid is None
    assert jd.session_runs(ticket.folder) is Runs.NO
    with pytest.raises(jd.TicketUsed):
        jd.run_write(ticket, str(tmp_path / "missing"))


def test_a_closed_ticket_starts_nothing(write):
    ticket = _ticket(write)
    ticket.close()
    with pytest.raises(jd.TicketUsed, match="closed"):
        jd.run_write(ticket, PYTHON)
    assert not (ticket.folder / "started").exists() and write.lines("starts") == []


def _full(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("what", ["take", "fsync", "json", "replace"])
def test_a_full_disk_before_the_start_leaves_nothing_behind(tmp_path, monkeypatch, what):
    monkeypatch.setattr(*{"take": (jlink_token, "take"), "fsync": (jd.os, "fsync"),
                          "json": (jd.json, "dump"), "replace": (jd.os, "replace")}[what], _full)
    with pytest.raises(OSError, match="No space"):
        jd.open_session(tmp_path / "sessions", "r\n")
    assert list((tmp_path / "sessions").iterdir()) == []


def test_a_full_disk_at_the_start_starts_nothing(write, monkeypatch):
    ticket = _ticket(write)
    with monkeypatch.context() as patch:
        patch.setattr(jd.os, "fsync", _full)
        result = jd.run_write(ticket, PYTHON)
    assert result.end is End.NOT_STARTED and write.lines("starts") == []
    assert jd.session_runs(ticket.folder) is not Runs.YES


def test_a_start_that_another_tan_may_own_leaves_no_record(write, monkeypatch):
    """`started` could not be created, so this tan cannot say that nothing was started."""
    ticket, opened = _ticket(write), os.open

    def refuse(path, *args, **kwargs):
        if str(path).endswith("started"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return opened(path, *args, **kwargs)

    monkeypatch.setattr(jd.os, "open", refuse)
    assert jd.run_write(ticket, PYTHON).end is End.NOT_STARTED
    assert not (ticket.folder / "process.json").exists() and write.lines("starts") == []


@pytest.mark.parametrize("where", ["token", "records", "stderr", "job"])
def test_an_error_after_the_start_is_not_called_not_started(write, monkeypatch, where):
    """The disk is full, or a quota is, from the moment on when J-Link runs."""
    ticket, start = _ticket(write), jp.subprocess.Popen
    token = ticket.stdout
    close, opened = os.close, []

    def close_full(fd):
        close(fd)
        if fd == token:
            monkeypatch.setattr(jd.os, "close", close)
            _full()

    class Stderr:
        def __init__(self, file):
            self.fileno, self.file = file.fileno, file

        def close(self):
            self.file.close()
            _full()

    def started(*args, **kwargs):
        proc = start(*args, **kwargs)
        opened.append(proc)
        if where == "token":
            monkeypatch.setattr(jd.os, "close", close_full)
        if where == "records":
            monkeypatch.setattr(jd, "_record", _full)
        return proc

    monkeypatch.setattr(jp.subprocess, "Popen", started)
    if where == "stderr":
        monkeypatch.setattr(jp, "open", lambda *a, **k: Stderr(open(*a, **k)), raising=False)
    if where == "job":
        if os.name != "nt":
            pytest.skip("Windows jobs")
        from tan.commands import jlink_win_job as wj

        monkeypatch.setattr(wj.ctypes, "WinDLL", _full)
        monkeypatch.setattr(jlink_token, "held", lambda _path: False)
    write.go()
    result = jd.run_write(ticket, PYTHON)
    assert result.end is End.ENDED and result.pid == opened[0].pid
    assert (write.folder / "flash.bin").read_bytes() == FLASH


def test_a_failed_start_never_changes_the_record_of_a_running_one(write):
    ticket = _ticket(write)
    copy = jd.Ticket(ticket.folder, ticket.run_id, ticket.argv, os.dup(ticket.stdout))
    jd.start(ticket, PYTHON)
    record = (ticket.folder / "process.json").read_bytes()
    with pytest.raises(jd.TicketUsed):
        jd.start(copy, str(write.folder / "missing"))
    copy.close()
    with pytest.raises(FileExistsError):
        jd._record(ticket.folder / "process.json", {"started": False})
    assert (ticket.folder / "process.json").read_bytes() == record
    write.half().ends_well()


def test_everything_is_on_the_disk_before_the_start(write, monkeypatch):
    """After a power cut the folder must show that J-Link may have been started."""
    synced, at_start, fsync = [], [], os.fsync

    def note(fd):
        stat = os.fstat(fd)
        synced.append((stat.st_dev, stat.st_ino))
        fsync(fd)

    def start(*_args, **_kwargs):
        at_start.extend(synced)
        raise OSError("enough")

    monkeypatch.setattr(jd.os, "fsync", note)
    monkeypatch.setattr(jp.subprocess, "Popen", start)
    ticket = _ticket(write)
    jd.run_write(ticket, PYTHON)
    wanted = [ticket.folder / "session.json", ticket.folder / "started"]
    if os.name != "nt":
        wanted += [ticket.folder, ticket.folder.parent]
    for path in wanted:
        stat = os.stat(path)
        assert (stat.st_dev, stat.st_ino) in at_start, path
    if os.name != "nt":  # the folder once more, after `started` was created
        stat = os.stat(ticket.folder)
        started = os.stat(ticket.folder / "started")
        assert at_start[-1] == (stat.st_dev, stat.st_ino)
        assert at_start[-2] == (started.st_dev, started.st_ino)


@posix
@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root may use every folder")
def test_a_folder_that_tan_may_not_use(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir(mode=0o500)
    with pytest.raises(PermissionError) as mine:
        jd.open_session(root, "r\n")
    assert "belongs to" not in str(mine.value)


@posix
def test_a_folder_of_another_user_names_the_owner(tmp_path, monkeypatch):
    import pwd

    me = pwd.getpwuid(os.geteuid()).pw_name
    assert jd.foreign_owner(tmp_path) is None and jd.foreign_owner(tmp_path / "none") is None

    def refused(**_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(jd.tempfile, "mkdtemp", refused)
    monkeypatch.setattr(jd.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(PermissionError, match=f"{tmp_path} belongs to the user {me}, not to you"):
        jd.open_session(tmp_path, "r\n")

@windows
@pytest.mark.parametrize("code, starts", [(5, 2), (2, 1), (8, 1)])
def test_a_second_try_only_when_windows_refused_the_first(tmp_path, monkeypatch, code, starts):
    flags = []

    def refuse(*_args, creationflags, **_kwargs):
        flags.append(creationflags)
        raise OSError(None, "refused", None, code)

    ticket = jd.open_session(tmp_path, "r\n")
    monkeypatch.setattr(jp.subprocess, "Popen", refuse)
    assert jd.run_write(ticket, "JLink.exe").end is End.NOT_STARTED
    assert [bool(f & 0x01000000) for f in flags] == [True, False][:starts]


@windows
def test_no_other_program_can_write_into_the_output(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    with pytest.raises(PermissionError):
        open(ticket.folder / "stdout.log", "ab")
    ticket.close()


@windows
def test_a_batch_wrapper_never_gets_a_command_in_the_folder_name(tmp_path):
    """cmd.exe would run what follows the `&`."""
    wrapper = tmp_path / "jlink.cmd"
    wrapper.write_text("@echo Script processing completed.\n", encoding="utf-8")
    ticket = jd.open_session(tmp_path / "a&b", "r\n")
    result = jd.run_write(ticket, str(wrapper))
    assert result.end is End.NOT_STARTED and "cmd.exe does not pass on '&'" in result.error
    assert jd.session_runs(ticket.folder) is Runs.NO
    good = jd.run_write(jd.open_session(tmp_path / "a b", "r\n"), str(wrapper))
    assert good.end is End.ENDED and good.stdout == "Script processing completed.\n"


# ── "does it still run?" ────────────────────────────────────────────────────


def test_a_session_that_was_never_started(tmp_path, monkeypatch):
    ticket = jd.open_session(tmp_path, "r\n")
    assert jd.session_runs(ticket.folder) is Runs.YES  # a tan is about to start it
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.NO
    monkeypatch.setattr(jlink_token, "held", lambda _path: None)
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def test_a_start_without_a_record_is_not_called_ended(tmp_path):
    """tan was killed right after the start, and J-Link printed nothing."""
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.use()
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def _played(tmp_path, out: str, err: str = "", code: int | None = 0) -> Path:
    """The folder of a session that is over and whose end no tan has seen."""
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.use()
    ticket.close()
    (ticket.folder / "stdout.log").write_bytes(out.encode())
    (ticket.folder / "stderr.log").write_bytes(err.encode())
    if code is not None:
        (ticket.folder / "exited.json").write_text(json.dumps({"returncode": code}))
    return ticket.folder


@pytest.mark.parametrize("lost", ["session.json", "stdout.log"])
def test_a_folder_with_a_missing_file_is_not_called_ended(tmp_path, lost):
    folder = _played(tmp_path, "Script processing completed.\n")
    assert jd.session_runs(folder) is Runs.NO
    (folder / lost).unlink()
    assert jd.session_runs(folder) is Runs.UNKNOWN


#: Every recorded session of the real J-Link that came to its end.
RECORDED = sorted(path for path in (HERE.parents[1] / "fixtures").glob("**/*.txt")
                  if "jlink" in str(path.relative_to(HERE.parents[1])) and path.read_text(
                      encoding="utf-8").rstrip().endswith("Script processing completed."))


def test_there_are_recorded_sessions_with_a_write():
    assert len(RECORDED) > 30 and any("flowd_write" in path.name for path in RECORDED)


@pytest.mark.parametrize("path", RECORDED, ids=lambda path: f"{path.parent.name}-{path.stem}")
def test_a_recorded_session_is_known_to_have_ended(tmp_path, path):
    """Plain, behind the wrapper, and with the end that no tan saw (`None`)."""
    out = path.read_text(encoding="utf-8")
    for err in ("", "wrapper: using a port\nTAN_JLINK_STARTS=1\n"):
        for code in (0, 1, None):
            folder = _played(tmp_path, out.replace("\n", "\r\n"), err, code)
            assert jd.session_runs(folder) is Runs.NO, (err, code)


@pytest.mark.parametrize("out, err, code, runs", [
    ("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", 255, Runs.UNKNOWN),
    ("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", -11, Runs.NO),  # it crashed
    ("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", None, Runs.UNKNOWN),
    ("Script processing completed.\n", "TAN_JLINK_STARTS=2\n", 0, Runs.UNKNOWN),
    ("", "", 0, Runs.UNKNOWN),
])
def test_what_the_output_proves(tmp_path, out, err, code, runs):
    assert jd.session_runs(_played(tmp_path, out, err, code)) is runs


def test_a_process_list_that_cannot_be_read_is_no_proof(tmp_path, monkeypatch):
    folder = _played(tmp_path, "Script processing completed.\n")
    monkeypatch.setattr(pt, "marked_pids", lambda _run_id: None)
    assert jd.session_runs(folder) is Runs.UNKNOWN


@sees_all
def test_proc_that_cannot_be_listed(write, monkeypatch):
    def refused(_path):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(jd, "_DOUBT_S", 0.3)
    monkeypatch.setattr(pt.os, "listdir", refused)
    assert pt.marked_pids("x") is None
    write.go()
    assert jd.run_write(_ticket(write), PYTHON).end is End.UNPROVEN
    monkeypatch.undo()
    monkeypatch.setattr(pt, "SEES_ALL", False)
    assert pt.marked_pids("x") is None


def _system(folder: Path, **changes) -> None:
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    session["system"].update(changes)
    (folder / "session.json").write_text(json.dumps(session), encoding="utf-8")


@pytest.mark.parametrize("change", [
    {"os": "another"}, {"host": "another"}, {"host": None}, {"boot": None},
    {"pids": "pid:[1]"}, {"host": "another", "boot": "another"}])
def test_a_session_of_another_system_is_never_called_ended(tmp_path, change):
    folder = _played(tmp_path, "Script processing completed.\n")
    never = jd.open_session(tmp_path, "r\n")
    never.close()
    for one in (folder, never.folder):
        assert jd.session_runs(one) is Runs.NO
        _system(one, **change)
        assert jd.session_runs(one) is Runs.UNKNOWN


def test_after_a_restart_of_the_computer_nothing_runs(tmp_path, monkeypatch):
    folder = _played(tmp_path, "SEGGER J-Link Commander V9.99\nJ-Link>connect\n", code=None)
    assert jd.session_runs(folder) is Runs.UNKNOWN
    _system(folder, boot="another", pids="pid:[1]")
    if system_identity.current()["host"] is None:
        pytest.skip("this system has no ID")
    assert jd.session_runs(folder) is Runs.NO
    monkeypatch.setattr(jlink_token, "held", lambda _path: None)
    assert jd.session_runs(folder) is Runs.UNKNOWN


def test_the_end_that_tan_saw_stays_known(write):
    write.go()
    running = jd.start(_ticket(write), PYTHON)
    assert running.wait([]).end is End.ENDED
    _system(running.folder, host="another")
    (running.folder / "stdout.log").unlink()
    assert jd.session_runs(running.folder) is Runs.NO


def test_the_system_is_known_and_named_by_no_readable_name(tmp_path):
    import platform

    system = system_identity.current()
    assert system == system_identity.current()
    assert re.fullmatch("[0-9a-f]{32}", system["boot"]) and system_identity.same(system, system)
    assert system["host"] is None or re.fullmatch("[0-9a-f]{32}", system["host"])
    unknown = {**system, "boot": None}
    assert not system_identity.same(unknown, unknown)
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.close()
    text = (ticket.folder / "session.json").read_text(encoding="utf-8")
    assert json.loads(text)["system"] == system
    assert platform.node() not in text
    if os.path.isfile("/etc/machine-id"):
        assert not Path("/etc/machine-id").read_text().strip() or Path(
            "/etc/machine-id").read_text().strip() not in text


def test_nothing_starts_where_files_cannot_be_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(jlink_token, "held", lambda _path: False)
    with pytest.raises(OSError, match="cannot lock"):
        jd.open_session(tmp_path, "r\n")


def test_two_looks_at_the_same_time_do_not_see_each_other(tmp_path):
    path = str(tmp_path / "log")
    os.close(jlink_token.take(path))
    if os.name == "nt":
        import ctypes

        handle, _ = jlink_token._open_windows(path, 0x80000000, 1 | 4, 3)
        assert handle and jlink_token.held(path) is False
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
    else:
        import fcntl

        with open(path, "rb") as other:
            fcntl.flock(other, fcntl.LOCK_SH)
            assert jlink_token.held(path) is False
