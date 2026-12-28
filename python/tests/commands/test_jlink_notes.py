# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: what a stopped or crashed J-Link leaves for the next session. The probe can
restart some seconds after it, and a J-Link whose tan was killed goes on."""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import subprocess
import sys
import time
import uuid
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_jlink
from tan.commands import jlink_notes as notes
from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_program, jlink_runner, jlink_running
from tan.core import jlink_session as js

GOOD = "J-Link>exit\nScript processing completed.\n"
READS, WRITES_TOO = "connect\nexit\n", "connect\n loadbin x.bin, 0x0\nexit\n"
CRASH = 139
sees_all = pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")


def _guard(serial="1", seen=None, snapshot=(), path="3-4.1"):
    return SimpleNamespace(
        serial_seen=seen, snapshot=snapshot,
        selection=SimpleNamespace(serial=serial, usb_path=path))


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """The seconds since the stop, for each wait for the probe; its answer is `waits.stable`."""
    class Waits(list):
        stable = True

    seen = Waits()
    monkeypatch.setattr(
        jlink_runner, "wait_until_stable",
        lambda guard, since: seen.append(since) or seen.stable)
    monkeypatch.setattr(notes, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    return seen


def _names(*a, **k):
    return notes.probe_names(_guard(*a, **k))


def _files():
    return sorted(notes._store().glob("*.json")) if notes._store().exists() else []


def _session(guard, **outcome):
    given = {"success": True, "stdout": GOOD, "returncode": 0, **outcome}
    return notes.noted(guard, lambda _marker, _started: flash_cmd._Outcome(**given))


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
    def start(marker, _started):
        (path,) = _files()
        assert marker == {pt.MARKER: path.stem} and not notes._read(path).ended
        return flash_cmd._Outcome(True, GOOD, "", 0)

    notes.noted(_guard(), start)
    assert _files() == []


@pytest.mark.parametrize("platform, direct, ended", [
    ("linux", True, True), ("linux", False, False), ("darwin", True, True), ("darwin", False, False)])
@pytest.mark.parametrize("how", ["ctrl-c", "time limit"])
def test_a_stop_leaves_its_time(waits, monkeypatch, platform, direct, ended, how):
    """Behind a script, tan stops only the script, so J-Link can still run."""
    def start(_marker, started):
        started(5)
        monkeypatch.setattr(notes.time, "time", lambda: 5000.0)
        if how == "ctrl-c":
            raise KeyboardInterrupt
        return flash_cmd._Outcome(False, "", "", timed_out=True)

    monkeypatch.setattr(notes.sys, "platform", platform)
    monkeypatch.setattr(pt, "marked_pids", lambda _run: [])
    monkeypatch.setattr(notes.jlink_program, "started_at", lambda _pid: "monday")
    monkeypatch.setattr(notes, "is_jlink_itself", lambda _exe: direct)
    monkeypatch.setattr(notes.time, "time", lambda: 1000.0)
    with contextlib.suppress(KeyboardInterrupt):
        notes.noted(_guard(), start, "x")
    monkeypatch.setattr(notes.jlink_program, "started_at", lambda _pid: None)
    (note,) = notes._all()
    assert (note.at, note.since, note.ended) == (5000.0, 1000.0, ended)
    assert notes.rest(_guard()) and len(waits) == 1


@pytest.mark.parametrize("age, wait", [
    (0, True), (notes.FRESH_S - 5, True), (notes.FRESH_S + 5, False), (-60, True)])
def test_only_an_old_stop_counts_for_nothing(waits, capsys, age, wait):
    notes.left_early(_names())
    _change(at=time.time() - age)  # -60: the clock was changed
    assert notes.rest(_guard()) and bool(waits) is wait and _files() == []
    said = capsys.readouterr().err
    assert said.count("tan waits a few seconds until the probe is stable.") == wait
    assert len(said.splitlines()) == wait


@pytest.mark.parametrize("ours, theirs, wait", [
    ("1", "1", True), ("1", "0001", True), (None, "1", True), ("1", None, True),
    ("1", "2", False)])
def test_only_another_serial_number_is_another_probe(waits, ours, theirs, wait):
    notes.left_early(_names(theirs))
    assert notes.rest(_guard(ours)) and bool(waits) is wait
    assert bool(_files()) is not wait


def test_the_serial_that_the_listing_showed_counts():
    notes.left_early(_names(None, seen="7"))
    assert [n.serial for n in notes._of(_names("7"))] == ["7"] and notes._of(_names("8")) == []


def test_a_probe_that_does_not_come_back_keeps_the_note(waits):
    notes.left_early(_names())
    waits.stable = False
    assert notes.rest(_guard()) is False and len(_files()) == 1


@pytest.mark.parametrize("text", [
    "{", "[]", "3", '{"runId": "x"}', "[" * 200_000, "HUGE", "\0"], ids=lambda t: t[:4])
def test_a_note_that_cannot_be_read_goes_and_stops_nothing(waits, text):
    notes.left_early(_names())
    if text == "HUGE":
        text = json.dumps({**json.loads(_files()[0].read_text()), "at": 7}).replace(
            ": 7", f": 1{'0' * 400}")
    _files()[0].write_text(text)
    assert notes.still_run(_guard(), None) is None and notes.rest(_guard())
    assert _files() == [] and waits == []


def test_a_note_that_cannot_be_written_is_said_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(notes, "_told", False)
    (tmp_path / "file").touch()
    for store in (tmp_path / "file" / "x", None):
        monkeypatch.setattr(notes, "_store", lambda store=store: store)
        assert _session(_guard()).success
        assert _session(_guard(), returncode=CRASH).returncode == CRASH
        assert notes.rest(_guard())
    (line,) = capsys.readouterr().err.splitlines()
    assert line.startswith("tan cannot write to ") and "wait 10 seconds" in line


@pytest.mark.parametrize("ours, theirs, mine", [
    ("3-4.1", "3-4.2", False), ("3-4.1", "3-4.1", True), (None, "3-4.2", True),
    ("3-4.1", None, True)])
def test_two_probes_with_one_serial_number(waits, ours, theirs, mine):
    notes.left_early(_names(path=theirs))
    assert notes.rest(_guard(path=ours)) and bool(waits) is mine
    assert bool(_files()) is not mine  # the note of another probe stays


def test_old_notes_do_not_pile_up_and_the_others_stay():
    notes.left_early(_names("7"))
    _change(at=time.time() - notes.FRESH_S - 5)
    _left_open("8")
    notes.left_early(_names("9"))
    assert sorted(n.serial for n in notes._all()) == ["8", "9"]


# ── a J-Link that goes on after its tan ─────────────────────────────────────


def _left_open(serial="1", script=READS, **values):
    """tan was killed during a session: `noted` never came to its end. `values`: of the note."""
    notes._write(dataclasses.replace(
        notes._new(uuid.uuid4().hex, _names(serial), False, not notes.WRITES.search(script)),
        **values))


@sees_all
@pytest.mark.parametrize("script, says", [
    (READS, "It may still use the probe."),
    (WRITES_TOO, "It may be writing, so do not end it.")])
def test_a_j_link_that_still_runs_is_found_by_its_marker(script, says):
    _left_open(script=script)
    (note,) = notes._of(_names())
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
    assert capsys.readouterr().err.count("The J-Link of an earlier session still runs: PID 4") == 1


@pytest.fixture
def no_markers(monkeypatch):
    """As on macOS and Windows; `listed` is what the list of the programs says."""
    listed = [False]
    monkeypatch.setattr(notes.sys, "platform", "darwin")
    monkeypatch.setattr(notes.pt, "named", lambda pids: [f"PID {p}" for p in pids])
    monkeypatch.setattr(notes.jlink_program, "started_at", {5: "monday"}.get)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: listed[0])
    return listed


@pytest.mark.parametrize("ended, listed, refused", [
    (False, True, True), (False, False, False), (False, None, False),
    (True, True, False)])  # tan stopped that one itself, so this is another J-Link
def test_without_markers_the_list_of_programs_decides(no_markers, ended, listed, refused):
    """`None`: a wrapper on another PC, or no list. Then tan goes on: see `jlink_notes`."""
    _left_open(ended=ended)
    no_markers[0] = listed
    text = notes.still_run(_guard(), "x")
    assert (text is not None) is refused
    if refused:  # it can be the write of another board
        assert "only reads" not in text and "you may end" not in text
        assert "Do not end it, because it may be writing to a board" in text


@pytest.mark.parametrize("age, refused", [
    (0, True), (notes.REFUSES_S - 30, True), (notes.REFUSES_S + 5, False), (30 * 86400, False),
    (-600, False)])
def test_a_j_link_without_a_tie_refuses_only_for_a_while(no_markers, waits, age, refused):
    """Else a J-Link of other work, or a clock that was changed, would refuse for ever."""
    no_markers[0] = True
    began = time.time() - age
    _left_open(at=began, since=began)
    text = notes.still_run(_guard(), None)
    assert (text is not None) is refused
    if refused:
        minutes = int(text.partition("or in ")[2].split()[0])
        assert minutes == -(-(notes.REFUSES_S - age) // 60) or age == 0 and minutes == 16
    assert notes.rest(_guard()) and waits == [0.0]
    assert bool(_files()) is refused  # that J-Link may be the one of the note
    assert notes.rest(_guard()) and len(waits) == 1  # and this tan has waited


@pytest.mark.parametrize("pid, start, direct, refused", [
    (5, "monday", False, "It only reads, so wait for its end or end it yourself"),
    (5, "sunday", True, None), (6, "monday", True, None),  # it has ended
    (6, "monday", False, "Do not end it")])  # only the wrapper has
def test_the_number_and_the_start_time_tie_a_program(no_markers, pid, start, direct, refused):
    no_markers[0] = True
    old = time.time() - 30
    _left_open(pid=pid, start=start, direct=direct, at=old)
    text = notes.still_run(_guard(), None)
    assert refused in text if refused else text is None
    assert not refused or ("PID 5" in text) is (pid == 5)
    (note,) = notes._all()
    assert (note.at > old + 20) is (pid == 5 and start == "monday")


def test_a_program_that_was_seen_running_makes_the_next_flash_wait(no_markers, waits):
    """tan noted its end, but it still ran, and the user ends it much later."""
    old = time.time() - 5 * notes.FRESH_S
    _left_open(pid=5, start="monday", ended=True, at=old, since=old)
    assert notes.rest(_guard()) and waits == [] and len(_files()) == 1  # not while it runs
    assert "PID 5" in notes.still_run(_guard(), None)
    notes.jlink_program.started_at = {}.get
    assert notes.still_run(_guard(), None) is None
    assert notes.rest(_guard()) and waits == [0.0]


def test_the_note_has_the_program(monkeypatch, tmp_path):
    seen, noted = [], tmp_path / "noted"
    # It runs until tan has noted it: tan cannot read the start time of a program that has ended.
    code = ("import os, sys, time\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.01)\n"
            "print('J-Link>exit\\nScript processing completed.')")

    def start(marker, started):
        done = flash_jlink.start(
            ["python", "-c", code, str(noted)], READS, 30, sys.executable, extra_env=marker,
            started=lambda pid: (started(pid), noted.touch()))
        seen.extend(notes._all())
        return done

    monkeypatch.setattr(notes, "is_jlink_itself", lambda exe: exe == "x")
    assert notes.noted(_guard(), start, "x").success and _files() == []
    (note,) = seen
    assert note.pid and note.start and note.direct
    assert jlink_program.started_at(note.pid) is None  # it has ended


# ── a read session that tan must not stop ───────────────────────────────────


def _apart(monkeypatch, runs):
    """Its note, as after the end of its tan. `runs`: what its folder shows."""
    monkeypatch.setattr(notes.jd, "session_runs", lambda _folder: runs)
    monkeypatch.setattr(notes.jd, "programs", lambda _folder: ["PID 7 (JLinkExe)"])
    ticket = notes.jd.open_session(notes.reads_folder(), READS)
    ticket.close()
    return notes.apart(_guard(), ticket), ticket.folder


def _outcome(**values):
    return SimpleNamespace(**{
        "stdout": GOOD, "stderr": "", "returncode": 0, "started": True, "timed_out": False,
        "ended": True, **values})


@pytest.mark.parametrize("values, folder, note", [
    ({}, False, None), ({"returncode": CRASH, "stdout": ""}, False, True),
    ({"ended": False, "timed_out": True}, True, False)])
def test_only_a_proven_end_removes_its_files(monkeypatch, values, folder, note):
    """`note`: whether the one that stays says that J-Link has ended."""
    made, path = _apart(monkeypatch, notes.jd.Runs.YES)
    notes.apart_ended(made, _outcome(**values))
    assert path.is_dir() is folder
    assert [n.ended for n in notes._all()] == ([] if note is None else [note])


def test_it_is_called_a_read_and_nobody_may_end_it(monkeypatch, waits):
    made, path = _apart(monkeypatch, notes.jd.Runs.YES)
    said = notes.still_run(_guard(), None)
    assert "PID 7 (JLinkExe)" in said and "It only reads, but the write before it" in said
    assert "do not end it" in said and "end it yourself, then" not in said
    assert str(path / "stdout.log") in said
    # `--jlink-ended` does not hide it, however old it is.
    (note,) = notes._all()
    assert notes.set_ended(note, None) == said and not notes._all()[0].ended
    _change(at=1.0, since=1.0)
    assert notes.still_run(_guard(), None) is not None and notes.rest(_guard()) and path.is_dir()
    monkeypatch.setattr(notes.jd, "session_runs", lambda _folder: notes.jd.Runs.NO)
    assert notes.still_run(_guard(), None) is None and notes.rest(_guard())
    assert _files() == [] and not path.exists()


def test_when_nobody_can_tell_the_user_can_say_that_it_has_ended(monkeypatch, waits):
    made, path = _apart(monkeypatch, notes.jd.Runs.UNKNOWN)
    monkeypatch.setattr(pt.sys, "platform", "darwin")
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: True)
    assert "--jlink-ended" in notes.still_run(_guard(), None)
    (note,) = notes._all()
    assert notes.of_id(notes.lease_messages.ended_id(note.run_id)) == note  # a session, not a write
    assert notes.set_ended(note, None) is None and notes.still_run(_guard(), None) is None
    assert notes.rest(_guard()) and _files() == [] and not path.exists()


@pytest.mark.parametrize("age", [0.0, 30 * 86400.0])
def test_a_read_without_a_proven_end_is_a_refusal_at_any_age(no_markers, monkeypatch, waits, age):
    """Its wrapper has ended, for example ssh with 255, and no J-Link runs on this PC: it can still read
    on the PC with the probe."""
    made, path = _apart(monkeypatch, notes.jd.Runs.UNKNOWN)
    notes.apart_ended(made, _outcome(ended=False, returncode=255, stdout=""))
    _change(at=time.time() - age, since=time.time() - age)
    said = notes.still_run(_guard(), None)
    assert "tan cannot see whether the J-Link of an earlier session has ended" in said
    assert "It only reads" in said and "keep the board switched on" in said and str(path) in said
    (note,) = notes._all()
    wanted = notes.lease_messages.ended_id(note.run_id)
    assert f"--jlink-ended {wanted}`" in said
    assert notes.rest(_guard()) and notes._all() and path.is_dir()  # it stays until somebody knows
    assert notes.still_run(_guard(serial="2", path="3-4.2"), None) is None  # another probe
    assert notes.set_ended(notes.of_id(wanted), None) is None
    assert notes.still_run(_guard(), None) is None
    assert notes.rest(_guard()) and _files() == [] and not path.exists()


def test_a_read_with_a_proven_end_asks_nothing(monkeypatch):
    made, path = _apart(monkeypatch, notes.jd.Runs.NO)
    assert notes.still_run(_guard(), None) is None  # its tan was killed, but the session shows the end
    assert notes.rest(_guard()) and _files() == [] and not path.exists()


def test_a_note_never_removes_another_folder(tmp_path):
    other = tmp_path / "work"
    other.mkdir()
    _left_open(session=str(other), ended=True)
    assert notes.rest(_guard()) and _files() == [] and other.is_dir()


def test_the_start_time_names_one_program():
    proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        first = jlink_program.started_at(proc.pid)
        assert first and jlink_program.started_at(proc.pid) == first
        assert jlink_program.started_at(os.getpid()) not in (None, first)
    finally:
        proc.communicate(b"\n")
    assert jlink_program.started_at(proc.pid) is None


# ── the wait itself, shared with `jlink_runner` ─────────────────────────────


REAL_WAIT = jlink_runner.wait_until_stable


LOST = SimpleNamespace(outcome=js.Outcome.PROBE_LOST)
#: The looks until `SETTLED_S` after the stop, the first one at once.
SETTLED = round(js.SETTLED_S / js.RECOVERY_POLL_S) + 1


@pytest.mark.parametrize("there, since, result, looks", [
    ([None] * 99, 0.0, True, SETTLED), ([None] * 99, 2.0, True, SETTLED - 8),
    ([None] * 99, 100.0, True, js.STABLE_POLLS),
    # It was seen to leave and to come back.
    ([None] * 5 + [LOST] * 4 + [None] * 99, 0.0, True, 9 + js.STABLE_POLLS),
    # It leaves later than measured, just before the end of the wait.
    ([None] * (SETTLED - 1) + [LOST] * 2 + [None] * 99, 0.0, True, SETTLED + 1 + js.STABLE_POLLS),
    # The list of the USB devices cannot be read: that is not leaving.
    ([SimpleNamespace(outcome=js.Outcome.FAILED)] + [None] * 99, 0.0, True, SETTLED),
    ([LOST] * 99, 0.0, False, js.RECOVERY_POLLS)])
def test_the_probe_must_stay_on_usb(monkeypatch, there, since, result, looks):
    seen, count = iter(there), []
    monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_runner, "_usb_change", lambda _g: count.append(1) or next(seen))
    assert REAL_WAIT(_guard(snapshot={("3-4.1", "1")}), since) is result and len(count) == looks


@pytest.mark.parametrize("guard", [None, _guard()])
def test_without_a_view_of_usb_the_wait_has_a_fixed_length(monkeypatch, guard):
    slept = []
    monkeypatch.setattr(jlink_runner, "_sleep", slept.append)
    assert REAL_WAIT(guard) is True and slept == [js.BLIND_WAIT_S]


def test_the_rest_of_a_stopped_write_goes_later(waits):
    notes.left_early(_names())
    folder = _files()[0].parent
    old, new = folder / "old.tan-tmp", folder / "new.tan-tmp"
    old.touch(), new.touch()
    os.utime(old, (1000.0, 1000.0))
    assert notes.rest(_guard()) and [p.name for p in folder.iterdir()] == ["new.tan-tmp"]


@pytest.mark.parametrize("name, pid, may", [
    ("PID 7 (JLinkExe)", 5, True), ("PID 5 (bash)", 5, True), ("PID 7 (ssh)", 5, False),
    ("PID 7", 5, False), ("PID 55 (ssh)", 5, False)])
def test_only_j_link_and_the_program_that_tan_started_may_be_ended(monkeypatch, name, pid, may):
    """A shared ssh connection of a wrapper has the marker too, and other work can use it."""
    _left_open(pid=pid, start="monday")
    monkeypatch.setattr(notes, "_runs", lambda *_a: (notes.Runs.YES, [name]))
    text = notes.still_run(_guard(), None)
    assert name in text and ("end it yourself" in text) is may


@pytest.mark.parametrize("direct, stdout, ended", [
    (False, "J-Link>connect\n", False), (True, "J-Link>connect\n", True), (False, GOOD, True)])
def test_a_script_that_ends_without_the_last_line_proves_no_end(
        waits, monkeypatch, direct, stdout, ended):
    """An ssh connection that broke: J-Link can go on at the other end."""
    monkeypatch.setattr(notes.jlink_program, "started_at", lambda _pid: "monday")
    monkeypatch.setattr(notes, "is_jlink_itself", lambda _exe: direct)

    def start(_marker, started):
        started(5)
        return flash_cmd._Outcome(False, stdout, "", 137)

    notes.noted(_guard(), start, "x")
    (note,) = notes._all()
    assert note.ended is ended
