# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: what a stopped or crashed J-Link leaves for the next session. The probe can
restart some seconds after it, and a J-Link whose tan was killed goes on."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd
from tan.commands import jlink_notes as notes
from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_runner, jlink_running
from tan.core import jlink_session as js

GOOD = "J-Link>exit\nScript processing completed.\n"
READS, WRITES_TOO = "connect\nexit\n", "connect\n loadbin x.bin, 0x0\nexit\n"
CRASH = 139
sees_all = pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")


def _guard(serial="1", seen=None, snapshot=()):
    return SimpleNamespace(
        serial_seen=seen, snapshot=snapshot,
        selection=SimpleNamespace(serial=serial, usb_path="3-4.1"))


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Each wait for the probe; its answer is `waits.stable`."""
    class Waits(list):
        stable = True

    seen = Waits()
    monkeypatch.setattr(
        jlink_runner, "wait_until_stable", lambda guard: seen.append(guard) or seen.stable)
    monkeypatch.setattr(notes, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    return seen


def _files():
    return sorted(notes._store().glob("*.json")) if notes._store().exists() else []


def _session(guard, *, script=READS, **outcome):
    given = {"success": True, "stdout": GOOD, "returncode": 0, **outcome}
    return notes.noted(guard, script, lambda _marker: flash_cmd._Outcome(**given))


def _change(**values):
    (path,) = _files()
    path.write_text(json.dumps({**json.loads(path.read_text()), **values}))


# ── what leaves a note ──────────────────────────────────────────────────────


@pytest.mark.parametrize("outcome, left", [
    ({}, False), ({"success": False, "returncode": 1}, False),
    ({"success": False, "returncode": -1, "started": False}, False),
    ({"returncode": CRASH}, True), ({"returncode": -11}, True),
    ({"timed_out": True, "returncode": -1}, True), ({"stdout": "J-Link>connect\n"}, True)])
def test_only_a_session_with_a_normal_end_leaves_nothing(waits, outcome, left):
    _session(_guard(), **outcome)
    assert len(_files()) == left
    assert notes.rest(_guard()) and len(waits) == left
    assert _files() == [] and notes.rest(_guard()) and len(waits) == left  # one wait is enough


def test_the_note_is_there_while_the_session_runs():
    def start(marker):
        (path,) = _files()
        assert marker == {pt.MARKER: path.stem} and not notes._read(path).ended
        return flash_cmd._Outcome(True, GOOD, "", 0)

    notes.noted(_guard(), READS, start)
    assert _files() == []


def test_ctrl_c_leaves_the_time_of_the_stop(waits, monkeypatch):
    def start(_marker):
        monkeypatch.setattr(notes.time, "time", lambda: 5000.0)
        raise KeyboardInterrupt

    monkeypatch.setattr(notes.time, "time", lambda: 1000.0)
    with pytest.raises(KeyboardInterrupt):
        notes.noted(_guard(), READS, start)
    (note,) = notes._of(_guard())
    assert note.at == 5000.0 and note.ended
    assert notes.rest(_guard()) and len(waits) == 1


@pytest.mark.parametrize("age, wait", [
    (0, True), (notes.FRESH_S - 5, True), (notes.FRESH_S + 5, False), (-60, False)])
def test_an_old_note_and_one_from_the_future_count_for_nothing(waits, capsys, age, wait):
    notes.left_early(_guard())
    _change(at=time.time() - age)
    assert notes.rest(_guard()) and bool(waits) is wait and _files() == []
    said = capsys.readouterr().err
    assert said.count("tan waits a few seconds until the probe is stable.") == wait
    assert len(said.splitlines()) == wait


@pytest.mark.parametrize("ours, theirs, wait", [
    ("1", "1", True), ("1", "0001", True), (None, "1", True), ("1", None, True),
    ("1", "2", False)])
def test_only_another_serial_number_is_another_probe(waits, ours, theirs, wait):
    notes.left_early(_guard(theirs))
    assert notes.rest(_guard(ours)) and bool(waits) is wait
    assert bool(_files()) is not wait


def test_the_serial_that_the_listing_showed_counts():
    notes.left_early(_guard(None, seen="7"))
    assert [n.serial for n in notes._of(_guard("7"))] == ["7"] and notes._of(_guard("8")) == []


def test_a_probe_that_does_not_come_back_keeps_the_note(waits):
    notes.left_early(_guard())
    waits.stable = False
    assert notes.rest(_guard()) is False and len(_files()) == 1


def test_a_note_that_cannot_be_written_or_read_stops_nothing(monkeypatch, tmp_path, capsys):
    notes.left_early(_guard())
    _files()[0].write_text("{")
    assert notes.rest(_guard()) and notes.still_run(_guard(), None) is None
    (tmp_path / "file").touch()
    for store in (tmp_path / "file" / "x", None):
        monkeypatch.setattr(notes, "_store", lambda store=store: store)
        assert _session(_guard()).success
        assert _session(_guard(), returncode=CRASH).returncode == CRASH
        assert notes.rest(_guard())
    assert capsys.readouterr().err == ""


# ── a J-Link that goes on after its tan ─────────────────────────────────────


def _left_open(script=READS):
    """tan was killed during a session: `noted` never came to its end."""
    path = []

    def start(_marker):
        path.extend((p, p.read_bytes()) for p in _files())
        return flash_cmd._Outcome(True, GOOD, "", 0)

    notes.noted(_guard(), script, start)
    path[0][0].write_bytes(path[0][1])


@sees_all
@pytest.mark.parametrize("script, says", [
    (READS, "It only reads, so you may end it yourself"),
    (WRITES_TOO, "It may be writing, so do not end it.")])
def test_a_j_link_that_still_runs_is_found_by_its_marker(script, says):
    _left_open(script)
    (note,) = notes._of(_guard())
    proc = subprocess.Popen(
        [sys.executable, "-c", "print(flush=True); input()"], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, env={pt.MARKER: note.run_id})
    try:
        proc.stdout.readline()
        text = notes.still_run(_guard(), None)
        assert f"PID {proc.pid} (python" in text and says in text
        assert notes.still_run(_guard("2"), None) is None
    finally:
        proc.communicate(b"\n")
    assert notes.still_run(_guard(), None) is None


def test_tan_waits_a_moment_for_its_end(monkeypatch, capsys):
    _left_open()
    monkeypatch.setattr(pt.sys, "platform", "linux")
    left = [[4], [4], []]
    monkeypatch.setattr(pt, "marked_pids", lambda _run: left.pop(0))
    assert notes.still_run(_guard(), None) is None and left == []
    assert capsys.readouterr().err.count("The J-Link of an earlier tan still runs: PID 4") == 1


@pytest.mark.parametrize("ended, listed, refused", [
    (False, True, True), (False, False, False), (False, None, False),
    (True, True, False)])  # tan stopped that one itself, so this is another J-Link
def test_without_markers_the_list_of_programs_decides(monkeypatch, ended, listed, refused):
    """`None`: a wrapper on another PC, or no list. Then tan goes on: see `jlink_notes`."""
    if ended:
        notes.left_early(_guard())
    else:
        _left_open()
    monkeypatch.setattr(notes.sys, "platform", "win32")
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: listed)
    assert (notes.still_run(_guard(), "x") is not None) is refused


# ── the wait itself, shared with `jlink_runner` ─────────────────────────────


REAL_WAIT = jlink_runner.wait_until_stable


@pytest.mark.parametrize("there, result, looks", [
    ([True] * 99, True, js.STABLE_POLLS),
    ([True] * 5 + [False] * 4 + [True] * 99, True, 9 + js.STABLE_POLLS),
    ([False] * 99, False, js.RECOVERY_POLLS)])
def test_the_probe_must_stay_on_usb(monkeypatch, there, result, looks):
    seen, slept = iter(there), []
    count = []
    monkeypatch.setattr(jlink_runner, "_sleep", slept.append)
    monkeypatch.setattr(jlink_runner, "_usb_change", lambda _g: (
        count.append(1) or (None if next(seen) else "away")))
    assert REAL_WAIT(_guard(snapshot={("3-4.1", "1")})) is result and len(count) == looks


@pytest.mark.parametrize("guard", [None, _guard()])
def test_without_a_view_of_usb_the_wait_has_a_fixed_length(monkeypatch, guard):
    slept = []
    monkeypatch.setattr(jlink_runner, "_sleep", slept.append)
    assert REAL_WAIT(guard) is True and slept == [js.BLIND_WAIT_S]
