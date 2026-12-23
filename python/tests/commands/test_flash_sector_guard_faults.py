# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: what the sector guard does when J-Link, a wrapper, the board or an earlier run
does not behave. The harness is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import dataclasses
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tan.commands import flash_cmd, jlink_running
from tan.core import flash_backup as backup
from tan.core.jlink_probe import JLinkProbe
from tan.core.sector_pad import Region
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import is_board_read, is_halt_check
from tests.commands.test_flash_sector_guard import (
    ARGS, ATOC, ATOC_AT, ATOC_SECTOR, C_SERIAL, ON_C, JLink, _codes, _flash, _issue, _jlink,
    _killed_run, _message, _records, _store,
)
from tests.commands.test_flash_write_guard import _two_slices

FF = b"\xff" * SECTOR


@pytest.fixture(autouse=True)
def temp(tmp_path, monkeypatch):
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _asleep(_n, script, _board, text):
    return text.replace("01010001", "FFFFFFFF") if is_board_read(script) else None


def _kept(temp):
    return sorted(p.name for d in temp.glob("tan-sectors-*") for p in d.iterdir())


# ── the files of a J-Link that may still run ────────────────────────────────


def _lost(monkeypatch, **kw):
    return JLink(monkeypatch, stop_at=lambda l: l.startswith("loadbin") and "8057C000" in l, **kw)


def test_a_jlink_that_may_still_write_keeps_its_files(tmp_path, monkeypatch, temp):
    fake = _lost(monkeypatch, stop_status=255)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _records()[0].jlink_may_run
    files = [c[1] for c in parse(fake.scripts[1])]
    assert files and all(Path(f).is_file() for f in files)
    assert _jlink(out)["keptFolders"] == [str(Path(files[0]).parent)]


def test_the_files_stay_when_the_time_limit_ends_the_write(tmp_path, monkeypatch, temp):
    fake = JLink(monkeypatch)
    real = fake._spawn

    def spawn(argv, script, *a, **k):
        out = real(argv, script, *a, **k)
        if "loadbin" not in script:
            return out
        head = out.stdout.partition("J-Link>loadbin")[0]
        return dataclasses.replace(
            out, success=False, stdout="", stderr=head, returncode=-1, timed_out=True)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    assert _flash(tmp_path, monkeypatch)[0] == 1
    assert "new-8057C000.bin" in _kept(temp)


def test_the_files_stay_when_tan_is_stopped(tmp_path, monkeypatch, temp):
    _killed_run(tmp_path, monkeypatch)
    assert "new-8057C000.bin" in _kept(temp)


@pytest.mark.parametrize("readback", [False, True])
@pytest.mark.parametrize("crash", [False, True])
def test_no_files_stay_when_jlink_has_ended(tmp_path, monkeypatch, temp, crash, readback):
    fake = _lost(monkeypatch) if crash else JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    assert out[0] == int(crash) and "write" in fake.kinds
    assert list(temp.iterdir()) == [] and "keptFolders" not in _jlink(out)


# ── is the new data really there? ───────────────────────────────────────────


@pytest.mark.parametrize("asleep", [True, False])
def test_a_failed_check_of_the_new_data_with_exit_0_is_no_good_write(tmp_path, monkeypatch, asleep):
    """V9.74 can go on after `ERROR: Verify failed.` and exit with 0."""
    def after(n, script, board, text):
        if "loadbin" in script:
            board.poke(ATOC_AT, b"\0\0")
            head, load, tail = text.partition("J-Link>loadbin")
            return head + load + "Verify failed @ address 0x8057F5B0.\nERROR: Verify failed.".join(
                tail.rsplit("Verify successful.", 1))
        return _asleep(n, script, board, text) if asleep else None

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "failed"
    assert _jlink(out)["haltBeforeWrite"]["newDataChecks"] == {"passed": 1, "expected": 2}
    assert "incomplete program" in _message(out)
    assert [r.state for r in _records()] == ["open"]


@pytest.mark.parametrize("folder, page", [
    ("\u00c7a\u011fr\u0131", "cp1254"), ("M\u00fcller", "cp1252"), ("M\u00fcller", "utf-8"),
    ("a b", "utf-8")])
def test_any_name_of_the_user_folder_works(tmp_path, monkeypatch, folder, page):
    """J-Link prints the path in the code page of Windows; tan reads UTF-8."""
    (tmp_path / folder).mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / folder))
    JLink(monkeypatch, after=lambda _n, _s, _b, text: text.encode(page).decode("utf-8", "replace"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == [], out


# ── the check of the old data fails ─────────────────────────────────────────


def test_a_hidden_first_write_stops_the_second_try(tmp_path, monkeypatch):
    """A wrapper started J-Link two times and shows only the second one: the first one had
    already erased the sector."""
    _two_slices(monkeypatch)
    base = 0x80300000  # the package of the first entry

    def before(n, _script, board):
        if n == 1:
            board.sectors[base] = bytearray(FF)

    fake = JLink(monkeypatch, before=before)
    old = fake.board.read(base, SECTOR)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "read"]  # no second write, no entry 2
    (record,) = _records()
    assert record.state == "open" and record.sectors[-1].old == old
    assert _codes(out)[0] == "flash.old-data-changed"
    assert str(record.path) in _message(out) and "do not flash it again" in _message(out)
    assert "wrote nothing" not in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert out[1]["entries"][1]["status"] == "skipped"


def test_a_check_that_fails_for_another_reason_says_so(tmp_path, monkeypatch):
    def before(_n, script, board):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x10, b"\x81")

    fake = JLink(monkeypatch, before=before, after=lambda _n, script, _b, text: (
        text.replace("Reading 16384 bytes data", "Loading").partition("Verify failed")[0]
        + "Could not read memory.\n\nScript processing completed.\n"
        if "loadbin" in script else None))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert _codes(out) == ["flash.entry-failed"]
    assert "Could not read memory." in _message(out) and "wrote nothing" in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"


# ── older records ───────────────────────────────────────────────────────────


def _on(usb_path):
    return {"enumerate_probes": lambda: [JLinkProbe(usb_path, C_SERIAL)]}


@pytest.mark.parametrize("runs", [True, False])
def test_the_same_probe_on_another_usb_port_is_not_another_probe(tmp_path, monkeypatch, runs):
    record = _killed_run(tmp_path, monkeypatch, probe_kwargs=_on("3-4.3"))
    assert (record.probe_serial, record.usb_path) == (C_SERIAL, "3-4.3")
    monkeypatch.setattr(jlink_running, "running", lambda _exe: runs)
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs=_on("3-4.5"))
    if runs:
        assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
    else:
        assert out[0] == 0 and str(record.path) in _issue(out, "flash.backup-open").message
    assert _records()[0] == record  # not known, so the mark stays


def _save(fill, stamp, *, probe=None):
    """An older `open` record whose J-Link has ended, with the old data `fill`."""
    record = backup.save_record(
        _store(), "m55_hp", [(Region("atoc", ATOC_AT, len(ATOC)), ATOC)],
        {ATOC_SECTOR: fill * SECTOR}, probe_serial=probe,
        now=datetime(2026, 1, stamp, tzinfo=UTC))
    return backup.set_jlink_may_run(record, False)


def test_the_message_names_the_oldest_record_that_has_data(tmp_path, monkeypatch):
    erased, first, second = _save(b"\xff", 1), _save(b"\x11", 2), _save(b"\x22", 3)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    said = _issue(out, "flash.backup-open")
    assert out[0] == 0 and said.severity == "warning"
    assert str(first.path) in said.message and "already be erased" in said.message
    assert not any(str(r.path) in said.message for r in (erased, second))
    left = _jlink(out)["openBackups"]
    assert [(r["path"], r["onlyErased"]) for r in left["records"]] == [
        (str(erased.path), True), (str(first.path), False), (str(second.path), False)]
    assert (left["count"], left["oldestWithData"]) == (3, str(first.path))


def test_records_without_any_data_are_no_warning(tmp_path, monkeypatch):
    _save(b"\xff", 1)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == [] and _jlink(out)["openBackups"]["oldestWithData"] is None


def test_the_way_out_when_the_programs_can_never_be_listed(tmp_path, monkeypatch):
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: None)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert _codes(out) == ["flash.jlink-still-running"]
    assert f"move the folder {record.path} to another place" in _message(out)
    record.path.rename(tmp_path / "moved")
    assert _flash(tmp_path, monkeypatch)[0] == 0


def test_the_mark_of_an_unnamed_run_that_is_alive_stays(tmp_path, monkeypatch):
    """The other tan has saved its record, but its J-Link does not run yet."""
    record = _killed_run(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    fake = JLink(monkeypatch)
    with backup.probe_lock(_store(), None, None) as held:
        assert held
        out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert _codes(out) == ["flash.probe-busy"] and fake.scripts == [] and _records() == [record]
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 0
    assert _records()[0].jlink_may_run is False


# ── what the board holds after the write ────────────────────────────────────


@pytest.mark.parametrize("image_too", [False, True])
def test_changed_neighbours_after_a_failed_write_are_reported(tmp_path, monkeypatch, image_too):
    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x20, b"\x80\x81")
            if image_too:
                board.poke(ATOC_AT, b"\0")

    JLink(monkeypatch, after=after, stop_at=lambda l: l.startswith("RSetType"))
    out = _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert out[0] == 1 and record.state == "open" and not record.jlink_may_run
    said = _issue(out, "flash.neighbour-changed")
    assert "2 bytes beside the new program" in said.message and "0x8057C020" in said.message
    assert str(record.path) in said.message and "is complete" not in said.message


def test_a_program_that_formats_its_storage_is_named_as_a_cause(tmp_path, monkeypatch):
    def before(_n, script, board):
        if is_board_read(script):
            board.poke(ATOC_SECTOR, b"\xff" * 0x1000)

    JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    said = _message(out)
    assert "4096 bytes beside the new program are 0xFF" in said and "The write erased" not in said
    assert "J-Link may have erased them" in said and "formats its own storage" in said


def test_the_second_entry_speaks_only_of_itself(tmp_path, monkeypatch):
    _two_slices(monkeypatch)

    def after(n, script, _board, _text):
        if n and is_halt_check(script):
            for _name, path, _address, _size in parse(script):
                Path(path).write_bytes(b"")

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "failed"]
    assert "wrote nothing for this entry" in _message(out, 1)

# ── another chip ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("device, warned", [
    ("AE822FA0E5597LS0_M55_HP", False), ("AE722F80F55D5LS_M55_HP", True), ("PART_PROFILE", False)])
def test_one_warning_when_the_sector_size_was_never_measured(
        tmp_path, monkeypatch, device, warned):
    _two_slices(monkeypatch)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", device))
    assert out[0] == 0, out
    assert _codes(out) == (["flash.sector-size-unmeasured"] if warned else [])
    if warned:
        said = _issue(out, "flash.sector-size-unmeasured")
        assert said.severity == "warning" and "Ensemble E8" in said.message


def test_the_folder_with_the_old_data_stays_named(tmp_path, monkeypatch):
    """Interrupted in the middle, then flashed three times with a program that sleeps."""
    record = _killed_run(tmp_path, monkeypatch)
    board = Board()
    board.sectors[ATOC_SECTOR] = bytearray(FF)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)
    for _ in range(3):
        JLink(monkeypatch, board=board, after=_asleep)
        out = _flash(tmp_path, monkeypatch)
    assert str(record.path) in _issue(out, "flash.backup-open").message
    assert _records()[0].sectors == record.sectors
