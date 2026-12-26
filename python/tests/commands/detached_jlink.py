# SPDX-License-Identifier: Apache-2.0
"""What the tests of a detached J-Link share (tan-cli#1731). `fake_jlink.py` stops half way until
the test lets it go on, so no test depends on timing."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt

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


def until(what, why: str) -> None:
    end = time.monotonic() + WAIT_S
    while not what():
        assert time.monotonic() < end, f"waited {WAIT_S:.0f}s for: {why}"
        time.sleep(0.01)


def in_time(what, *args):
    """`what(*args)`, but a wait that never ends fails the test instead of blocking all others."""
    done, failed = [], []

    def run():
        try:
            done.append(what(*args))
        except BaseException as err:  # noqa: BLE001 -- raised again below
            failed.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(WAIT_S)
    assert not thread.is_alive(), f"{what.__name__} did not end within {WAIT_S:.0f}s"
    if failed:
        raise failed[0]
    return done[0]


def run_write(ticket, exe):
    return in_time(jd.run_write, ticket, exe)


def waited(running):
    return in_time(running.wait, [])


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
        until(lambda: (self.folder / "half").exists() and list(
            self.folder.glob("sessions/*/process.json")), f"half of the write; {self.said()}")
        return self

    @property
    def session(self) -> Path:
        (found,) = self.folder.glob("sessions/*")
        return found

    def said(self) -> str:
        """Without the warning that a Windows job around the tests causes."""
        return "\n".join(line for line in self.lines("tan.err") if "Windows may end" not in line)

    def hears(self, text: str) -> None:
        until(lambda: text in self.said(), f"{text!r} from tan")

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
        until(lambda: jd.session_runs(self.session) is not Runs.YES, "the end of J-Link")
        assert self.lines("signals") == []
        assert (self.folder / "flash.bin").read_bytes() == FLASH
        assert (self.folder / "done").exists()  # it ended before the token was free
        assert len(self.lines("starts")) == 1
        assert jd.session_runs(self.session) is Runs.NO
        out = (self.session / "stdout.log").read_text(encoding="utf-8")
        assert out.endswith("Script processing completed.\n") and "no input" in out

    def result(self) -> dict:
        until((self.folder / "result").exists, "the result of tan")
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


def new_ticket(write, mode: str = "write") -> jd.Ticket:
    ticket = jd.open_session(write.folder / "sessions", "r\n")
    ticket.argv[:] = [PYTHON, str(PROGRAMS / "fake_jlink.py"), str(write.folder), mode]
    return ticket
