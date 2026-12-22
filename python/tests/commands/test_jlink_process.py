# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: starting and stopping one J-Link process. No J-Link: the programs started
here are small Python scripts."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tan.commands import jlink_process as jp

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")


def _alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _gone(pids, wait_s=8.0) -> bool:
    end = time.monotonic() + wait_s
    while any(_alive(p) for p in pids) and time.monotonic() < end:
        time.sleep(0.05)
    return not any(_alive(p) for p in pids)


#: A wrapper that starts the "J-Link", writes both PIDs and ends as `argv[2]` says. With
#: `detach` the J-Link does not hold the wrapper's output; with `setsid` it leaves the group.
WRAPPER = """
import os, signal, subprocess, sys, time
pids, ending, *how = sys.argv[1:]
quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if "detach" in how else {}
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                         start_new_session="setsid" in how, **quiet)
print("Connecting to J-Link", flush=True)
with open(pids + ".part", "w") as fh:
    fh.write(f"{os.getpid()} {child.pid}")
os.replace(pids + ".part", pids)
if ending == "crash":
    os.kill(os.getpid(), signal.SIGSEGV)
if ending == "wait":
    time.sleep(120)
sys.exit(int(ending))
"""


@pytest.fixture
def wrapper(tmp_path):
    script, pids = tmp_path / "wrapper.py", tmp_path / "pids"
    script.write_text(WRAPPER, encoding="utf-8")

    def argv(*how):
        return [sys.executable, str(script), str(pids), *how]

    def started():
        end = time.monotonic() + 20
        while not pids.exists() and time.monotonic() < end:
            time.sleep(0.02)
        return [int(p) for p in pids.read_text().split()]

    argv.started = started
    yield argv
    for pid in started() if pids.exists() else ():
        if _alive(pid):  # only what this test started
            os.kill(pid, signal.SIGTERM)


def test_a_timeout_stops_the_whole_process_tree(wrapper):
    start = time.monotonic()
    out = jp.run_process(wrapper("wait"), sys.executable, 5)
    assert out.timed_out and out.stopped and not out.success and time.monotonic() - start < 60
    assert "timed out after 5s and was killed" in out.stderr
    assert "Connecting to J-Link" in out.stdout  # what it had printed is kept
    assert _gone(wrapper.started())


@pytest.mark.parametrize("ending,returncode", [
    pytest.param("crash", -signal.SIGSEGV, marks=posix), ("3", 3)])
def test_a_j_link_left_behind_by_its_wrapper_is_stopped(wrapper, ending, returncode):
    """The wrapper dies or gives up while J-Link still runs: a repeat would meet it."""
    out = jp.run_process(wrapper(ending, "detach"), sys.executable, 30)
    pids = wrapper.started()
    assert out.returncode == returncode and not out.timed_out and out.stopped
    assert not _alive(pids[1])  # already when `run_process` returns


@posix
def test_a_survivor_that_holds_the_output_is_not_called_stopped(wrapper, monkeypatch):
    """`setsid` hides it from the process group; its open output still gives it away."""
    monkeypatch.setattr(jp, "_KILL_GRACE_S", 0.3)
    out = jp.run_process(wrapper("wait", "setsid"), sys.executable, 2)
    assert out.timed_out and out.stopped is False
    assert "could not be stopped completely" in out.stderr


@posix
def test_no_permission_to_look_is_not_gone(monkeypatch):
    def refused(_pid, _sig):
        raise PermissionError

    monkeypatch.setattr(jp.os, "killpg", refused)
    monkeypatch.setattr(sys, "platform", "darwin")  # macOS says so for ended members too
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait(timeout=20)
    assert jp._group_ended(proc, 0.05) is False


#: tan's side of an interrupted run: it says when J-Link is started and which exception came.
DRIVER = """
import sys
sys.path.insert(0, {root!r})
from tan.commands import jlink_process as jp
{extra}
try:
    jp.run_process({argv!r}, sys.executable, 60)
except BaseException as err:
    out = err.jlink_output
    print(type(err).__name__, getattr(err, "code", ""), "Connecting" in out.stdout, flush=True)
"""


def _tan(argv, extra=""):
    root = str(Path(jp.__file__).resolve().parents[2])
    code = DRIVER.format(root=root, argv=argv, extra=extra)
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)


@posix
@pytest.mark.parametrize("name,seen", [
    ("SIGTERM", "SystemExit 143 True"), ("SIGHUP", "SystemExit 129 True"),
    ("SIGINT", "KeyboardInterrupt  True")])
def test_a_signal_to_tan_stops_j_link_first(wrapper, name, seen):
    tan = _tan(wrapper("wait"))
    pids = wrapper.started()
    tan.send_signal(getattr(signal, name))
    out, _ = tan.communicate(timeout=30)
    assert out.strip() == seen and not any(_alive(p) for p in pids)


@posix
def test_a_second_ctrl_c_does_not_interrupt_the_stopping(wrapper):
    slow = ("real = jp.kill_tree\n"
            "def kill(*a):\n    import time; print('stopping', flush=True); time.sleep(1)\n"
            "    return real(*a)\n"
            "jp.kill_tree = kill")
    tan = _tan(wrapper("wait"), slow)
    pids = wrapper.started()
    tan.send_signal(signal.SIGINT)
    assert tan.stdout.readline().strip() == "stopping"
    tan.send_signal(signal.SIGINT)
    out, _ = tan.communicate(timeout=30)
    assert out.strip() == "KeyboardInterrupt  True" and not any(_alive(p) for p in pids)


def test_the_signal_handlers_are_put_back():
    before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    assert jp.run_process([sys.executable, "-c", "pass"], sys.executable, 30).success
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_on_windows_j_link_ends_with_a_killed_tan(wrapper):
    # Its own PID: in a virtual environment `python.exe` is a launcher and tan is its child.
    tan = _tan(wrapper("wait"), "import os; print(os.getpid(), flush=True)")
    pids, itself = wrapper.started(), int(tan.stdout.readline())
    time.sleep(0.5)
    assert all(_alive(p) for p in pids)
    os.kill(itself, signal.SIGTERM)  # TerminateProcess: tan runs no code of its own any more
    tan.communicate(timeout=20)
    assert _gone(pids)


def test_a_missing_program_is_not_started(tmp_path):
    out = jp.run_process(["JLinkExe"], str(tmp_path / "none"), 5)
    assert not out.started and not out.success and "could not spawn" in out.stderr and out.error


def test_a_script_that_cannot_be_written_starts_nothing(monkeypatch):
    def full(**_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jp.tempfile, "mkstemp", full)
    monkeypatch.setattr(jp, "run_process", lambda *_a: pytest.fail("started"))
    out = jp.spawn(["JLinkExe"], "exit\n", 5, "/x/JLinkExe")
    assert not out.started and "No space left on device" in out.error


def test_spawn_sends_the_preamble_and_removes_the_script_file():
    """Python plays J-Link: it gets the script path as its last argument."""
    show = "import sys; print(sys.argv[-1]); print(open(sys.argv[-1]).read())"
    out = jp.spawn([sys.executable, "-c", show], "si SWD\nexit\n", 30, sys.executable)
    path, *lines = out.stdout.split()
    assert out.success and lines[:2] == ["exec", "DisableAutoUpdateFW"] and lines[-1] == "exit"
    assert os.path.basename(path).startswith("tan-jlink-") and not os.path.exists(path)
