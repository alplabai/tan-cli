# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: a J-Link write goes on when tan is interrupted or killed. No J-Link here:
`fake_jlink.py` stops half way until the test lets it go on, so no test depends on timing."""
from __future__ import annotations

import contextlib
import json
import os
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
from tan.commands import jlink_token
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


@pytest.mark.parametrize("mode", [
    "leave", pytest.param("leave-other-stdout", marks=sees_all)])
def test_a_wrapper_that_ends_first_does_not_end_the_waiting(write, mode):
    write.start(mode=mode).half()
    wrapper = json.loads((write.session / "process.json").read_text(encoding="utf-8"))["pid"]
    assert int(write.lines("starts")[0].split()[0]) != wrapper
    time.sleep(5 * jd._STEP_S)
    assert write.tan.poll() is None and jd.session_runs(write.session) is Runs.YES
    write.go()
    assert write.result()["end"] == End.ENDED
    assert (write.folder / "flash.bin").read_bytes() == FLASH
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
    thread.join(5)  # the end of the pipe comes at once, unless J-Link holds the other side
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


# ── "does it still run?" ────────────────────────────────────────────────────


def test_a_session_that_was_never_started(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    assert jd.session_runs(ticket.folder) is Runs.YES  # a tan is about to start it
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.NO


def test_a_start_without_a_record_is_not_called_ended(tmp_path):
    """tan was killed right after the start: nothing shows that the token could be trusted."""
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.use()
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


@pytest.mark.parametrize("lost", ["session.json", "stdout.log"])
def test_a_folder_with_a_missing_file_is_not_called_ended(write, lost):
    running = jd.start(_ticket(write), PYTHON)
    write.half().ends_well()
    running.wait([])
    (running.folder / lost).unlink()
    assert jd.session_runs(running.folder) is Runs.UNKNOWN


def test_a_token_that_j_link_does_not_hold_is_not_trusted(write, monkeypatch):
    held = jlink_token.held
    ticket = _ticket(write)
    monkeypatch.setattr(jlink_token, "held", lambda _path: False)
    running = jd.start(ticket, PYTHON)
    write.half()
    monkeypatch.setattr(jlink_token, "held", held)
    write.go()
    assert running.wait([]).end is End.UNPROVEN
    assert jd.session_runs(running.folder) is Runs.UNKNOWN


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
