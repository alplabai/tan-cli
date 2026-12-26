# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: a J-Link write goes on when tan is interrupted or killed. No J-Link here, see
`detached_jlink`."""
from __future__ import annotations

import contextlib
import errno
import json
import os
import select
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from tan.commands import jlink_detached as jd
from tan.commands import jlink_process as jp
from tan.commands import jlink_token
from tan.core import jlink_session as js
from tests.commands.detached_jlink import (  # noqa: F401 -- `write` is a fixture
    FLASH, PYTHON, WAIT_S, End, Runs, new_ticket, posix, run_write, sees_all, until, waited,
    windows, write,
)

# ── tan is interrupted ──────────────────────────────────────────────────────


def test_a_write_without_a_disturbance(write):
    write.start().half().ends_well()
    result = write.result()
    assert (result["end"], result["interrupted"], result["returncode"]) == (End.ENDED, None, 0)
    assert result["stderr"].count("progress") == 64 and "progress" not in result["stdout"]
    assert write.said() == ""
    assert write.lines("starts")[0].endswith(" 1")  # and the wrapper must not repeat it


def _read_all(fd: int, stop: threading.Event) -> None:
    with contextlib.suppress(OSError):  # the other side is closed
        while not stop.is_set():
            if select.select([fd], [], [], 0.05)[0] and not os.read(fd, 1000):
                return


@contextlib.contextmanager
def _terminal(write, *how: str, stderr_too: bool = False, half=None):
    """tan as the foreground program of a real terminal; yields the other side of it. As a real
    terminal does, it reads all that is shown there, also the `^C` of a Ctrl-C."""
    ours, theirs = os.openpty()
    stop = threading.Event()
    reader = threading.Thread(target=_read_all, args=(ours, stop), daemon=True)
    try:
        more = {"stderr": theirs} if stderr_too else {}
        write.start("tty", *how, stdin=theirs, start_new_session=True, **more)
        os.close(theirs)
        reader.start()
        (half or write.half)()
        with open(ours, "wb", buffering=0, closefd=False) as terminal:
            yield terminal
    finally:
        stop.set()
        if reader.ident is not None:
            reader.join()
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
    if "another Ctrl-C does nothing" in write.said():  # a job around the tests
        time.sleep(5 * jd._STEP_S)
        assert write.tan.poll() is None
        write.ends_well()
        assert write.result()["end"] == End.ENDED
        return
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


@pytest.mark.parametrize("mode, code", [
    ("dies", 255), ("crashes", 0xC0000005 if os.name == "nt" else -signal.SIGSEGV)])
def test_a_j_link_out_of_sight_is_not_called_ended(write, mode, code):
    """The connection to it was lost, or its wrapper crashed: nobody holds the output, and no
    marker is there."""
    write.start(mode=mode).half()
    result = write.result()
    assert (result["end"], result["returncode"]) == (End.UNPROVEN, code)
    exited = json.loads((write.session / "exited.json").read_text(encoding="utf-8"))
    assert exited == {"returncode": code}  # for a later tan
    assert jd.session_runs(write.session) is Runs.UNKNOWN
    assert len((write.folder / "flash.bin").read_bytes()) == len(FLASH) // 2  # it still writes
    write.go()
    until((write.folder / "done").exists, "the end of J-Link")
    assert jd.session_runs(write.session) is Runs.UNKNOWN


class _Killed(BaseException):
    """Ends tan at this very moment."""


@pytest.mark.parametrize("mode, later", [
    ("uncounted", Runs.UNKNOWN),  # the last line alone does not prove that J-Link has closed the probe
    ("write", Runs.NO)])  # the wrapper counted the starts of J-Link, and that is the proof
@pytest.mark.parametrize("over", [True, False])
def test_a_tan_that_is_killed_before_it_notes_the_end_of_the_wrapper(
        write, monkeypatch, mode, later, over):
    """The first look comes before `exited.json`. `over`: J-Link has ended before that look too."""
    record = jd._record

    def killed(path, data):
        if path.name == "exited.json":
            raise _Killed
        record(path, data)

    monkeypatch.setattr(jd, "_record", killed)
    ticket = new_ticket(write, mode)
    # A wrapper that ends before J-Link does.
    ticket.argv[:] = [
        PYTHON, "-c", "import subprocess, sys; subprocess.Popen(sys.argv[1:])", *ticket.argv]
    running = jd.start(ticket, PYTHON)
    running.proc.wait(WAIT_S)
    until((write.folder / "half").exists, "half of the write")
    if not over:
        with pytest.raises(_Killed):
            running.runs()
        assert jd.session_runs(ticket.folder) is Runs.YES
    write.go()
    until(lambda: jd.session_runs(ticket.folder) is not Runs.YES, "the end of J-Link")
    if over:
        with pytest.raises(_Killed):
            running.runs()
    assert (ticket.folder / "stdout.log").read_text(encoding="utf-8").endswith(
        "Script processing completed.\n")
    assert not (ticket.folder / "exited.json").exists()
    assert jd.session_runs(ticket.folder) is later


def test_a_program_that_holds_the_output_is_named_and_waited_for(write):
    write.start(mode="background").half()
    write.go()
    write.hears("J-Link itself has ended, but")
    assert write.tan.poll() is None and jd.session_runs(write.session) is Runs.YES
    (write.folder / "release").touch()
    assert write.result()["end"] == End.ENDED
    assert len(write.said().splitlines()) == 1
    assert jd.session_runs(write.session) is Runs.NO


# ── the start, in this process ──────────────────────────────────────────────


def test_the_command_line_is_that_of_every_session(tmp_path):
    ticket = jd.open_session(tmp_path, "loadbin x, 0x0\n", ["-if", "SWD"])
    script = ticket.folder / "session.jlink"
    assert ticket.argv == [*js.session_argv(["-if", "SWD"]), str(script)]
    assert script.read_bytes().decode() == js.full_script("loadbin x, 0x0\n")
    ticket.close()


def test_a_ticket_starts_j_link_only_once(write):
    ticket = new_ticket(write)
    copy = jd.Ticket(ticket.folder, ticket.run_id, ticket.argv, os.dup(ticket.stdout))
    running = jd.start(ticket, PYTHON)
    for again in (ticket, copy):
        with pytest.raises(jd.TicketUsed):
            run_write(again, PYTHON)
    copy.close()
    write.half().ends_well()
    assert waited(running).end is End.ENDED


def test_of_many_starts_at_once_one_wins(write):
    ticket, barrier, won = new_ticket(write), threading.Barrier(8), []

    def race():
        barrier.wait()
        with contextlib.suppress(jd.TicketUsed):
            ticket.use("wrapper")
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
    running = jd.start(new_ticket(write), PYTHON)
    os.close(writer)
    seen: list[bytes] = []
    thread = threading.Thread(target=lambda: seen.append(os.read(reader, 1)), daemon=True)
    thread.start()
    thread.join(WAIT_S)  # the end of the pipe comes at once, unless J-Link holds the other side
    assert seen == [b""]
    write.half().ends_well()
    assert waited(running).end is End.ENDED
    os.close(reader)


def test_a_program_that_cannot_be_started(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    result = run_write(ticket, str(tmp_path / "missing"))
    assert result.end is End.NOT_STARTED and result.error and result.pid is None
    assert jd.session_runs(ticket.folder) is Runs.NO
    with pytest.raises(jd.TicketUsed):
        run_write(ticket, str(tmp_path / "missing"))


def test_a_closed_ticket_starts_nothing(write):
    ticket = new_ticket(write)
    ticket.close()
    with pytest.raises(jd.TicketUsed, match="closed"):
        run_write(ticket, PYTHON)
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
    ticket = new_ticket(write)
    with monkeypatch.context() as patch:
        patch.setattr(jd.os, "fsync", _full)
        result = run_write(ticket, PYTHON)
    assert result.end is End.NOT_STARTED and write.lines("starts") == []
    assert jd.session_runs(ticket.folder) is not Runs.YES


def test_a_start_that_another_tan_may_own_leaves_no_record(write, monkeypatch):
    """`started` could not be created, so this tan cannot say that nothing was started."""
    ticket, opened = new_ticket(write), os.open

    def refuse(path, *args, **kwargs):
        if str(path).endswith("started"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return opened(path, *args, **kwargs)

    monkeypatch.setattr(jd.os, "open", refuse)
    assert run_write(ticket, PYTHON).end is End.NOT_STARTED
    assert not (ticket.folder / "process.json").exists() and write.lines("starts") == []


@pytest.mark.parametrize("where", ["token", "records", "stderr", "job"])
def test_an_error_after_the_start_is_not_called_not_started(write, monkeypatch, where):
    """The disk is full, or a quota is, from the moment on when J-Link runs."""
    ticket, start = new_ticket(write), jp.subprocess.Popen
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
    result = run_write(ticket, PYTHON)
    assert result.end is End.ENDED and result.pid == opened[0].pid
    assert (write.folder / "flash.bin").read_bytes() == FLASH


def test_a_failed_start_never_changes_the_record_of_a_running_one(write):
    ticket = new_ticket(write)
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
    ticket = new_ticket(write)
    run_write(ticket, PYTHON)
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
    assert run_write(ticket, "JLink.exe").end is End.NOT_STARTED
    assert [bool(f & 0x01000000) for f in flags] == [True, False][:starts]


@windows
def test_no_other_program_can_write_into_the_output(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    with pytest.raises(PermissionError):
        open(ticket.folder / "stdout.log", "ab")
    ticket.close()


@windows
def test_a_batch_wrapper_gets_the_script_from_every_folder(tmp_path):
    wrapper = tmp_path / "with a space" / "jlink.cmd"
    wrapper.parent.mkdir()
    wrapper.write_text(f'@"{PYTHON}" "%~dp0echo.py" %*\n', encoding="utf-8")
    (wrapper.parent / "echo.py").write_text(
        "import os, sys\nassert os.path.isfile(sys.argv[-1]), sys.argv\n"
        "print('Script processing completed.')\n", encoding="utf-8")
    for name in ("a b", "Hey!", "a&b", "a&b ^c!"):
        ticket = jd.open_session(tmp_path / name, "r\n")
        result = run_write(ticket, str(wrapper))
        assert result.end is End.ENDED and result.returncode == 0, (name, result)
        assert result.stdout == "Script processing completed.\n"
        assert json.loads((ticket.folder / "started").read_text()) == {
            "direct": False, "program": "jlink.cmd"}
    ticket = jd.open_session(tmp_path / "100%", "r\n")
    result = run_write(ticket, str(wrapper))
    assert result.end is End.NOT_STARTED and "cmd.exe would change '%'" in result.error
    assert jd.session_runs(ticket.folder) is Runs.NO
