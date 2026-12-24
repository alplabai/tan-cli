# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: `tan flash --raw` takes the lock of the probe and respects the mark "J-Link may
still run". The harness is that of `test_flash_raw.py`."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tan.commands import jlink_running
from tan.commands.flash_options import OldDataAnswer
from tan.core import flash_backup as backup
from tan.core.old_data_question import not_seen
from tan.core.sector_pad import Region
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED, NOT_HALTED, STOPPED_AT_HALT
from tests.commands.test_flash_raw import (
    SECTOR, SERIAL, SLOT0, USB, FakeJlink, _codes, _run, _setup, _specs,
)
from tests.commands.test_flash_sector_guard import Says

pytestmark = pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _store():
    return backup.default_store(os.environ)


def _records():
    return backup.read_store(_store())[0]


def _start(tmp_path, monkeypatch, **kw):
    blobs, paths = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, **kw)
    jl.blobs = blobs
    return jl, _specs(paths)


def _marked(wrapper):
    return backup.save_record(
        _store(), "m55_he", [(Region("raw", SLOT0, SECTOR), b"\1" * SECTOR)], {},
        probe_serial=SERIAL, usb_path=USB, wrapper=wrapper)


def test_a_good_write_leaves_a_closed_record_without_data(tmp_path, monkeypatch):
    jl, specs = _start(tmp_path, monkeypatch)
    seen = []
    real = jl._spawn

    def spawn(argv, script, *a, **k):
        if "loadbin" in script:
            seen.extend(_records())
        return real(argv, script, *a, **k)

    monkeypatch.setattr("tan.commands.flash_cmd._spawn_jlink", spawn)
    rc, data, issues, _l, _s = _run(tmp_path, specs)
    assert rc == 0 and "flash.sector-size-unmeasured" not in _codes(issues)
    assert [(r.jlink_may_run, r.wrapper, r.sectors) for r in seen] == [(True, True, ())]
    (record,) = _records()
    assert (record.state, record.jlink_may_run) == ("done", False)
    assert data["entries"][0]["jlink"]["backup"]["path"] == str(record.path)


def test_a_good_write_names_the_folder_of_an_interrupted_flash(tmp_path, monkeypatch):
    """`--raw` closes it like every other good write, and never saw its data."""
    old = backup.set_jlink_may_run(backup.save_record(
        _store(), "m55_he", [(Region("app", SLOT0, 16), b"\1" * 16)], {SLOT0: b"\x33" * SECTOR},
        probe_serial=SERIAL, usb_path=USB, wrapper=False), False)
    _jl, specs = _start(tmp_path, monkeypatch)
    rc, _d, issues, lines, _s = _run(tmp_path, specs)
    (said,) = [i for i in issues if i.code == "flash.backup-closed"]
    assert rc == 0 and said.severity == "warning"
    assert said.message == f"m55_he: {not_seen(str(old.path))}" and str(old.path) in "".join(lines)
    assert [r.state for r in _records() if r.path == old.path] == [backup.KEPT]
    assert "flash.backup-closed" not in _codes(_run(tmp_path, specs)[2])  # one time


@pytest.mark.parametrize("out, status, marked", [
    (HALTED + LOADED, 255, True),        # the end is missing: J-Link may still write
    (HALTED + LOADED + DONE, 1, False),  # it has ended, but the board may be incomplete
])
def test_after_a_failed_write(tmp_path, monkeypatch, out, status, marked):
    _jl, specs = _start(tmp_path, monkeypatch, write_out=out, write_rc=status)
    assert _run(tmp_path, specs)[0] == 1
    (record,) = _records()
    assert (record.jlink_may_run, record.state) == (marked, "open")
    if not marked:  # the next good write closes it
        _jl, specs = _start(tmp_path, monkeypatch)
        assert _run(tmp_path, specs)[0] == 0 and {r.state for r in _records()} == {"done"}


def test_a_write_that_did_not_start_is_no_open_flash(tmp_path, monkeypatch):
    _jl, specs = _start(tmp_path, monkeypatch, write_out=STOPPED_AT_HALT, write_rc=1)
    assert _run(tmp_path, specs)[0] == 1
    assert [r.state for r in _records()] == ["done"]


def test_a_killed_write_leaves_the_mark(tmp_path, monkeypatch):
    class Killed(BaseException):
        pass

    jl, specs = _start(tmp_path, monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **k):
        if "loadbin" in script:
            raise Killed
        return real(argv, script, *a, **k)

    monkeypatch.setattr("tan.commands.flash_cmd._spawn_jlink", spawn)
    with pytest.raises(Killed):
        _run(tmp_path, specs)
    assert [r.jlink_may_run for r in _records()] == [True]


def test_a_write_that_was_refused_leaves_no_record(tmp_path, monkeypatch):
    jl, specs = _start(tmp_path, monkeypatch, halt_out=NOT_HALTED + DONE)
    assert _run(tmp_path, specs)[0] == 1 and jl.kinds() == [] and _records() == []


def test_another_tan_with_the_same_probe_stops_the_run(tmp_path, monkeypatch):
    jl, specs = _start(tmp_path, monkeypatch)
    with backup.probe_lock(_store(), SERIAL, USB) as held:
        assert held
        rc, _d, issues, _l, _s = _run(tmp_path, specs)
    assert rc == 1 and _codes(issues) == ["flash.probe-busy"]
    assert jl.kinds() == [] and jl.halt_checks == []


@pytest.mark.parametrize("wrapper, runs, answer, code", [
    (False, True, "keep", "flash.jlink-still-running"),
    (True, False, None, "flash.jlink-still-running"),
    (True, False, "keep", None),
    (False, False, None, None),
])
def test_the_mark_of_an_earlier_run(tmp_path, monkeypatch, wrapper, runs, answer, code):
    jl, specs = _start(tmp_path, monkeypatch)
    old = _marked(wrapper)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: runs)
    rc, _d, issues, _l, _s = _run(tmp_path, specs, old_data=Says(answer) if answer else OldDataAnswer())
    assert (rc == 1) is bool(code)
    if code:
        assert code in _codes(issues) and jl.kinds() == [] and jl.halt_checks == []
        assert _records() == [old]
    else:
        assert jl.kinds() == ["write"] and {r.state for r in _records()} == {"done"}


def test_j_link_reads_copies_that_stay_as_long_as_it_may_run(tmp_path, monkeypatch):
    """tan-cli#1731: the user may change the files while a detached J-Link still writes them."""
    jl, specs = _start(tmp_path, monkeypatch, write_out=HALTED + LOADED, write_rc=0)
    rc, data, *_ = _run(tmp_path, specs)
    entry = data["entries"][0]
    (folder,) = entry["jlink"]["keptFolders"]
    script = next(s for s in jl.scripts if "loadbin" in s)
    copies = sorted(Path(folder).iterdir())
    assert rc == 1 and [c.read_bytes() for c in copies] == jl.blobs
    assert all(f"loadbin {c} 0x" in script and f"verifybin {c} 0x" in script for c in copies)
    for spec, write in zip(specs, entry["raw"]["writes"]):
        assert spec.rpartition("@")[0] == write["path"] not in script


def test_the_copies_go_after_a_good_write(tmp_path, monkeypatch):
    jl, specs = _start(tmp_path, monkeypatch)
    rc, data, *_ = _run(tmp_path, specs)
    path = next(s for s in jl.scripts if "loadbin" in s).partition("loadbin ")[2].split(" 0x")[0]
    assert rc == 0 and "keptFolders" not in data["entries"][0]["jlink"]
    assert not Path(path).parent.exists()


def test_a_file_that_changed_after_its_hash_is_not_written(tmp_path, monkeypatch):
    from tan.commands import flash_raw

    jl, specs = _start(tmp_path, monkeypatch)
    copy = flash_raw.shutil.copyfile

    def changed(source, target):
        data = Path(source).read_bytes()
        Path(source).write_bytes(bytes([data[0] ^ 1]) + data[1:])
        return copy(source, target)

    monkeypatch.setattr(flash_raw.shutil, "copyfile", changed)
    rc, data, *_ = _run(tmp_path, specs)
    assert rc == 1 and "changed while tan prepared the write" in data["entries"][0]["message"]
    assert not any("loadbin" in s for s in jl.scripts) and _records() == []
