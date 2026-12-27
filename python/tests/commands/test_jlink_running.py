# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: whether a J-Link still runs on this PC. An unknown answer is never "no"."""
from __future__ import annotations

import io
import os
import subprocess
import sys
import time

import pytest

from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_running

LISTER = "_windows" if os.name == "nt" else "_linux" if sys.platform == "linux" else "_macos"


def _names(monkeypatch, *names):
    monkeypatch.setattr(jlink_running, LISTER, lambda: list(names))


@pytest.mark.parametrize("names, found", [
    (["python", "JLinkExe"], True),
    (["python", "JLink.exe"], True),
    (["python", "JLinkGUIServer"], False),
    (["python"], False),
])
def test_the_names_of_jlink_commander(monkeypatch, names, found):
    _names(monkeypatch, *names)
    assert jlink_running.running() is found


def test_a_program_with_its_own_name_counts_too(monkeypatch):
    _names(monkeypatch, "python", "my-jlink-with-a-long-name"[: 15 if os.name != "nt" else None])
    assert jlink_running.running() is False
    assert jlink_running.running(os.path.join("x", "my-jlink-with-a-long-name")) is True


@pytest.mark.parametrize("error", [
    OSError("no"), ValueError("no"), subprocess.TimeoutExpired("ps", 30),
    subprocess.CalledProcessError(1, "ps"),
])
def test_programs_that_cannot_be_listed_are_unknown(monkeypatch, error):
    def fails():
        raise error

    monkeypatch.setattr(jlink_running, LISTER, fails)
    assert jlink_running.running() is None
    _names(monkeypatch)
    assert jlink_running.running() is None


@pytest.mark.parametrize("pids, error, found", [
    (["1", "50"], None, False),
    (["1", "50", "60"], FileNotFoundError(2, "gone"), False),
    (["1", "50", "60"], ProcessLookupError(3, "gone"), False),
    (["1", "50", "60"], PermissionError(13, "no"), None),  # hidepid=1
    (["50"], None, None),  # hidepid=2 hides process 1 and the J-Link of another user
])
def test_a_program_that_linux_hides_is_not_called_ended(monkeypatch, pids, error, found):
    def fake_open(path, **_kw):
        if path == "/proc/60/stat":
            raise error
        return io.StringIO(f"{path.split('/')[2]} (python3) S 1")

    monkeypatch.setattr(jlink_running, LISTER, jlink_running._linux)
    monkeypatch.setattr(jlink_running.os, "listdir", lambda _path: [*pids, "self"])
    monkeypatch.setattr(jlink_running, "open", fake_open, raising=False)
    assert jlink_running.running() is found


def test_the_real_list_has_this_python():
    names = getattr(jlink_running, LISTER)()
    assert any("py" in n.lower() for n in names), names


@pytest.mark.skipif(not pt.SEES_ALL or os.uname().machine not in ("x86_64", "aarch64"),
                    reason="needs /proc and the number of the exit call")
def test_a_jlink_whose_first_thread_has_ended_still_runs(monkeypatch):
    """Linux lists it as ended ("Z"), but another thread can still write. At its real end it counts no more,
    also when nobody has collected it yet."""
    number = {"x86_64": 60, "aarch64": 93}[os.uname().machine]  # exit: ends only this thread
    monkeypatch.setattr(jlink_running, "NAMES", ())  # a J-Link of another test does not count here
    name = f"JL{os.getpid()}"
    code = ("import ctypes, sys, threading\n"
            f"open('/proc/self/comm', 'w').write('{name}')\n"
            "threading.Thread(target=sys.stdin.read).start()\n"
            f"ctypes.CDLL(None).syscall({number}, 0)\n")
    marker = pt.new_marker()
    left = subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, env={**os.environ, **marker})

    def state():
        with open(f"/proc/{left.pid}/stat", encoding="utf-8") as fh:
            return fh.read().rpartition(")")[2].split()[0]

    def until(what):
        end = time.monotonic() + 20
        while not what() and time.monotonic() < end:
            time.sleep(0.02)
        return what()

    try:
        assert until(lambda: state() == "Z")
        assert jlink_running.running(name) is True
        assert pt.marked_pids(marker[pt.MARKER]) == [left.pid]
        left.kill()
        assert until(lambda: jlink_running.running(name) is False)
        assert state() == "Z" and pt.marked_pids(marker[pt.MARKER]) == []
    finally:
        left.kill()
        left.wait()
