# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: no session of `tan flash` starts before the probe is back after a J-Link that did
not end cleanly. `fake_probe.Probe` leaves USB 3.0 s after such an end, for 1.2 s, and has the list
of the sessions that would have been cut off."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tan.commands import jlink_running
from tan.commands import jlink_detached as jd
from tan.commands import jlink_notes as notes
from tan.commands import jlink_runner as jr
from tan.commands.jlink_process import Spawned
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_session import Kind
from tests.commands.fake_probe import AWAY_S, LEAVES_S, SERIAL, Probe
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_sector_guard import JLink, _flash, _records
from tests.commands.test_flash_write_session import WHOLE, _ran

MINE = {"probe_serial": SERIAL}
CUT = "SEGGER J-Link Commander V9.99\nJ-Link>connect\n"


@pytest.fixture(params=[True, False], ids=["usb", "blind"])
def probe(monkeypatch, request):
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    return Probe(monkeypatch, visible=request.param)


@pytest.fixture
def mine(probe):
    """Without a view of the USB devices there is no serial number to choose either."""
    return MINE if probe.visible else {}


def _files() -> list[Path]:
    return sorted(notes._store().glob("*.json"))


def test_a_flash_without_a_bad_end_never_waits(tmp_path, monkeypatch, probe, mine):
    JLink(monkeypatch)
    probe.watches(monkeypatch)
    slept = []
    monkeypatch.setattr(jr, "_sleep", slept.append)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=mine)[0] == 0
    assert slept == [] and _files() == [] and len(probe.starts) >= 4


@pytest.mark.parametrize("change", [
    {"returncode": 1, "stdout": CUT},  # the Task Manager of Windows ends a program with 1
    {"returncode": 139, "stdout": CUT}, {"returncode": 137, "stdout": WHOLE},
    {"returncode": 0, "stdout": CUT}, {"returncode": None, "stdout": WHOLE}])
def test_the_session_after_a_write_that_ended_badly_waits(
        tmp_path, monkeypatch, probe, mine, change):
    JLink(monkeypatch)
    probe.watches(monkeypatch)
    _ran(monkeypatch, change)
    real = jd.run_write

    def run_write(*a, **k):
        result = real(*a, **k)
        probe.stopped()
        return result

    monkeypatch.setattr(jd, "run_write", run_write)
    _flash(tmp_path, monkeypatch, probe_kwargs=mine)
    assert probe.stops and probe.starts[-1][0] == "read" and probe.bad == []


@pytest.fixture
def cut_off(tmp_path, monkeypatch, probe, mine):
    """The board and the record of a tan that was killed during the write."""
    board, _data = _interrupted(tmp_path, monkeypatch, probe=mine)
    (record,) = _records()
    return board, record


@pytest.mark.parametrize("code", [1, 139, None])
def test_a_write_that_ended_badly_after_its_tan_was_killed(
        tmp_path, monkeypatch, probe, mine, cut_off, code):
    """tan was killed before it could note the bad end, or before J-Link was stopped (`None`)."""
    board, record = cut_off
    folder = Path(record.session)
    (folder / "stdout.log").write_text(CUT, encoding="utf-8")
    if code is not None:
        (folder / "exited.json").write_text(json.dumps({"returncode": code}), encoding="utf-8")
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.NO)
    probe.stopped(0.2)
    fake = JLink(monkeypatch, board=board)
    probe.watches(monkeypatch)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake, probe=mine)
    assert out[0] == 0 and probe.starts and not probe.bad_on_the_board()


def test_the_answer_after_an_unproven_end_waits(tmp_path, monkeypatch, probe, mine, cut_off):
    """The user has just stopped the J-Link that tan could not see, and says so."""
    board, _record = cut_off
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.UNKNOWN)
    probe.stopped(0.2)
    fake = JLink(monkeypatch, board=board)
    probe.watches(monkeypatch)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake, probe=mine)
    assert out[0] == 0 and probe.starts and not probe.bad_on_the_board()


def test_a_write_with_a_clean_end_needs_no_wait_later(tmp_path, monkeypatch, probe, mine, cut_off):
    board, record = cut_off
    folder = Path(record.session)
    (folder / "stdout.log").write_text(WHOLE, encoding="utf-8")
    (folder / "exited.json").write_text('{"returncode": 0}', encoding="utf-8")
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.NO)
    slept = []
    monkeypatch.setattr(jr, "_sleep", slept.append)
    fake = JLink(monkeypatch, board=board)
    assert _rerun(tmp_path, monkeypatch, board, "restore", fake=fake, probe=mine)[1][0] == 0
    assert slept == []


@pytest.mark.parametrize("age", [0.0, 400.0, 40 * 86400.0, -500.0])
def test_a_read_that_its_tan_did_not_see_end_counts_whatever_its_age(
        tmp_path, monkeypatch, probe, mine, age):
    """tan was killed; that J-Link was stopped only now. `-500`: the clock was changed."""
    fake = JLink(monkeypatch)
    probe.watches(monkeypatch)
    kept = []

    def before(_n, _script, _board):
        kept[:] = [(p, p.read_text(encoding="utf-8")) for p in _files()]
        fake.before = None
        raise KeyboardInterrupt

    fake.before = before
    with pytest.raises(KeyboardInterrupt):
        _flash(tmp_path, monkeypatch, probe_kwargs=mine)
    ((path, text),) = kept
    path.write_text(text, encoding="utf-8")
    probe.now += age
    probe.stopped()
    assert _flash(tmp_path, monkeypatch, probe_kwargs=mine)[0] == 0
    assert probe.bad == [] and _files() == []


def _runner(tmp_path, monkeypatch, answer) -> jr.JlinkRunner:
    def spawn(*_a, **_k):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(jr, "spawn", spawn)
    return jr.JlinkRunner(
        JlinkBinary("JLinkExe", "test"), "tan probe dump", str(tmp_path / "probe.log"))


def _cut(kind=KeyboardInterrupt, **said):
    err = kind()
    err.jlink_output = Spawned(CUT, **said)
    return err


BAD = {
    "ctrl-c": _cut(), "sigterm": _cut(SystemExit), "time limit": Spawned(CUT, timed_out=True),
    "crash": Spawned(CUT, returncode=139), "left behind": Spawned(WHOLE, returncode=0, killed=True),
    "lost wrapper": Spawned(CUT, returncode=255)}


@pytest.mark.parametrize("end", BAD)
def test_a_flash_waits_after_a_stopped_session_of_another_command(
        tmp_path, monkeypatch, probe, mine, end):
    runner = _runner(tmp_path, monkeypatch, BAD[end])
    try:
        runner.run(jr.Job(Kind.READ, "dump", "connect\nexit\n", repeat=False))
    except (KeyboardInterrupt, SystemExit):
        pass
    assert len(_files()) == 1
    probe.stopped()
    JLink(monkeypatch)
    probe.watches(monkeypatch)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=mine)[0] == 0
    assert probe.starts and probe.bad == [] and _files() == []


@pytest.mark.parametrize("good", [
    Spawned(WHOLE, returncode=0), Spawned(WHOLE, returncode=1), Spawned("", returncode=0),
    Spawned("could not spawn", returncode=-1, started=False, error="no")])
def test_another_command_with_a_normal_end_leaves_nothing(tmp_path, monkeypatch, probe, good):
    runner = _runner(tmp_path, monkeypatch, good)
    slept = []
    monkeypatch.setattr(jr, "_sleep", slept.append)
    runner.run(jr.Job(Kind.READ, "dump", "connect\nexit\n", repeat=False))
    assert not notes._store().exists() and slept == []


def test_the_fake_probe_sees_a_missing_wait(monkeypatch):
    probe = Probe(monkeypatch)
    probe.starts_one("before")
    probe.stopped()
    for passes, bad in ((0.0, 1), (LEAVES_S - 0.5, 2), (AWAY_S - 0.8, 3), (0.5, 3)):
        probe.passes(passes)
        probe.starts_one("x")
        assert len(probe.bad) == bad



def test_a_command_that_waited_itself_leaves_nothing(tmp_path, monkeypatch, probe):
    runner = _runner(tmp_path, monkeypatch, BAD["time limit"])
    runner.run(jr.Job(Kind.READ, "dump", "connect\nexit\n", repeat=False))
    assert len(_files()) == 1
    runner.run(jr.Job(Kind.READ, "again", "connect\nexit\n", repeat=False))
    assert len(_files()) == 1  # only the one of the second session
    monkeypatch.setattr(jr, "spawn", lambda *_a, **_k: Spawned(WHOLE, returncode=0))
    assert runner.run(jr.Job(Kind.READ, "good", "connect\nexit\n")).ok
    assert _files() == []
