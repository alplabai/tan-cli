# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: no session of `tan flash` starts before the probe is back after a J-Link that did
not end cleanly. `fake_probe.Probe` leaves USB some seconds after such an end, and has the list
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
from tests.commands.fake_probe import AWAY_S, LEAVES_S, SERIAL, TIMES, Probe
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_read_session import OPENING
from tests.commands.test_flash_sector_guard import JLink, _change_before, _codes, _flash, _records
from tests.commands.test_flash_write_session import WHOLE, _ran

MINE = {"probe_serial": SERIAL}
CUT = "SEGGER J-Link Commander V9.99\nJ-Link>connect\n"


@pytest.fixture(params=[(see, when) for see in ("usb", "blind") for when in TIMES], ids=" ".join)
def probe(monkeypatch, request):
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    see, when = request.param
    return Probe(monkeypatch, visible=see == "usb", times=TIMES[when])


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
    "lost wrapper": Spawned(CUT, returncode=255),
    "Task Manager": Spawned(CUT, returncode=1), "no last line": Spawned(CUT, returncode=0)}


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


@pytest.fixture
def stays(monkeypatch, probe):
    """The first read session crashes, and a program that it started stays: `for_s[0]` seconds, or
    for ever. As on Linux: the marker shows it."""
    for_s, crash = [None], []

    def marked(run_id):
        if not crash or run_id != crash[0][0]:
            return []
        return [4] if for_s[0] is None or probe.now - crash[0][1] < for_s[0] else []

    def after(_n, script, _board, _text):
        if not crash:
            (path,) = [p for p in _files() if not notes._read(p).ended]
            crash.append((path.stem, probe.now))
            probe.stopped()
            fake.stop_at = None
            return OPENING  # before the board, so tan runs the session again
        return None

    monkeypatch.setattr(notes.sys, "platform", "linux")
    monkeypatch.setattr(notes.pt, "marked_pids", marked)
    monkeypatch.setattr(notes.pt, "named", lambda pids: [f"PID {p} (ssh)" for p in pids])
    fake = JLink(monkeypatch, after=after)
    real = fake.board.run
    monkeypatch.setattr(fake.board, "run", lambda script, **k: (
        real(script, **k) if crash else (real(script, **k)[0], 139)))
    probe.watches(monkeypatch)
    return fake, for_s


def test_a_crash_with_a_program_that_stays(tmp_path, monkeypatch, probe, mine, stays):
    """The probe restarts all the same, and that program can still use it: no write starts."""
    fake, _for_s = stays
    out = _flash(tmp_path, monkeypatch, probe_kwargs=mine)
    assert out[0] == 1 and "flash.jlink-still-running" in [i.code for i in out[2]], out
    said = out[1]["entries"][0]["message"]
    assert "PID 4 (ssh)" in said and "end it yourself" not in said and "wrote nothing" in said
    assert "If no other work needs it, you may end it." in said
    assert probe.bad == [] and "write" not in fake.kinds and len(_files()) == 1


def test_a_crash_with_a_program_that_ends_a_little_later(tmp_path, monkeypatch, probe, mine, stays):
    fake, for_s = stays
    for_s[0] = 15.0
    assert _flash(tmp_path, monkeypatch, probe_kwargs=mine)[0] == 0
    assert probe.bad == [] and "write" in fake.kinds and _files() == []


def test_a_probe_that_is_gone_before_the_second_read(tmp_path, monkeypatch):
    """The first write session stopped at its check of the old data. Only J-Link says that it wrote nothing,
    and tan could not read the board again."""
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    Probe(monkeypatch)
    fake = JLink(monkeypatch, before=_change_before(1), emulators=(SERIAL,),
                 after=lambda n, *_a: setattr(fake, "emulators", ("000999000077",)) if n == 1 else None)
    out = _flash(tmp_path, monkeypatch, probe_kwargs=MINE)
    assert out[0] == 1 and fake.kinds == ["read", "write"] and [r.state for r in _records()] == ["open"]
    entry = out[1]["entries"][0]
    assert _codes(out)[0] == "flash.probe-verify-failed" and out[2][0].message == entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "unknown"
    for part in ("but J-Link does not find it", "The board may hold an incomplete program.",
                 "Keep the board switched on and run the same command again.", str(_records()[0].path)):
        assert part in entry["message"], entry["message"]
    assert ".." not in entry["message"].replace("/../", "")
