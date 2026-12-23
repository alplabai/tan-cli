# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: starting and stopping one J-Link process. No J-Link: the programs started
here are small Python scripts."""
from __future__ import annotations

import importlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import jlink_process as jp
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH,
)

LINUX = os.path.isfile("/proc/self/stat")
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")
linux = pytest.mark.skipif(not LINUX, reason="needs /proc")
#: Before Python 3.13 macOS has no `os.waitid`: what a wrapper left behind is noticed there, but
#: tan does not signal a group whose number may be free again.
can_wait = pytest.mark.skipif(os.name != "nt" and not hasattr(os, "waitid"), reason="os.waitid")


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
    # A process that has ended stays in the list ("Z") until its parent collects it. For a J-Link
    # whose wrapper is gone that is PID 1, at a time that neither tan nor the test controls.
    if LINUX:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return False
        state = stat.rpartition(")")[2].split()[0]
    else:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                               text=True, timeout=30).stdout.strip()
    return bool(state) and state[0] not in "ZX"


@posix
@can_wait
def test_an_ended_process_that_nobody_collected_is_not_alive():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    assert _alive(child.pid)
    child.kill()
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # it has ended and is still listed
    os.kill(child.pid, 0)
    assert not _alive(child.pid)
    child.communicate()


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
if "no-marker" in how:
    quiet["env"] = {k: v for k, v in os.environ.items() if k != "TAN_JLINK_RUN_ID"}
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
def wrapper(tmp_path, monkeypatch):
    script, pids, real = tmp_path / "wrapper.py", tmp_path / "pids", jp._Run._exited
    script.write_text(WRAPPER, encoding="utf-8")

    def exited(run, limit_s):
        """The time limit begins when the "J-Link" runs, however slow this computer starts it."""
        end = time.monotonic() + 20
        while not pids.exists() and time.monotonic() < end:
            if real(run, 0.02):
                return True
        return real(run, limit_s)

    monkeypatch.setattr(jp._Run, "_exited", exited)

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
    assert out.killed
    # Where tan cannot see every program (macOS), it says so instead of "was killed".
    ending = "was killed" if out.certain else "a part of it may still run"
    assert f"timed out after 5s and {ending}" in out.stderr
    assert "Connecting to J-Link" in out.stdout  # what it had printed is kept
    assert _gone(wrapper.started())


windows = pytest.mark.skipif(os.name != "nt", reason="cmd.exe")


def _batch(folder: Path, name: str = "jlink.cmd") -> str:
    """A batch wrapper that prints the arguments which reach the program behind it."""
    folder.mkdir(parents=True)
    (folder / "echo.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n",
                                    encoding="utf-8")
    (folder / name).write_text(f'@"{sys.executable}" "%~dp0echo.py" %*\n', encoding="utf-8")
    return str(folder / name)


@windows
@pytest.mark.parametrize("wrapper", ["plain", "with space", "Hey!", "a&b", "a&b ^c!", "(a),b;c=d"])
@pytest.mark.parametrize("script", ["plain", "with space", "Hey!", "a&b", "a&b ^c!", "(a),b;c=d"])
def test_a_batch_wrapper_gets_every_argument_unchanged(tmp_path, wrapper, script):
    exe = _batch(tmp_path / "wrapper" / wrapper, "jlink.CMD")
    args = ["-NoGui", "1", "x|y<z>&echo planted", str(tmp_path / script / "s.jlink")]
    out = jp.run_process(["JLinkExe", *args], exe, 60)
    assert out.success and json.loads(out.stdout) == args, out


@windows
@pytest.mark.parametrize("text", ["100%", "%TEMP%", 'a"b', "a\nb", "a\rb"])
def test_a_batch_wrapper_is_not_started_with_what_cmd_would_change(tmp_path, monkeypatch, text):
    started = []
    monkeypatch.setattr(jp.subprocess, "Popen", lambda *a, **k: started.append(a))
    for argv, exe in ((["x", text], "C:/tools/JLink.CMD"), (["x"], f"C:/{text}/j.bat")):
        out = jp.run_process(argv, exe, 5)
        assert not out.started and "cmd.exe would change" in out.stderr
        for help_ in ("TAN_JLINK", "--jlink", "%TEMP%", "session folder"):
            assert help_ in out.stderr
    assert started == []


@windows
def test_a_batch_wrapper_can_compare_plain_arguments(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    exe = tmp_path / "tools" / "jlink.cmd"
    exe.parent.mkdir()
    exe.write_text("@if %1==-NoGui if %2==1 if %3==C:\\a_b/c.jlink echo same\n", encoding="utf-8")
    argv = ["JLinkExe", "-NoGui", "1", "C:\\a_b/c.jlink"]
    for name in (str(exe), exe.as_posix(), "tools/jlink.cmd"):
        assert jp.run_process(argv, name, 60).stdout.strip() == "same"


@windows
def test_a_backslash_at_the_end_stays_in_its_argument(tmp_path):
    exe = _batch(tmp_path / "w")
    args = ["C:\\a b\\", "C:\\a b\\\\", "C:\\ab\\", "", "x"]
    assert json.loads(jp.run_process(["JLinkExe", *args], exe, 60).stdout) == args


def test_j_link_itself_gets_its_arguments_as_they_are():
    argv = ["JLinkExe", "a&b", "100%", 'x"y']
    for exe in ("/usr/bin/JLinkExe", "C:/a b/JLink.exe"):
        assert jp._command(argv, exe) == (argv, exe)


def _speaks(tmp_path, monkeypatch, text, *, seconds):
    """A "J-Link" that prints `text` and runs for `seconds`. Each time limit begins when tan has
    the text, however slow this computer is."""
    real, program = jp._Run._exited, tmp_path / "speaks.py"
    program.write_text(f"import time\nprint({text!r}, end='', flush=True)\ntime.sleep({seconds})\n",
                       encoding="utf-8")

    def exited(run, limit_s):
        end = time.monotonic() + 20
        while run.output.texts()[0] != text and time.monotonic() < end:
            time.sleep(0.02)
        return real(run, limit_s)

    monkeypatch.setattr(jp._Run, "_exited", exited)
    return [sys.executable, str(program)]


def test_a_hang_before_the_target_does_not_wait_for_the_time_limit(tmp_path, monkeypatch):
    argv = _speaks(tmp_path, monkeypatch, PRE_TARGET_CRASH, seconds=120)
    start = time.monotonic()
    out = jp.run_process(argv, sys.executable, 100, watch=jp.HangWatch(
        0.3, lambda: 7, idle_s=0.1))
    assert out.hung and out.idle and out.limit_s == 0.3
    assert out.timed_out and out.killed and out.stopped and not out.success
    assert time.monotonic() - start < 60 and out.stdout == PRE_TARGET_CRASH
    assert "no sign of the target" in out.stderr


class _Played(jp._Run):
    """A run without a process and with its own time: `said` is `(second, text)`, and at `ends`
    it ends by itself."""

    def __init__(self, monkeypatch, said, ends=float("inf")):
        self.now, self.said, self.ends, self.output, self.certain = 0.0, said, ends, self, True
        monkeypatch.setattr(jp, "_clock", lambda: self.now)

    changed = property(lambda self: max((t for t, _ in self.said if t <= self.now), default=0.0))

    def texts(self):
        return ["".join(text for t, text in self.said if t <= self.now), ""]

    def _exited(self, limit_s):
        self.now = min(self.now + limit_s, self.ends)
        return self.now >= self.ends

    def _settle(self):
        return True

    stop = _settle

    def result(self, stopped, note=""):
        return jp.Spawned(self.texts()[0], note, 0, stopped=stopped)


def _still(_now):
    return 7


def _unknown(_now):
    return None


def _busy_until(end):
    return lambda now: int(min(now, end))


STARTS = PRE_TARGET_CRASH
WORKS = CONNECTED_BANNER


@pytest.mark.parametrize("said,ends,urbs", [
    ([(50, STARTS), (99, WORKS)], 110, _still),  # a slow wrapper and then a slow J-Link
    ([(1, STARTS), (60, STARTS), (109, WORKS)], 120, _still),  # its first J-Link crashed
    ([(1, STARTS), (70, "License(s): RDI\n"), (140, WORKS)], 150, _unknown),
    ([(1, STARTS), (170, WORKS)], 175, _busy_until(170)),  # USB shows that J-Link is at work
    ([(1, STARTS)], 77, _still),  # it ends just before the look
])
def test_a_slow_start_is_no_hang(monkeypatch, said, ends, urbs):
    run = _Played(monkeypatch, said, ends)
    out = run.wait(900, jp.HangWatch(75, lambda: urbs(run.now)))
    assert out.success and not out.hung and run.now == ends


@pytest.mark.parametrize("said,urbs,at,limit_s,idle", [
    ([(1, STARTS)], _still, 80, 75, True),
    ([(50, STARTS)], _still, 125, 75, True),  # it hangs after a slow wrapper
    ([(1, STARTS), (60, STARTS)], _still, 135, 75, True),  # the second J-Link of a wrapper
    ([(1, STARTS)], _unknown, 80, 75, False),
    ([(1, STARTS)], lambda now: 7 if now < 50 else None, 80, 75, False),
    ([(1, STARTS)], _busy_until(100), 105, 75, True),
    ([(1, STARTS)], _busy_until(900), 185, 180, False),  # at most until the second limit
])
def test_a_hang_is_counted_from_the_last_output(monkeypatch, said, urbs, at, limit_s, idle):
    run = _Played(monkeypatch, said)
    out = run.wait(900, jp.HangWatch(75, lambda: urbs(run.now)))
    assert out.hung and out.timed_out and (run.now, out.limit_s, out.idle) == (at, limit_s, idle)
    assert f"no output for {limit_s}s and no sign of the target, so it was killed" in out.stderr


@pytest.mark.parametrize("text", [
    CONNECTED_BANNER, POST_TARGET_CRASH,
    "",  # a wrapper may hold the output back until J-Link has ended
    "jlink-run: waiting for the probe\n"])
def test_a_session_that_may_be_at_work_keeps_its_time_limit(monkeypatch, text):
    run = _Played(monkeypatch, [(1, text)])
    out = run.wait(902, jp.HangWatch(75, lambda: 7))
    assert out.timed_out and not out.hung and run.now == 902
    assert "timed out after 902s" in out.stderr


@pytest.mark.parametrize("said,urbs,hung", [
    ([(1, STARTS)], _still, True),
    ([(30, STARTS)], _still, False),  # J-Link may just be slow: the slowest start took 49 s
    ([(1, STARTS)], _unknown, False), ([(1, STARTS)], _busy_until(75), False),
    ([(1, STARTS + "License(s): RDI,Fl")], _still, False)])
def test_an_id_session_hung_only_when_that_is_proven(monkeypatch, said, urbs, hung):
    """Its whole time limit is as long, so without the proof it just timed out."""
    run = _Played(monkeypatch, said)
    out = run.wait(75, jp.HangWatch(75, lambda: urbs(run.now), only_proven=True))
    assert out.timed_out and out.hung is hung and out.idle is hung and run.now == 75


def test_a_shortened_id_session_tells_its_real_limit(monkeypatch):
    run = _Played(monkeypatch, [(1, STARTS)])  # the command had only 62 s left
    out = run.wait(62, jp.HangWatch(75, lambda: 7, only_proven=True))
    assert out.hung and run.now == 62 and out.limit_s == 62
    assert "no sign of the target after 62s, so it was killed" in out.stderr


def test_new_output_is_noticed(tmp_path):
    """The time of the last output comes from both pipes of a real process."""
    code = "import sys, time; print('a', flush=True); time.sleep(0.6); print('b', file=sys.stderr)"
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    output = jp._Output(proc)
    while not output.texts()[0]:
        time.sleep(0.01)
    first = output.changed
    assert output.closed(20) and output.changed - first > 0.3
    proc.wait()


@can_wait
@pytest.mark.parametrize("ending,returncode", [
    pytest.param("crash", -signal.SIGSEGV, marks=posix), ("3", 3)])
def test_a_j_link_left_behind_by_its_wrapper_is_stopped(wrapper, ending, returncode):
    """The wrapper dies or gives up while J-Link still runs: a repeat would meet it."""
    out = jp.run_process(wrapper(ending, "detach"), sys.executable, 30)
    pids = wrapper.started()
    assert out.returncode == returncode and not out.timed_out and out.stopped and out.killed
    assert not _alive(pids[1])  # already when `run_process` returns


@pytest.mark.parametrize("code", [0, 3])
def test_a_j_link_that_ended_by_itself_was_not_stopped(code):
    out = jp.run_process([sys.executable, "-c", f"raise SystemExit({code})"], sys.executable, 30)
    assert out.returncode == code and out.stopped
    assert out.killed is False or not out.certain  # without a full look tan stops the group


@posix
@can_wait
def test_a_j_link_left_behind_after_exit_0_is_stopped(wrapper):
    out = jp.run_process(wrapper("0", "detach"), sys.executable, 30)
    pids = wrapper.started()
    assert out.success and not _alive(pids[1])


@posix
def test_a_j_link_that_stays_after_exit_0_is_not_called_stopped(wrapper, monkeypatch):
    monkeypatch.setattr(jp, "kill_tree", lambda *_a: False)
    out = jp.run_process(wrapper("0", "detach"), sys.executable, 30)
    assert out.success and out.stopped is False


@linux
@pytest.mark.parametrize("ending", ["wait", "3", "0"])
def test_a_j_link_that_left_the_process_group_is_found(wrapper, ending):
    """`setsid`, and its output goes elsewhere: only tan's marker still names it."""
    out = jp.run_process(wrapper(ending, "setsid", "detach"), sys.executable, 2)
    pids = wrapper.started()
    assert out.stopped and out.certain and not _alive(pids[1])


@posix
@pytest.mark.parametrize("ending", ["wait", "3"])
def test_a_survivor_that_holds_the_output_is_not_called_stopped(wrapper, monkeypatch, ending):
    """Without the marker and outside the group it cannot be found; its open output still
    gives it away."""
    monkeypatch.setattr(jp, "_KILL_GRACE_S", 0.3)
    out = jp.run_process(wrapper(ending, "setsid", "no-marker"), sys.executable, 2)
    assert out.stopped is False and out.timed_out is (ending == "wait")
    assert "could not be stopped completely" in out.stderr or ending == "3"


@linux
@pytest.mark.parametrize("ending", ["crash", "3", "0", "wait"])
def test_the_group_is_signalled_only_while_its_number_is_taken(wrapper, monkeypatch, ending):
    """Once its first process is reaped, the number of the group can belong to others."""
    real, late = os.killpg, []

    def killpg(pid, sig):
        if sig != 0 and not os.path.exists(f"/proc/{pid}"):
            late.append(sig)
        real(pid, sig)

    monkeypatch.setattr(os, "killpg", killpg)
    jp.run_process(wrapper(ending, "detach"), sys.executable, 2)
    assert late == [] and not _alive(wrapper.started()[1])


@linux
def test_a_reused_process_number_gets_no_signal(monkeypatch):
    """The PID and the marker fit, but the process started at another time."""
    from tan.commands import jlink_proc_tree as pt

    marker = pt.new_marker()
    proc = subprocess.Popen(["sleep", "60"], env={**os.environ, **marker}, start_new_session=True)
    try:
        tree = pt.Tree(SimpleNamespace(pid=-1, returncode=0), marker[pt.MARKER])
        assert list(tree._members()) == [proc.pid]
        sent = []
        with monkeypatch.context() as patch:
            patch.setattr(os, "kill", lambda pid, sig: sent.append(pid))
            tree._signal(signal.SIGTERM)
            patch.setattr(tree, "_members", lambda: {proc.pid: "1"})
            tree._signal(signal.SIGTERM)
        assert sent == [proc.pid]
    finally:
        proc.kill()
        proc.wait()


@posix
def test_no_permission_to_look_is_not_gone(monkeypatch):
    from tan.commands import jlink_proc_tree as pt

    def refused(_pid, _sig):
        raise PermissionError  # macOS says so for ended members too

    monkeypatch.setattr(pt, "SEES_ALL", False)
    monkeypatch.setattr(os, "killpg", refused)
    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    assert pt.Tree(proc, "x").reap(5) is False


@posix
@can_wait
@pytest.mark.parametrize("ending", ["wait", "3", "0"])
def test_without_proc_tan_does_not_claim_more_than_it_sees(wrapper, monkeypatch, ending):
    """As on macOS: the group is stopped, but a program that left it would not be seen."""
    from tan.commands import jlink_proc_tree as pt

    monkeypatch.setattr(pt, "SEES_ALL", False)
    out = jp.run_process(wrapper(ending, "detach"), sys.executable, 2)
    assert _gone(wrapper.started()) and out.stopped and out.certain is False
    assert "may still run" in out.stderr or ending != "wait"


@linux
def test_proc_of_another_pid_namespace_is_not_used(monkeypatch):
    """As after `unshare -pf` without a new `/proc`: its numbers are those of other processes."""
    from tan.commands import jlink_proc_tree as pt

    def unreadable(_path):
        raise OSError

    try:
        importlib.reload(pt)
        assert pt.SEES_ALL is True
        with monkeypatch.context() as patch:
            patch.setattr(os, "getpid", lambda: 1)
            assert importlib.reload(pt).SEES_ALL is False
            sent = []
            patch.setattr(os, "killpg", lambda pid, sig: sent.append(("group", pid)))
            patch.setattr(os, "kill", lambda pid, sig: sent.append(("process", pid)))
            tree = pt.Tree(SimpleNamespace(pid=77, returncode=None), "x")
            patch.setattr(tree, "_members", lambda: pytest.fail("looked at the wrong /proc"))
            tree._signal(signal.SIGTERM)
            assert sent == [("group", 77)] and tree.ended(0) is False
        with monkeypatch.context() as patch:
            patch.setattr(os, "readlink", unreadable)
            assert importlib.reload(pt).SEES_ALL is False
    finally:
        importlib.reload(pt)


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
    print(type(err).__name__, getattr(err, "code", ""), "Connecting" in out.stdout,
          "stopped" if out.stopped and out.certain else "may run", flush=True)
"""


def _tan(argv, extra=""):
    root = str(Path(jp.__file__).resolve().parents[2])
    code = DRIVER.format(root=root, argv=argv, extra=extra)
    return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)


@posix
@pytest.mark.parametrize("name,seen", [
    ("SIGTERM", "SystemExit 143 True"), ("SIGHUP", "SystemExit 129 True"),
    ("SIGQUIT", "SystemExit 131 True"), ("SIGINT", "KeyboardInterrupt  True")])
def test_a_signal_to_tan_stops_j_link_first(wrapper, name, seen):
    tan = _tan(wrapper("wait"))
    pids = wrapper.started()
    tan.send_signal(getattr(signal, name))
    out, _ = tan.communicate(timeout=30)
    how = "stopped" if LINUX else "may run"
    assert out.strip() == f"{seen} {how}" and not any(_alive(p) for p in pids)


@posix
def test_an_interrupt_reports_a_j_link_it_could_not_stop(wrapper):
    tan = _tan(wrapper("wait"), "jp.kill_tree = lambda *a: False")
    wrapper.started()
    tan.send_signal(signal.SIGINT)
    out, _ = tan.communicate(timeout=30)
    assert out.strip() == "KeyboardInterrupt  True may run"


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
    assert out.startswith("KeyboardInterrupt  True") and not any(_alive(p) for p in pids)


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


@linux
def test_a_dying_program_without_its_marker_still_runs(monkeypatch):
    """tan-cli#1741: the environment of a killed program is gone before the program is."""
    from tan.commands import jlink_proc_tree as pt

    marker = pt.new_marker()
    first = subprocess.Popen([sys.executable, "-c", "pass"])
    left = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                            env={**os.environ, **marker}, start_new_session=True)
    try:
        tree = pt.Tree(first, marker[pt.MARKER])
        end = time.monotonic() + 20
        while left.pid not in tree._members() and time.monotonic() < end:
            time.sleep(0.02)  # its environment shows only after the program was loaded
        monkeypatch.setattr(pt, "_marked", lambda *_a: False)
        assert not tree.ended(0)
        # Another program with the same PID has another start time.
        real, tree._seen[left.pid] = tree._seen[left.pid], "0"
        assert tree.ended(0)
        tree._seen[left.pid] = real
    finally:
        left.kill()
        left.wait()
    assert tree.ended(1) and tree.reap(20)


@linux
def test_tan_looks_before_it_sends_a_signal(monkeypatch):
    """tan-cli#1741: a wrapper can pass the signal on, so afterwards the marker may be gone."""
    from tan.commands import jlink_proc_tree as pt

    first = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                             start_new_session=True)
    order, real = [], os.killpg
    tree = pt.Tree(first, "none")
    members = tree._members
    monkeypatch.setattr(tree, "_members", lambda: order.append("look") or members())
    monkeypatch.setattr(os, "killpg", lambda *a: order.append("signal") or real(*a))
    assert tree.stop(20, 20) and order[:2] == ["look", "signal"]


@linux
@pytest.mark.skipif(os.name == "nt" or os.uname().machine not in ("x86_64", "aarch64"),
                    reason="needs the number of the exit call")
def test_a_program_whose_first_thread_has_ended_still_runs():
    """tan-cli#1741: `/proc` shows "Z" for it although another thread can still use the probe."""
    from tan.commands import jlink_proc_tree as pt

    number = {"x86_64": 60, "aarch64": 93}[os.uname().machine]  # exit: ends only this thread
    code = ("import ctypes, sys, threading\n"
            "threading.Thread(target=sys.stdin.read).start()\n"
            f"ctypes.CDLL(None).syscall({number}, 0)\n")
    marker = pt.new_marker()
    first = subprocess.Popen([sys.executable, "-c", "pass"])
    left = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                            env={**os.environ, **marker}, start_new_session=True)
    try:
        tree = pt.Tree(first, marker[pt.MARKER])
        tree._seen[left.pid] = pt._stat(left.pid)[2]
        end = time.monotonic() + 20
        while _alive(left.pid) and time.monotonic() < end:
            time.sleep(0.02)
        assert not _alive(left.pid) and not tree.ended(0)
    finally:
        left.kill()
        left.wait()
    assert tree.ended(1) and tree.reap(20)
