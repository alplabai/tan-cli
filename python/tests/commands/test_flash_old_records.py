# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a flash after an interrupted one puts the lost data back, after one question. The
harness is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import dataclasses
import io
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import typer

from tan.commands import flash_cmd, flash_options, flash_sector_guard, jlink_running
from tan.commands.flash_old_records import is_wrapper
from tan.commands.flash_options import OldData, OldDataAnswer, old_data_answer
from tan.core import flash_backup as backup
from tan.core.sector_pad import Region
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import is_board_read
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, ATOC, ATOC_AT, ATOC_SECTOR, C_SERIAL, ON_A, ON_C, SPAN, JLink, Killed, _codes,
    _expected, _flash, _issue, _jlink, _message, _records, _store,
)
from tests.commands.test_flash_write_guard import _two_slices

FF = b"\xff" * SECTOR
EDGE = APP_AT + SECTOR  # the second sector of the app: its end is beside the app
QUESTION_1, QUESTION_2 = "did not end properly", "The board has lost"


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _wrapped(monkeypatch, value=True):
    monkeypatch.setattr(flash_sector_guard, "is_wrapper", lambda _exe: value)


def _interrupted(tmp_path, monkeypatch, *, board=None, erase=(ATOC_SECTOR,), probe=ON_C, **kw):
    """tan is killed while J-Link has erased `erase`: `(board, its data before)`."""
    def before(_n, script, on):
        if "loadbin" in script:
            for base in erase:
                on.sectors[base] = bytearray(FF)
            raise Killed

    fake = JLink(monkeypatch, board=board, before=before)
    data = fake.board.read(*SPAN)
    with pytest.raises(Killed):
        _flash(tmp_path, monkeypatch, probe_kwargs=probe, **kw)
    return fake.board, data


def _rerun(tmp_path, monkeypatch, board, answer=None, *, probe=ON_C, may_ask=False, fake=None,
           options=None, **kw):
    fake = fake or JLink(monkeypatch, board=board)
    given = OldDataAnswer(answer, may_ask)
    out = _flash(
        tmp_path, monkeypatch, probe_kwargs={**probe, **(options or {}), "old_data": given}, **kw)
    return fake, out


def _typed(monkeypatch, text):
    asked = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    monkeypatch.setattr(sys, "stderr", asked)
    return asked


def _complete(board, data):
    return board.read(*SPAN) == _expected(data, (APP_AT, APP), (ATOC_AT, ATOC))


# ── lost data comes back ────────────────────────────────────────────────────


def test_lost_data_comes_back_in_the_same_write(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and _complete(board, data)
    assert fake.kinds == ["read", "write", "boot", "compare"]
    assert [r.state for r in _records()] == ["done", "done"]
    assert _codes(out) == [] and "openBackups" not in _jlink(out)
    lost = SECTOR - len(ATOC)
    assert _jlink(out)["oldData"] == {
        "answer": "restore", "source": "option", "missing": {"count": lost, "first": "0x8057C000"},
        "from": [{"path": str(record.path), "created": record.created}],
        "restored": True, "checked": True}
    (said,) = [line for line in out[3] if "old data back" in line]
    assert f"tan put {lost} bytes of old data back from {record.path}" in said
    assert "a new J-Link session read them there" in said
    # The record of this write has what the board had, not what tan put back.
    assert _records()[1].sectors[-1].old == FF


def test_without_an_answer_nothing_is_written(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    board, _data = _interrupted(tmp_path, monkeypatch, erase=(0x80300000,))  # of the first entry
    now = board.read(*SPAN)
    fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 1 and fake.kinds == ["read"] and board.read(*SPAN) == now
    assert _codes(out)[0] == "flash.old-data-missing"
    said = _message(out)
    assert "so tan wrote nothing" in said and str(_records()[0].path) in said
    assert "cannot know whether this is the same board" in said
    for value in OldData:
        assert f"`--old-data {value.value}`" in said
    assert out[1]["entries"][1]["status"] == "skipped"
    assert "tan needs an answer about the saved data for m55_he" in _message(out, 1)
    assert [r.state for r in _records()] == ["open"]


def test_a_complete_board_needs_no_question(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch, erase=())
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and _complete(board, data) and _codes(out) == []
    assert [r.state for r in _records()] == ["done", "done"] and "oldData" not in _jlink(out)


def test_keep_leaves_the_board_as_it_is_and_never_asks_again(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    now = board.read(*SPAN)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    assert out[0] == 0 and _complete(board, now) and _codes(out) == []
    assert _jlink(out)["oldData"]["restored"] is False
    old, new = _records()
    assert (old.state, new.state) == ("kept", "done") and old.sectors[-1].old != FF
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and "oldData" not in _jlink(out)


def test_data_of_another_board_stays_for_that_board(tmp_path, monkeypatch):
    _board, data = _interrupted(tmp_path, monkeypatch)
    other = Board()
    other.sectors[ATOC_SECTOR] = bytearray(FF)
    now = other.read(*SPAN)
    _fake, out = _rerun(tmp_path, monkeypatch, other, "other-board")
    assert out[0] == 0 and _complete(other, now)
    assert _codes(out) == ["flash.backup-open"] and _records()[0].state == "open"
    _fake, out = _rerun(tmp_path, monkeypatch, _board, "restore")
    assert out[0] == 0 and _complete(_board, data)


def test_the_record_of_another_board_is_not_closed_by_equal_data(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    _fake, out = _rerun(tmp_path, monkeypatch, board, "other-board")
    assert out[0] == 0 and [r.state for r in _records()] == ["open", "done"]


def test_a_restore_can_be_interrupted_again(tmp_path, monkeypatch):
    """The second record saw only 0xFF; the oldest one still has the data."""
    board, data = _interrupted(tmp_path, monkeypatch)
    for _ in range(2):
        _interrupted(tmp_path, monkeypatch, board=board,
                     probe={**ON_C, "old_data": OldDataAnswer("restore")})
    assert len(_records()) == 3
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and _complete(board, data)
    assert {r.state for r in _records()} == {"done"}


def test_every_sector_of_a_record_comes_back(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch, erase=(APP_AT, EDGE, ATOC_SECTOR))
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and _complete(board, data)


def test_a_smaller_image_uses_only_what_was_beside_the_old_one(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch, erase=(ATOC_SECTOR,))
    small = ATOC[:0x100]
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", atoc=small)
    after = board.read(ATOC_SECTOR, SECTOR)
    at = ATOC_AT - ATOC_SECTOR
    assert out[0] == 0 and after[:at] == data[ATOC_SECTOR - SPAN[0]:][:at]
    # What was under the old image is a program that was to be replaced.
    assert after[at + 0x100:] == b"\xff" * (SECTOR - at - 0x100)


# ── whose data is it? ───────────────────────────────────────────────────────


def _save(data, day, **kw):
    record = backup.save_record(
        _store(), "m55_hp", [(Region("atoc", ATOC_AT, len(ATOC)), ATOC)], {ATOC_SECTOR: data},
        now=datetime(2026, 1, day, tzinfo=UTC), wrapper=False, **kw)
    return backup.set_jlink_may_run(record, False)


def _erased_board():
    board = Board()
    board.sectors[ATOC_SECTOR] = bytearray(FF)
    return board


def test_another_serial_number_is_never_used(tmp_path, monkeypatch):
    record = _save(b"\x11" * SECTOR, 1, probe_serial="1")
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 16) == FF[:16] and _records()[0] == record


@pytest.mark.parametrize("chip, used", [("0x4C013477", True), ("0x2BA01477", False), (None, True)])
def test_another_chip_is_never_used(tmp_path, monkeypatch, chip, used):
    record = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL, chip_id=chip)
    real = flash_sector_guard.OldRecords.fill

    def fill(self, *args):
        self.block["dpidr"] = "0x4c013477"
        return real(self, *args)

    monkeypatch.setattr(flash_sector_guard.OldRecords, "fill", fill)
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and (board.read(ATOC_SECTOR, 16) == b"\x11" * 16) is used
    assert (_records()[0] == record) is not used


@pytest.mark.parametrize("probe", [{}, {"usb_path": "9-9"}])
def test_a_probe_that_is_not_known_to_be_the_same_closes_nothing_by_itself(
        tmp_path, monkeypatch, probe):
    data = Board().read(ATOC_SECTOR, SECTOR)
    probe = {"probe_serial": C_SERIAL, **probe} if probe else {}
    record = _save(data, 1, **probe)
    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and _records()[0] == record and _codes(out) == ["flash.backup-open"]
    assert "tan asks when data is missing there" in _issue(out, "flash.backup-open").message
    # The user knows it.
    _fake, out = _rerun(tmp_path, monkeypatch, Board(), "restore")
    assert out[0] == 0 and _records()[0].state == "done" and _codes(out) == []


def test_two_records_with_other_data_are_both_named(tmp_path, monkeypatch):
    old = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL)
    new = _save(b"\x22" * SECTOR, 2, probe_serial=C_SERIAL)
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    said = _message(out)
    assert said.index(str(new.path)) < said.index("other saved data for the same place is in")
    assert said.index("other saved data") < said.index(str(old.path))
    assert "2026-01-01 00:00:00 UTC" in said and "2026-01-02 00:00:00 UTC" in said
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 16) == b"\x22" * 16
    assert [r.state for r in _records()[:2]] == ["open", "done"]  # the other data is only here


# ── a failed write changed or erased the data ───────────────────────────────


def _damaging(data):
    """The write is good, but J-Link leaves `data` beside the image and fails."""
    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.poke(ATOC_SECTOR + 0x20, data)
    return after


def _failing(monkeypatch):
    real = flash_cmd._execute

    def execute(plan, *args, **kw):
        outcome = real(plan, *args, **kw)
        if "loadbin" in (plan.jlink_script or ""):
            return dataclasses.replace(outcome, success=False, returncode=1)
        return outcome

    monkeypatch.setattr(flash_cmd, "_execute", execute)
    return lambda: monkeypatch.setattr(flash_cmd, "_execute", real)


def test_data_that_a_failed_write_changed_comes_back_too(tmp_path, monkeypatch):
    board = Board()
    data = board.read(*SPAN)
    works = _failing(monkeypatch)
    fake = JLink(monkeypatch, board=board, after=_damaging(b"\x99" * 0x20))
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake)
    assert out[0] == 1 and _codes(out)[-1] == "flash.neighbour-changed"
    assert "asks whether to put the old data back" in _issue(out, "flash.neighbour-changed").message
    (record,) = _records()
    assert record.changed == ((ATOC_SECTOR + 0x20, 0x20),) and record.state == "open"
    works()
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert _codes(out) == ["flash.old-data-missing"] and "has lost 32 bytes" in _message(out)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and _complete(board, data)
    assert {r.state for r in _records()} == {"done"}


@pytest.mark.parametrize("inline_too", [True, False])
def test_erased_data_with_readback_is_repaired_by_the_next_run(tmp_path, monkeypatch, inline_too):
    """The compare in the write session sees only the images."""
    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.sectors[ATOC_SECTOR][:ATOC_AT - ATOC_SECTOR] = b"\xff" * (ATOC_AT - ATOC_SECTOR)
            if inline_too:
                (path,) = [c[1] for c in parse(script) if c[0] == "savebin" and c[2] == ATOC_AT]
                Path(path).write_bytes(b"\0" * len(ATOC))

    board = Board()
    data = board.read(*SPAN)
    fake = JLink(monkeypatch, board=board, after=after)
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake, options={"readback": True})
    assert out[0] == 1 and fake.kinds[-1] == "halted compare"
    assert _codes(out) == ["flash.readback-mismatch"]
    said = _message(out)
    assert "bytes beside the new program are 0xFF" in said
    assert "run the same command again: tan then asks whether to put the old data back" in said
    assert _records()[0].state == "open"
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", options={"readback": True})
    assert out[0] == 0 and _complete(board, data)


@pytest.mark.parametrize("halted_read", ["good", "short"])
def test_a_short_halted_read_does_not_hide_the_changed_data(tmp_path, monkeypatch, halted_read):
    """Only the first read sees the other data; the second one counts if it is complete."""
    data = b"\x55" * 16

    def before(n, _script, board):
        if fake.kinds[n] == "compare":
            board.poke(ATOC_SECTOR, data)
        elif fake.kinds[n] == "halted compare":
            board.poke(ATOC_SECTOR, old)

    def after(n, script, _board, _text):
        if fake.kinds[n] == "halted compare" and halted_read == "short":
            Path(parse(script)[-1][1]).write_bytes(b"")

    fake = JLink(monkeypatch, before=before, after=after, stop_at=lambda line: line == "RSetType 2")
    old = fake.board.read(ATOC_SECTOR, 16)
    _fake, out = _rerun(tmp_path, monkeypatch, None, fake=fake)
    assert out[0] == 1 and "halted compare" in fake.kinds
    assert _records()[0].changed == (((ATOC_SECTOR, 16),) if halted_read == "short" else ())


def test_a_core_that_cannot_be_halted_leaves_all_differences_in_the_record(tmp_path, monkeypatch):
    """Nothing proves which read is right, so both count. The next flash finds the good data."""
    def after(n, script, _board, text):
        if fake.kinds[n] == "halted compare":
            return text.replace("00130003", "03110001")
        if fake.kinds[n] == "compare":
            (path,) = [c[1] for c in parse(script) if c[0] == "savebin" and c[2] == ATOC_SECTOR]
            data = bytearray(Path(path).read_bytes())
            data[:16] = bytes(16)
            Path(path).write_bytes(data)
        return None

    board = Board()
    fake = JLink(monkeypatch, board=board, after=after)
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake)
    assert out[0] == 1 and fake.kinds.count("halted compare") == 3
    assert "the core could not be halted" in _message(out)
    assert _records()[0].changed == ((ATOC_SECTOR, 16),)
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and _codes(out) == [] and [r.state for r in _records()] == ["done", "done"]


def test_a_mismatch_in_the_write_session_stays_a_failure(tmp_path, monkeypatch):
    """The new session finds good data, but J-Link had read other data before."""
    def after(_n, script, _board, _text):
        if "loadbin" in script:
            (path,) = [c[1] for c in parse(script) if c[0] == "savebin" and c[2] == ATOC_AT]
            Path(path).write_bytes(b"\0" * len(ATOC))

    board = Board()
    fake = JLink(monkeypatch, board=board, after=after)
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake, options={"readback": True})
    assert out[0] == 1 and fake.kinds[-1] == "compare" and _codes(out) == ["flash.readback-mismatch"]
    assert _jlink(out)["freshReadback"]["state"] == "verified"
    assert _jlink(out)["verification"] != "readback-verified"
    assert [r.state for r in _records()] == ["open"]


def test_after_such_a_mismatch_no_record_is_closed(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch)

    def after(_n, script, _board, _text):
        if "loadbin" in script:
            (path,) = [c[1] for c in parse(script) if c[0] == "savebin" and c[2] == ATOC_AT]
            Path(path).write_bytes(b"\0" * len(ATOC))

    fake = JLink(monkeypatch, board=board, after=after)
    _fake, out = _rerun(
        tmp_path, monkeypatch, board, "restore", fake=fake, options={"readback": True})
    assert out[0] == 1 and _complete(board, data)
    assert [r.state for r in _records()] == ["open", "open"]


@pytest.mark.parametrize("answer", ["restore", "keep"])
def test_a_failure_names_every_folder_with_the_old_data(tmp_path, monkeypatch, answer):
    board, _data = _interrupted(tmp_path, monkeypatch)
    fake = JLink(monkeypatch, board=board, stop_at=lambda line: line.startswith("loadbin"))
    _fake, out = _rerun(tmp_path, monkeypatch, board, answer, fake=fake)
    old, new = _records()
    both = f"{old.path} and {new.path}"
    assert out[0] == 1 and str(new.path) in _message(out)
    assert (both in _message(out)) is (answer == "restore")


# ── closed only by a new session ────────────────────────────────────────────


def test_a_good_flash_ends_the_record_of_a_failed_raw_write(tmp_path, monkeypatch):
    """It has no data; it only said that the board may be incomplete."""
    assert _rerun(tmp_path, monkeypatch, Board())[1][0] == 0
    (first,) = _records()
    record = backup.save_record(
        _store(), "m55_hp", [(Region("raw", APP_AT, SECTOR), b"\1" * SECTOR)], {},
        probe_serial=first.probe_serial, usb_path=first.usb_path)
    backup.set_jlink_may_run(record, False)
    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and _codes(out) == []
    assert [r.state for r in _records()] == ["done"] * 3


def test_a_board_that_cannot_be_read_closes_nothing(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch)
    fake = JLink(monkeypatch, board=board, after=lambda _n, script, _b, text: (
        text.replace("01010001", "FFFFFFFF") if is_board_read(script) else None))
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake)
    assert out[0] == 0 and _complete(board, data)
    assert [r.state for r in _records()] == ["open", "open"]
    assert _jlink(out)["oldData"]["restored"] is True and _jlink(out)["oldData"]["checked"] is False
    assert any("could not check them in a new J-Link session" in line for line in out[3])


@pytest.mark.parametrize("failed", [False, True])
def test_a_write_that_was_complete_is_done_also_under_a_larger_image(
        tmp_path, monkeypatch, failed):
    """The program sleeps after the first flash, so only the read of the second one shows it."""
    board = Board()
    fake = JLink(monkeypatch, board=board, after=lambda _n, script, _b, text: (
        text.replace("01010001", "FFFFFFFF") if is_board_read(script) and "loadbin" not in script
        else None), stop_at=lambda line: failed and line == "RSetType 2")
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake, atoc=ATOC[:0x100])
    assert out[0] == failed
    assert [(r.state, r.write_good) for r in _records()] == [("open", not failed)]
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and [r.state for r in _records()] == ["done", "done"]


def test_a_failed_write_does_not_say_that_data_was_put_back(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    fake = JLink(monkeypatch, board=board, stop_at=lambda line: line.startswith("loadbin"))
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake)
    assert out[0] == 1 and _jlink(out)["oldData"]["restored"] is False
    assert not any("old data back from" in line for line in out[3])
    assert _records()[0].state == "open"


def test_data_that_a_program_changes_before_the_write_is_kept(tmp_path, monkeypatch):
    """The second read compares what the board had, not what tan puts into the write."""
    board, data = _interrupted(tmp_path, monkeypatch)

    def before(n, _script, on):
        if n == 1:
            on.poke(ATOC_SECTOR + 0x40, b"\x42")

    fake = JLink(monkeypatch, board=board, before=before)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake)
    assert out[0] == 0 and fake.kinds == ["read", "write", "read", "write", "boot", "compare"]
    after = board.read(ATOC_SECTOR, 0x60)
    old = data[ATOC_SECTOR - SPAN[0]:]
    assert after == old[:0x40] + b"\x42" + b"\xff" * 15 + old[0x50:0x60]


# ── a J-Link that tan cannot see ────────────────────────────────────────────


@pytest.mark.parametrize("wrapper", [True, None])
def test_a_wrapper_is_asked_about_one_time(tmp_path, monkeypatch, wrapper):
    _wrapped(monkeypatch, wrapper)
    board, data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    assert record.wrapper is wrapper
    fake, out = _rerun(tmp_path, monkeypatch, board)
    assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
    assert _records() == [record]
    said = _message(out)
    assert QUESTION_1 in said and "other PC of the J-Link wrapper" in said
    assert "Keep the board switched on" in said and str(record.path) in said
    assert "`--old-data restore`" in said
    # One answer counts for J-Link and for the data.
    asked = _typed(monkeypatch, "restore\n")
    _fake, out = _rerun(tmp_path, monkeypatch, board, may_ask=True)
    assert out[0] == 0 and _complete(board, data)
    assert asked.getvalue().count("anything else stops.") == 1 and QUESTION_2 not in asked.getvalue()
    assert _jlink(out)["oldData"]["source"] == "question"
    _fake, out = _rerun(tmp_path, monkeypatch, board)  # never again
    assert out[0] == 0 and _codes(out) == []


@pytest.mark.parametrize("how", ["255", "time limit"])
def test_a_lost_connection_of_a_wrapper_leaves_the_mark(tmp_path, monkeypatch, how):
    _wrapped(monkeypatch)
    fake = JLink(monkeypatch, stop_at=lambda line: line.startswith("loadbin"), stop_status=255)
    if how == "time limit":
        fake.stop_status = 139
        real = flash_cmd._execute

        def execute(plan, *args, **kw):
            outcome = real(plan, *args, **kw)
            return dataclasses.replace(outcome, returncode=1, timed_out=True) if (
                "loadbin" in (plan.jlink_script or "")) else outcome

        monkeypatch.setattr(flash_cmd, "_execute", execute)
    _fake, out = _rerun(tmp_path, monkeypatch, None, fake=fake)
    assert out[0] == 1 and _records()[0].jlink_may_run and _records()[0].wrapper is True
    monkeypatch.undo()


def test_a_jlink_that_runs_is_never_overruled(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: True)
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
    assert _records()[0].jlink_may_run and "--old-data" not in _message(out)


@pytest.mark.parametrize("answer, state", [("keep", "kept"), ("restore", "done")])
def test_the_way_out_when_the_programs_can_never_be_listed(tmp_path, monkeypatch, answer, state):
    board, _data = _interrupted(tmp_path, monkeypatch)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: None)
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert _codes(out) == ["flash.jlink-still-running"]
    assert "tan cannot list the programs of this PC" in _message(out)
    _fake, out = _rerun(tmp_path, monkeypatch, board, answer)
    assert out[0] == 0 and _records()[0].state == state


@pytest.mark.parametrize("head, wrapper", [
    (b"\x7fELF\2", False), (b"MZ\x90\0", False), (b"\xcf\xfa\xed\xfe", False),
    (b"\xca\xfe\xba\xbe", False), (b"#!/bin/sh\n", True), (b"@echo off", True), (b"", True)])
def test_a_script_is_a_wrapper(tmp_path, head, wrapper):
    (tmp_path / "JLinkExe").write_bytes(head)
    assert is_wrapper(str(tmp_path / "JLinkExe")) is wrapper


@pytest.mark.parametrize("path", [None, "missing", "a\0b"])
def test_a_program_that_cannot_be_read_is_unknown(path):
    assert is_wrapper(path) is None


# ── the question ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("typed, writes", [
    ("restore\n", True), (" KEEP \n", True), ("other-board\n", True),
    ("\n", False), ("yes\n", False), ("", False)])
def test_only_the_three_words_are_an_answer(tmp_path, monkeypatch, typed, writes):
    board, _data = _interrupted(tmp_path, monkeypatch)
    asked = _typed(monkeypatch, typed)
    fake, out = _rerun(tmp_path, monkeypatch, board, may_ask=True)
    assert ("write" in fake.kinds) is writes and (out[0] == 0) is writes
    assert asked.getvalue().count(QUESTION_2) == 1
    assert "Type restore to put lost data back, keep to keep what is on the board, or other-board " \
           "if the saved data is of another board; anything else stops." in asked.getvalue()


def test_an_answer_counts_only_for_its_probe(monkeypatch):
    asked = _typed(monkeypatch, "keep\nkeep\n")
    given = OldDataAnswer(may_ask=True)
    assert given.get(("1", ""), "Q") == "keep" and given.get(("1", ""), "Q") == "keep"
    assert given.get(("2", ""), "Q") is None  # and there is no second question
    assert asked.getvalue().count("Q\n") == 1
    assert OldDataAnswer("keep").get(("2", ""), "Q") == "keep"


def test_after_another_text_tan_does_not_ask_again(monkeypatch):
    asked = _typed(monkeypatch, "what?\nkeep\n")
    given = OldDataAnswer(may_ask=True)
    assert given.get(("1", ""), "Q") is None and given.get(("1", ""), "Q") is None
    assert asked.getvalue().count("Q\n") == 1


@pytest.mark.parametrize("flags, terminal, asks", [
    ({}, True, True), ({}, False, False), ({"non_interactive": True}, True, False),
    ({"ci": True}, True, False), ({"json_mode": True}, True, False)])
def test_when_tan_may_ask(monkeypatch, flags, terminal, asks):
    monkeypatch.setattr("tan.core.consent.stdin_is_tty", lambda: terminal)
    monkeypatch.setattr("tan.core.consent.stderr_is_tty", lambda: terminal)
    args = {"non_interactive": False, "ci": False, "json_mode": False, "ram": False, **flags}
    assert old_data_answer(None, **args).may_ask is asks
    given = old_data_answer(OldData.KEEP, **args)
    assert (given.value, given.may_ask) == ("keep", False)


def test_the_option_means_nothing_without_a_write_to_mram():
    with pytest.raises(typer.BadParameter, match="--ram never writes MRAM"):
        old_data_answer(OldData.KEEP, False, False, False, True)
    # A direct call of `flash` leaves typer's own objects.
    given = old_data_answer(
        flash_options.OLD_DATA, flash_options.NON_INTERACTIVE, flash_options.CI, True, None)
    assert given == OldDataAnswer(None, False)


# ── a save that was interrupted ─────────────────────────────────────────────


def _unfinished():
    (record,) = _records()
    tmp = record.path.with_name(".tmp-1")
    os.rename(record.path, tmp)
    return tmp


@pytest.mark.parametrize("probe", [ON_C, {}])
def test_a_complete_record_with_a_temporary_name_is_used(tmp_path, monkeypatch, probe):
    """Also when that run did not know its probe."""
    board, data = _interrupted(tmp_path, monkeypatch, probe=probe)
    _unfinished()
    assert _records() == []
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and _complete(board, data)
    assert [r.state for r in _records()] == ["done", "done"]


def test_a_record_that_another_tan_is_saving_stays_alone(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, probe={})
    tmp = _unfinished()
    with backup.probe_lock(_store(), None, None) as held:
        assert held
        _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and tmp.is_dir()


def test_the_record_of_another_probe_keeps_its_temporary_name(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    tmp = _unfinished()
    fake = JLink(monkeypatch, emulators=(ON_A["probe_serial"],))
    _fake, out = _rerun(tmp_path, monkeypatch, None, probe=ON_A, fake=fake)
    assert out[0] == 0 and tmp.is_dir()


# ── the dry run ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer, said", [
    (None, "tan would put back after a question, up to"),
    ("restore", "tan would put back, up to"),
    ("keep", "with --old-data keep tan would not put them back")])
def test_a_dry_run_names_the_saved_data_and_changes_nothing(tmp_path, monkeypatch, answer, said):
    board, _data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    before = sorted(str(p) for p in _store().rglob("*"))
    fake, out = _rerun(tmp_path, monkeypatch, board, answer, dry_run=True)
    assert out[0] == 0 and fake.scripts == [] and _records() == [record]
    assert sorted(str(p) for p in _store().rglob("*")) == before
    saved = out[1]["entries"][0]["jlink"]["plan"]["savedData"] if "plan" in _jlink(out) else (
        out[1]["entries"][0]["plan"]["savedData"])
    assert saved["records"] == [{"path": str(record.path), "created": record.created}]
    assert saved["bytes"] == sum(
        len(s.old) for s in record.sectors) - len(APP) % SECTOR - len(ATOC)
    assert said in _message(out) and str(record.path) in _message(out)


def test_a_dry_run_sees_an_unfinished_record_but_not_that_of_another_probe(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    tmp = _unfinished()
    _fake, out = _rerun(tmp_path, monkeypatch, board, dry_run=True)
    assert str(tmp) in _message(out) and tmp.is_dir()
    _fake, out = _rerun(tmp_path, monkeypatch, board, dry_run=True, probe=ON_A)
    assert out[0] == 0 and str(tmp) not in _message(out)


def test_a_dry_run_creates_no_store(tmp_path, monkeypatch):
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, dry_run=True)
    assert out[0] == 0 and not _store().exists()
