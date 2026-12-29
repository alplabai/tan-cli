# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: during a write, another `tan flash` starts no J-Link at all, not even to list the
probes. Only a run that provably uses another probe goes on. `test_flash_detached.py` has the same with
real programs."""
from __future__ import annotations

import contextlib
import os
import time
from types import SimpleNamespace

import pytest

from tan.commands import jlink_running
from tan.commands import jlink_detached as jd
from tan.commands.flash_old_records import OldRecords, writes_to_another
from tan.core import flash_backup as backup
from tan.core.jlink_probe import HANDSHAKE_PREFIX
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_probe_selection import A, B, C, SHARED, _probes
from tests.commands.test_flash_sector_guard import _codes as _all_codes
from tests.commands.test_flash_sector_guard import (
    C_SERIAL, ON_A, ON_C, JLink, Killed, Says, _flash, _message, _records, _store,
)

#: As on Windows and macOS: tan cannot see the USB devices.
UNLISTED = {"enumerate_probes": lambda: None}
BUSY, RUNS = ["flash.probe-busy"], ["flash.jlink-still-running"]


def _codes(out):
    """Without the warning that tan cannot see the USB devices."""
    return [c for c in _all_codes(out) if c != "flash.probe-unverified"]


@pytest.fixture(autouse=True)
def no_other_j_link(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)


@pytest.fixture
def lists(monkeypatch):
    """`watch(fake)`: from then on, the list has an entry for each list of the probes."""
    seen = []

    def watch():
        real = jlink_double.now()

        def spawn(argv, script, *a, **k):
            if "ShowEmuList" in script:
                seen.append(script)
            return real(argv, script, *a, **k)

        jlink_double.put(monkeypatch, spawn)
        return seen

    return watch


@pytest.fixture
def writing(tmp_path, monkeypatch):
    """A J-Link that writes through the probe C, without its tan."""
    board, _data = _interrupted(tmp_path, monkeypatch)
    runs = [jd.Runs.YES]
    monkeypatch.setattr(jd, "session_runs", lambda _folder: runs[0])
    return board, runs


NAMES = [ON_C, UNLISTED, {**UNLISTED, "probe_serial": C_SERIAL}]


@pytest.mark.parametrize("probe", NAMES, ids=["usb", "unlisted", "serial"])
def test_a_write_whose_tan_has_gone_stops_the_list(tmp_path, monkeypatch, writing, lists, probe):
    fake = JLink(monkeypatch, board=writing[0])
    seen = lists()
    out = _rerun(tmp_path, monkeypatch, None, probe=probe, fake=fake)[1]
    assert _codes(out) == RUNS and seen == [] and fake.kinds == []


@pytest.mark.parametrize("probe", NAMES, ids=["usb", "unlisted", "serial"])
def test_a_tan_that_works_stops_the_list(tmp_path, monkeypatch, lists, probe):
    fake = JLink(monkeypatch)
    seen = lists()
    names = (C_SERIAL, C.usb_path if probe is ON_C else None)
    with backup.probe_lock(_store(), *names):
        out = _flash(tmp_path, monkeypatch, probe_kwargs=probe)
    assert _codes(out) == BUSY and seen == [] and fake.kinds == []


def test_a_tan_that_does_not_know_its_probe_yet_stops_every_other(tmp_path, monkeypatch, lists):
    """It can be before its own list, and then use this very probe."""
    fake = JLink(monkeypatch)
    seen = lists()
    with backup.probe_lock(_store(), None, None):
        out = _flash(tmp_path, monkeypatch, probe_kwargs=NAMES[2])
    assert _codes(out) == BUSY and seen == [] and fake.kinds == []
    assert "without a name for its J-Link probe" in _message(out)


def test_a_run_that_only_looks_at_a_lock_stops_no_other(tmp_path, monkeypatch):
    """Two runs for two boards look at the lock of the runs without a name at the same moment."""
    fake, looks = JLink(monkeypatch), []
    with contextlib.ExitStack() as other:
        assert other.enter_context(backup.probe_lock(_store(), None, None))

        def sleep(seconds):
            looks.append(seconds)
            if len(looks) == 3:
                other.close()

        monkeypatch.setattr(backup, "time", SimpleNamespace(monotonic=time.monotonic, sleep=sleep))
        assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0
    assert len(looks) == 3 and "write" in fake.kinds


def test_a_lock_that_stays_is_looked_at_for_half_a_second(tmp_path):
    store, start = tmp_path / "store", time.monotonic()
    with backup.probe_lock(store, None, None):
        assert backup.other_run_can_be_it(store, C_SERIAL, None)
    assert 0.5 <= time.monotonic() - start < 5
    assert not backup.other_run_can_be_it(store, C_SERIAL, None)


def test_a_run_lets_others_go_on_when_it_knows_its_probe(tmp_path, monkeypatch):
    """Only the list told it. From then on it has the lock of that probe instead."""
    free = []

    def before(_n, _script, _board):
        for names in ((None, None), (C_SERIAL, None)):
            with backup.probe_lock(_store(), *names) as held:
                free.append(held)
        fake.before = None

    fake = JLink(monkeypatch, before=before)
    assert _flash(tmp_path, monkeypatch, probe_kwargs=UNLISTED)[0] == 0
    assert free == [True, False]


@pytest.mark.parametrize("probe", [ON_A, {**UNLISTED, "probe_serial": SHARED}], ids=["usb", "serial"])
def test_another_board_can_be_flashed_during_a_write(tmp_path, monkeypatch, writing, probe):
    """Another serial number is another probe."""
    fake = JLink(monkeypatch, emulators=(SHARED,))
    out = _rerun(tmp_path, monkeypatch, None, probe=probe, fake=fake)[1]
    assert out[0] == 0 and "write" in fake.kinds
    assert _records()[0].jlink_may_run  # the write of the other board keeps its mark


@pytest.mark.parametrize("attached, runs, another", [
    ((A, B), jd.Runs.YES, True),  # both are there now, so that one writes and this one is free
    ((B,), jd.Runs.YES, False),  # perhaps the user has just moved it to another port
    ((), jd.Runs.YES, False),  # tan cannot see them
    ((A, B), jd.Runs.UNKNOWN, False), ((A, B), jd.Runs.NO, False)])
def test_two_probes_with_one_serial_number(tmp_path, monkeypatch, attached, runs, another):
    monkeypatch.setattr(jd, "session_runs", lambda _folder: runs)
    record = backup.Record(
        path=tmp_path, created="", entry="e", probe_serial=A.serial, usb_path=A.usb_path,
        images=(), sectors=(), chip_id=None, state=backup.OPEN, session="folder", jlink_may_run=True)
    on_usb = {(p.usb_path, p.serial.lstrip("0")) for p in attached}
    old = OldRecords(None, "e", tmp_path, B.serial, B.usb_path, None, {}, on_usb)
    assert writes_to_another(record, old.ours, old.attached) is another


@pytest.mark.parametrize("probe", NAMES, ids=["usb", "unlisted", "serial"])
def test_a_probe_that_does_not_answer_after_an_interrupted_flash(
        tmp_path, monkeypatch, writing, probe):
    """The board can hold half a program, and the user must know that before looking for the probe."""
    board, runs = writing
    runs[0] = jd.Runs.NO
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    monkeypatch.setattr("tan.commands.jlink_runner._sleep", lambda _s: None)
    fake = JLink(monkeypatch, board=board, emulators=())
    said = _message(_rerun(tmp_path, monkeypatch, None, probe=probe, fake=fake)[1])
    (record,) = _records()
    assert str(record.path) in said and "keep it switched on" in said and fake.kinds == []
    assert ("with this probe" in said) is (probe is not UNLISTED)
    assert ("An earlier flash on this PC did" in said) is (probe is UNLISTED)


def test_a_probe_that_is_not_on_usb_after_an_interrupted_flash(tmp_path, monkeypatch, writing):
    gone = {"enumerate_probes": lambda: [], "probe_serial": C_SERIAL}
    out = _rerun(tmp_path, monkeypatch, writing[0], probe=gone)[1]
    assert _codes(out) == ["flash.probe-not-found"]
    assert "keep it switched on" in _message(out)


def test_a_missing_probe_without_an_interrupted_flash(tmp_path, monkeypatch):
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={
        "enumerate_probes": lambda: [], "probe_serial": C_SERIAL})
    assert _codes(out) == ["flash.probe-not-found"] and "switched on" not in _message(out)


def test_an_answer_counts_also_when_only_the_list_told_the_probe(tmp_path, monkeypatch):
    """Before the list, tan asks about the J-Link of an earlier flash without a name for its own
    probe; it must not ask again after it."""
    board, _data = _interrupted(tmp_path, monkeypatch, probe=NAMES[2])
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.UNKNOWN)
    monkeypatch.setattr("tan.commands.jlink_runner._sleep", lambda _s: None)
    says = Says("restore")
    JLink(monkeypatch, board=board)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={**UNLISTED, "old_data": says})
    assert out[0] == 0 and [q.kind for q in says.asked].count("jlink") == 1
    assert not any(r.jlink_may_run for r in _records())


def test_a_good_write_is_no_reason_for_the_hint(tmp_path, monkeypatch, writing):
    """Its record is only open because tan could not read the board after it."""
    (record,) = _records()
    backup.set_write_good(record, True)
    out = _rerun(tmp_path, monkeypatch, writing[0], probe={
        "enumerate_probes": lambda: [], "probe_serial": C_SERIAL})[1]
    assert _codes(out) == ["flash.probe-not-found"] and "switched on" not in _message(out)


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_the_hint_of_a_raw_write(tmp_path, monkeypatch, writing):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    out = raw._run(tmp_path, raw._specs(paths), probe_usb_path=None, probe_serial=C_SERIAL,
                   enumerate_probes=lambda: [])
    said = out[1]["entries"][0]["message"]
    assert out[0] == 1 and str(_records()[0].path) in said and "keep it switched on" in said


def _only(monkeypatch, probe):
    """A wrapper shows J-Link only this probe, and says so."""
    fake = JLink(monkeypatch, emulators=(SHARED,))
    real = jlink_double.now()

    def spawn(argv, script, *a, **k):
        out = real(argv, script, *a, **k)
        if "ShowEmuList" in script:
            out.stdout = f"{HANDSHAKE_PREFIX}{probe.usb_path}\n{out.stdout}"
        return out

    jlink_double.put(monkeypatch, spawn)
    return fake


@pytest.mark.parametrize("attached, ok", [((A, B), True), ((B,), False)])
def test_the_other_probe_with_the_same_serial_number_can_be_used_during_a_write(
        tmp_path, monkeypatch, attached, ok):
    fake = _only(monkeypatch, A)

    def before(_n, script, _board):
        if "loadbin" in script:
            raise Killed

    fake.before = before
    with pytest.raises(Killed):
        _flash(tmp_path, monkeypatch, probe_kwargs={**_probes(A, B), "probe_usb_path": A.usb_path})
    monkeypatch.setattr(jd, "session_runs", lambda _folder: jd.Runs.YES)
    fake = _only(monkeypatch, B)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={
        **_probes(*attached), "probe_usb_path": B.usb_path})
    assert (_codes(out), "write" in fake.kinds) == (([], True) if ok else (RUNS, False)), out
    assert _records()[0].jlink_may_run


def test_the_note_about_an_earlier_write_has_no_usb_path(tmp_path, monkeypatch, writing):
    """Two probes with one serial number: the record of the one can be cleared by a run with the
    other, and the next run with either must wait."""
    writing[1][0] = jd.Runs.NO
    names = []
    monkeypatch.setattr("tan.commands.jlink_notes.left_early", lambda n, *_a: names.append(n))
    _rerun(tmp_path, monkeypatch, writing[0], "restore")
    assert names == [(C_SERIAL, None)]


def test_that_note_has_the_last_path_as_a_hint(tmp_path, monkeypatch, writing):
    """tan-cli#1745: so tan does not take another probe with this serial number for it."""
    writing[1][0] = jd.Runs.NO
    paths, path = [], _records()[0].usb_path
    monkeypatch.setattr("tan.commands.jlink_notes.left_early", lambda _names, last: paths.append(last))
    _rerun(tmp_path, monkeypatch, writing[0], "restore")
    assert paths == [path] and path
