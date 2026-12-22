# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the one place that starts J-Link. No hardware and no J-Link: the programs
started here are small Python scripts."""
from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

import pytest

from tan.commands import jlink_runner as jr
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, ProbeSelection, probe_set
from tan.core.jlink_session import Cause, Kind, Outcome
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH,
)

SERIAL = "000999000001"
PROBE = JLinkProbe("3-4.2", SERIAL)
LISTED = jr.Spawned(f"J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link\n",
                    returncode=0)
OK = jr.Spawned(CONNECTED_BANNER + "Script processing completed.\n", returncode=0)
BEFORE = jr.Spawned(PRE_TARGET_CRASH, returncode=139)
AFTER = jr.Spawned(POST_TARGET_CRASH, returncode=139)
TIMEOUT = jr.Spawned(CONNECTED_BANNER, timed_out=True)


# ── a real process ──────────────────────────────────────────────────────────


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


#: A wrapper that starts the "J-Link", writes both PIDs and waits, as on a test bench.
WRAPPER = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
with open(sys.argv[1] + ".part", "w") as fh:
    fh.write(f"{os.getpid()} {child.pid}")
os.replace(sys.argv[1] + ".part", sys.argv[1])
print("Connecting to J-Link", flush=True)
time.sleep(120)
"""


def test_a_timeout_stops_the_whole_process_tree(tmp_path):
    script, pids = tmp_path / "wrapper.py", tmp_path / "pids"
    script.write_text(WRAPPER, encoding="utf-8")
    start = time.monotonic()
    out = jr.run_process([sys.executable, str(script), str(pids)], sys.executable, 5)
    assert out.timed_out and out.stopped and not out.success and time.monotonic() - start < 60
    assert "timed out after 5s and was killed" in out.stderr
    assert "Connecting to J-Link" in out.stdout  # what it had printed is kept
    parent, child = (int(p) for p in pids.read_text().split())
    end = time.monotonic() + 5
    while (_alive(parent) or _alive(child)) and time.monotonic() < end:
        time.sleep(0.05)
    assert not _alive(parent) and not _alive(child)


def test_an_interrupt_also_stops_the_process(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(jr, "kill_tree", lambda proc: stopped.append(proc) or proc.kill())

    def interrupt(self, *_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(jr.subprocess.Popen, "communicate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        jr.run_process([sys.executable, "-c", "pass"], sys.executable, 5)
    [proc] = stopped
    proc.wait(timeout=10)
    proc.stdout.close()
    proc.stderr.close()


def test_a_missing_program_is_not_started(tmp_path):
    out = jr.run_process(["JLinkExe"], str(tmp_path / "none"), 5)
    assert not out.started and not out.success and "could not spawn" in out.stderr


def test_spawn_sends_the_preamble_and_removes_the_script_file():
    """Python plays J-Link: it gets the script path as its last argument."""
    show = "import sys; print(sys.argv[-1]); print(open(sys.argv[-1]).read())"
    out = jr.spawn([sys.executable, "-c", show], "si SWD\nexit\n", 30, sys.executable)
    path, *lines = out.stdout.split()
    assert out.success and lines[:2] == ["exec", "DisableAutoUpdateFW"] and lines[-1] == "exit"
    assert os.path.basename(path).startswith("tan-jlink-") and not os.path.exists(path)


# ── sessions with a stub program ────────────────────────────────────────────


class Stub:
    """Answers every `spawn` from a list; the last answer repeats."""

    def __init__(self, monkeypatch, sessions, listings=(LISTED,)):
        self.sessions, self.listings = list(sessions), list(listings)
        self.sent: list[SimpleNamespace] = []
        self.waits: list[float] = []
        monkeypatch.setattr(jr, "spawn", self._spawn)
        monkeypatch.setattr(jr, "_sleep", self.waits.append)

    def _spawn(self, argv, script, timeout, exe, *, extra_env=None, script_prefix=""):
        self.sent.append(SimpleNamespace(argv=argv, script=script, timeout=timeout, env=extra_env))
        queue = self.listings if script == jr.LISTING else self.sessions
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def scripts(self):
        return [s.script for s in self.sent if s.script != jr.LISTING]


def _guard(enumerate_probes=lambda: [PROBE]):
    selection = ProbeSelection(serial=SERIAL, usb_path="3-4.2", source="flag", visible=1)
    return SimpleNamespace(
        selection=selection, snapshot=probe_set([PROBE]), enumerate_probes=enumerate_probes, echo={},
        env=lambda: {"TAN_PROBE_USB_PATH": "3-4.2"}, tripped=None, tripped_code=None,
        jlink_source=None)


def _runner(tmp_path, guard=None):
    return jr.JlinkRunner(JlinkBinary("/x/JLinkExe", "flag"), "tan test",
                          str(tmp_path / "logs" / "t.log"), guard)


def _outcomes(res):
    return [a.outcome for a in res.attempts]


def test_a_crashed_read_is_repeated_and_every_try_is_recorded(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [AFTER, TIMEOUT, OK])
    runner = _runner(tmp_path)
    res = runner.run(jr.Job(Kind.READ, "read", "exit\n"))
    assert res.ok and _outcomes(res) == [Outcome.CRASHED_AFTER_TARGET, Outcome.TIMED_OUT, Outcome.OK]
    assert stub.waits == [2.0, 2.0] and res.facts.completed and len(res.seen) == 3
    link = runner.connection()
    assert link["cause"] is None and [a["attempt"] for a in link["attempts"]] == [1, 2, 3]
    text = open(link["transcriptPath"], encoding="utf-8").read()
    assert text.startswith("# tan test\n") and text.count("## stdout") == 3
    assert text.count("## read (retry) script (exactly as sent)\nexec DisableAutoUpdateFW\n") == 2
    assert all(s.argv[1:3] == ["-NoGui", "1"] and s.timeout == 300.0 for s in stub.sent)


def test_three_tries_and_no_more(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [AFTER])
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert len(stub.sent) == 3 and res.cause is Cause.JLINK_CRASHED and not res.ok


@pytest.mark.parametrize("kind,first,starts", [
    (Kind.RAM_LOAD, BEFORE, 2), (Kind.RAM_LOAD, AFTER, 1), (Kind.RAM_LOAD, TIMEOUT, 1),
    (Kind.RESET, BEFORE, 1), (Kind.RESET, AFTER, 1), (Kind.RESET, TIMEOUT, 1),
])
def test_a_session_that_changes_the_board(tmp_path, monkeypatch, kind, first, starts):
    stub = Stub(monkeypatch, [first, OK])
    assert _runner(tmp_path).run(jr.Job(kind, "x", "x\n")).ok is (starts == 2)
    assert len(stub.sent) == starts


@pytest.mark.parametrize("answers,identified,starts,state", [
    ([BEFORE, OK], True, 2, "done"), ([BEFORE, OK], False, 1, "not-started"),
    ([BEFORE], True, 2, "not-started"), ([BEFORE, AFTER], True, 2, "unknown"),
    ([AFTER, OK], True, 1, "unknown"), ([TIMEOUT, OK], True, 1, "unknown"),
])
def test_an_mram_write_is_repeated_once_after_a_new_identify(
        tmp_path, monkeypatch, answers, identified, starts, state):
    stub, asked = Stub(monkeypatch, answers), []
    job = jr.Job(Kind.MRAM_WRITE, "w", "w\n", identify=lambda: asked.append(1) or identified)
    res = _runner(tmp_path).run(job)
    assert len(stub.sent) == starts and res.write_state == state
    assert len(asked) == (1 if answers[0] is BEFORE else 0)


def test_an_mram_write_without_an_identify_is_never_repeated(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [BEFORE, OK])
    assert not _runner(tmp_path).run(jr.Job(Kind.MRAM_WRITE, "w", "w\n")).ok
    assert len(stub.sent) == 1


def test_the_wrong_chip_is_never_asked_twice(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [TIMEOUT])  # its cut transcript has the SW-DP ID 0x4C013477
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n", expected_dpidr="0x0BE12477"))
    assert len(stub.sent) == 1 and res.cause is Cause.WRONG_CHIP


def test_a_j_link_that_could_not_be_stopped_is_not_joined_by_a_second(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [jr.Spawned(timed_out=True, stopped=False)])
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n"))
    assert len(stub.sent) == 1 and "may still hold the probe" in res.message()


def test_prepare_runs_before_every_attempt(tmp_path, monkeypatch):
    Stub(monkeypatch, [AFTER, OK])
    calls = []
    _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n", prepare=lambda: calls.append(1)))
    assert len(calls) == 2


# ── the probe check before a session ────────────────────────────────────────


def test_the_probe_is_checked_before_every_attempt(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [AFTER, OK])
    guard = _guard()
    assert _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n")).ok
    assert [s.script == jr.LISTING for s in stub.sent] == [True, False, True, False]
    assert all(s.env == {"TAN_PROBE_USB_PATH": "3-4.2"} for s in stub.sent)
    assert guard.tripped is None


def test_a_probe_that_is_re_enumerating_is_waited_for(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    seen = [[], [PROBE]]
    guard = _guard(lambda: seen.pop(0) if len(seen) > 1 else seen[0])
    res = _runner(tmp_path, guard).run(jr.Job(Kind.RESET, "pulse", "r0\n"))
    assert res.ok and _outcomes(res) == [Outcome.PROBE_LOST, Outcome.OK, Outcome.OK]
    assert stub.scripts() == ["r0\n"] and stub.waits == [2.0]


@pytest.mark.parametrize("now,outcome,tries", [
    ([], Outcome.PROBE_LOST, 3),
    ([PROBE, JLinkProbe("3-9", "1")], Outcome.PROBE_CHANGED, 1),
    ([JLinkProbe("3-4.2", "1")], Outcome.PROBE_CHANGED, 1),
])
def test_another_set_of_probes_stops_the_session(tmp_path, monkeypatch, now, outcome, tries):
    stub = Stub(monkeypatch, [OK])
    guard = _guard(lambda: now)
    res = _runner(tmp_path, guard).run(jr.Job(Kind.RESET, "pulse", "r0\n"))
    assert res.refused and res.outcome is outcome and len(res.attempts) == tries
    assert stub.sent == [] and guard.tripped_code == "verify-failed" and guard.tripped


def test_an_unreadable_usb_tree_stops_the_session(tmp_path, monkeypatch):
    def broken():
        raise ProbeEnumerationError("no sysfs")

    stub = Stub(monkeypatch, [OK])
    guard = _guard(broken)
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and stub.sent == [] and "no sysfs" in guard.tripped
    assert res.cause is None and len(res.attempts) == 1  # not "the probe is gone"


def test_a_listing_without_the_selected_probe_stops_the_session(tmp_path, monkeypatch):
    other = jr.Spawned("J-Link[0]: Connection: USB, Serial number: 1, ProductName: J-Link\n",
                       returncode=0)
    stub = Stub(monkeypatch, [OK], [other])
    res = _runner(tmp_path, _guard()).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and stub.scripts() == [] and res.cause is Cause.PROBE_LOST


# ── the transcript file ─────────────────────────────────────────────────────


def test_where_the_transcript_goes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    cache = os.path.join(str(tmp_path / "xdg"), "tan", "probe-logs")
    assert os.path.dirname(jr.transcript_file("reset")) == cache
    assert os.path.dirname(jr.transcript_file("p", str(tmp_path / "none"))) == cache
    inside = jr.transcript_file("probe-read", str(tmp_path))
    assert os.path.dirname(inside) == os.path.join(str(tmp_path), "flash-logs")
    assert os.path.basename(inside).startswith("probe-read-") and inside.endswith("Z.log")


def test_an_unwritable_transcript_does_not_fail_the_session(tmp_path, monkeypatch):
    Stub(monkeypatch, [OK])
    (tmp_path / "logs").write_text("a file, not a directory")
    runner = _runner(tmp_path)
    assert runner.run(jr.Job(Kind.READ, "x", "x\n")).ok
    assert runner.transcript_error and runner.connection()["transcriptPath"] is None
