# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: which folders an answer about old data counts for, what the question says, and what
tan says about the folders that it closes. The harness is that of `test_flash_old_records.py`."""
from __future__ import annotations

import dataclasses
import io
import os
import re
import sys
import time

import pytest
import typer

from tan.commands import flash_cmd, flash_options, jlink_running
from tan.commands.flash_options import OldDataAnswer, old_data_answer
from tan.core import flash_backup as backup
from tan.core.old_data_question import Saved, about_data, about_jlink, program_not_written
from tan.core.sector_pad import Region
from tests.commands.fake_board import SECTOR, Board
from tests.commands.test_flash_old_records import (
    FF, QUESTION_1, QUESTION_2, _complete, _erased_board, _interrupted, _rerun, _save, _typed,
    _wrapped,
)
from tests.commands.test_flash_sector_guard import (
    APP_AT, ARGS, ATOC, ATOC_AT, ATOC_SECTOR, C_SERIAL, ON_C, SPAN, JLink, _codes, _flash, _issue,
    _jlink, _message, _records, _store,
)
from tests.commands.test_flash_sector_guard_faults import _asleep
from tests.commands.test_flash_write_guard import _two_slices

USB = "3-4.3"  # where the probe of `ON_C` is

ONE, TWO = (Saved(f"/s/{n}", f"2026010{n}T000000.000000Z", C_SERIAL, "") for n in (1, 2))
OURS = (C_SERIAL, "")


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _run(tmp_path, monkeypatch, board, *options, **kw):
    """A run with the texts of `--old-data` as they are."""
    return _flash(tmp_path, monkeypatch, probe_kwargs={
        **ON_C, **kw.pop("probe", {}), "old_data": OldDataAnswer(options)}, **kw)


def _option(out, word):
    """What the user copies from the message of the stopped run."""
    return re.search(rf"`--old-data ({word}:[0-9a-f]{{8}})`", _message(out)).group(1)


def _question(**kw):
    return about_data(**{
        "lost": [(ATOC_SECTOR, 16)], "saved": [ONE], "ours": OURS, "newer": False, **kw})


# ── the ID binds an answer to one question ──────────────────────────────────


def test_the_id_changes_with_all_that_the_question_shows():
    same = _question()
    others = [
        _question(lost=[(ATOC_SECTOR, 32)]), _question(lost=[(APP_AT, 16)]),
        _question(saved=[TWO]), _question(saved=[ONE, TWO]), _question(newer=True),
        _question(saved=[ONE._replace(usb_path="1-2")]), _question(ours=("5", "")),
        _question(ours=(C_SERIAL, "1-2")), about_jlink([ONE], True, OURS, True, False)]
    others += [dataclasses.replace(same, kind="jlink"), dataclasses.replace(same, saved=(TWO,))]
    assert len({q.id for q in (same, *others)}) == len(others)  # `TWO` is there two times
    assert _question().id == same.id and re.fullmatch("[0-9a-f]{8}", same.id)
    # Other text for the same serial number is no other probe.
    assert _question(ours=(C_SERIAL.lstrip("0"), "")).id == same.id
    assert _question(saved=[TWO, ONE]).id == _question(saved=[ONE, TWO]).id


def test_without_restore_the_lost_ranges_are_not_in_the_id():
    """A program can write to its storage between two runs."""
    assert _question(newer=True).id == _question(newer=True, lost=[(ATOC_SECTOR, 32)]).id


def test_the_option_that_the_stopped_run_printed_is_the_answer(tmp_path, monkeypatch):
    board, data = _interrupted(tmp_path, monkeypatch)
    option = _option(_run(tmp_path, monkeypatch, board), "restore")
    JLink(monkeypatch, board=board)
    assert _run(tmp_path, monkeypatch, board, option)[0] == 0 and _complete(board, data)


@pytest.mark.parametrize("option", ["restore", "keep", "other-board", "restore:00000000"])
def test_an_option_without_the_right_id_stops_and_prints_the_new_one(
        tmp_path, monkeypatch, option):
    board, _data = _interrupted(tmp_path, monkeypatch)
    now = board.read(*SPAN)
    JLink(monkeypatch, board=board)
    out = _run(tmp_path, monkeypatch, board, option)
    assert _codes(out) == ["flash.old-data-missing"] and board.read(*SPAN) == now
    # Without `--old-data` in front, so nobody copies the wrong one.
    assert f" No question of this run has the ID of {option}. tan wrote nothing" in _message(out)
    assert f"--old-data {option}`" not in _message(out)
    assert _option(out, "restore") and [r.state for r in _records()] == ["open"]


def test_an_option_never_counts_for_another_folder(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    JLink(monkeypatch, board=board)
    option = _option(_run(tmp_path, monkeypatch, board), "restore")
    assert _run(tmp_path, monkeypatch, board, option)[0] == 0
    _wrapped(monkeypatch)
    other, _data = _interrupted(tmp_path, monkeypatch)
    now = other.read(*SPAN)
    fake = JLink(monkeypatch, board=other)
    out = _run(tmp_path, monkeypatch, other, option)
    assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
    # The answer about J-Link is no answer for a folder that its question did not name.
    assert other.read(*SPAN) == now


def test_keep_closes_only_the_folders_of_the_question(tmp_path, monkeypatch):
    """The other probe has the same serial number, and its folder has no data that is lost here."""
    probe = {"probe_serial": C_SERIAL}
    lost = _save(b"\x11" * SECTOR, 1, **probe)
    only_ff = _save(FF, 2, **probe, usb_path="9-9")
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    assert out[0] == 0 and [(r.path, r.state) for r in _records()[:2]] == [
        (lost.path, "kept"), (only_ff.path, "open")]


def test_the_folder_of_a_twin_probe_is_named_and_an_answer_closes_only_it(tmp_path, monkeypatch):
    older = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL)
    twin = _save(b"\x22" * SECTOR, 2, probe_serial=C_SERIAL, usb_path="9-9")
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    said = _message(out)
    assert f"{twin.path} (J-Link {C_SERIAL}, USB port 9-9)" in said and str(older.path) not in said
    assert f"This run uses J-Link {C_SERIAL}, USB port {USB}." in said
    rows = _jlink(out)["oldData"]
    assert [(r["probeSerial"], r["usbPath"]) for r in rows["from"]] == [(C_SERIAL, "9-9")]
    assert rows["thisProbe"] == {"probeSerial": C_SERIAL, "usbPath": USB}
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    assert out[0] == 0 and [r.state for r in _records()[:2]] == ["kept", "open"][::-1]
    assert str(older.path) in _issue(out, "flash.backup-open").message


def test_the_answer_about_jlink_does_not_count_for_a_folder_it_did_not_name(tmp_path, monkeypatch):
    """The mark is on a `--raw` write without data; the data is of a run without a probe name."""
    marked = backup.save_record(
        _store(), "m55_hp", [(Region("raw", APP_AT, SECTOR), b"\1" * SECTOR)], {},
        probe_serial=C_SERIAL, wrapper=True)
    older = _save(b"\x11" * SECTOR, 1)
    board = _erased_board()
    JLink(monkeypatch, board=board)
    out = _run(tmp_path, monkeypatch, board)
    said = _message(out)
    assert QUESTION_1 in said and str(marked.path) in said and str(older.path) not in said
    assert "restore:" not in said
    fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    asked = out[1]["entries"][0]["jlink"]["oldData"]
    assert out[0] == 0 and asked["question"] == "data"  # a second question, with its own ID
    assert board.read(ATOC_SECTOR, 16) == FF[:16]
    # Nothing is asked any more, so nothing has to fit.
    assert _run(tmp_path, monkeypatch, board, "keep:00000000")[0] == 0


def test_data_of_another_board_is_out_of_the_next_question(tmp_path, monkeypatch):
    older = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL)
    newer = backup.set_jlink_may_run(_save(b"\x22" * SECTOR, 2, probe_serial=C_SERIAL), True)
    monkeypatch.setattr(jlink_running, "running", lambda _exe: None)
    asked, board = _typed(monkeypatch, "other-board\nrestore\n"), _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board, may_ask=True)
    one, two, _end = asked.getvalue().split("Your answer: ")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 16) == b"\x11" * 16
    assert str(newer.path) in one and str(newer.path) not in two and str(older.path) in two
    assert [r.state for r in _records()[:2]] == ["done", "open"]


def test_every_entry_gets_its_own_question(tmp_path, monkeypatch):
    """What was typed for m55_he says nothing about the folder of m55_hp."""
    _two_slices(monkeypatch)
    board, _data = _interrupted(tmp_path, monkeypatch, erase=(0x80300000,))  # of the first entry
    older = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL, usb_path=USB)
    board.sectors[ATOC_SECTOR] = bytearray(FF)  # of the second one
    asked = _typed(monkeypatch, "keep\nrestore\n")
    _fake, out = _rerun(tmp_path, monkeypatch, board, may_ask=True)
    one, two, _end = asked.getvalue().split("Your answer: ")
    assert out[0] == 0 and one.count(QUESTION_2) == two.count(QUESTION_2) == 1
    assert str(older.path) not in one and str(older.path) in two
    assert board.read(0x80300A50, 16) == FF[:16] and board.read(ATOC_SECTOR, 16) == b"\x11" * 16


# ── what the question says ──────────────────────────────────────────────────


def test_newer_data_on_the_board_is_never_mixed_with_the_old(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    board.poke(ATOC_SECTOR, b"\x77" * 32)  # a new header
    now = board.read(ATOC_SECTOR, 0x100)
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    said = _message(out)
    assert out[0] == 1 and "write" not in fake.kinds
    assert "The copies are from different times, so `restore` is not possible." in said
    assert str(record.path) in said and "--old-data restore:" not in said
    assert [a.split()[1].split(":")[0] for a in _jlink(out)["oldData"]["answers"]] == [
        "keep", "other-board"]
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 0x100) == now
    assert _records()[0].state == "kept"


def test_the_first_answer_does_not_allow_a_mix_either(tmp_path, monkeypatch):
    _wrapped(monkeypatch)
    board, _data = _interrupted(tmp_path, monkeypatch)
    board.poke(ATOC_SECTOR, b"\x77" * 32)
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert _codes(out)[0] == "flash.old-data-missing" and "write" not in fake.kinds


def test_the_question_names_the_probe_of_this_run_only_when_it_differs():
    same = _question().what
    assert f"2026-01-01 00:00:00 UTC: /s/1 (J-Link {C_SERIAL})." in same and "This run" not in same
    port = _question(ours=(C_SERIAL, "1-2")).what
    assert f"This run uses J-Link {C_SERIAL}, USB port 1-2." in port
    for ours, saved in ((("", ""), ONE), (OURS, ONE._replace(serial=""))):
        said = _question(ours=ours, saved=[saved]).what
        assert "a J-Link without a known serial number" in said and "This run uses" in said


@pytest.mark.parametrize("question", [
    _question(), _question(newer=True),
    about_jlink([ONE], True, OURS, True, False), about_jlink([ONE], True, OURS, False, False),
    about_jlink([ONE], True, OURS, True, False, "jlink-tunnel.sh")])
def test_a_question_is_short(question):
    assert max(len(question.refusal()), len(question.ask())) < 640


@pytest.mark.parametrize("probe, hint", [({}, True), (ON_C, False)])
def test_a_run_without_a_serial_number_is_told_how_to_end_the_question(
        tmp_path, monkeypatch, probe, hint):
    _wrapped(monkeypatch)
    board, _data = _interrupted(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_cmd._ProbeGuard, "serial_seen", None, raising=False)
    fake = JLink(monkeypatch, board=board)
    out = _flash(tmp_path, monkeypatch, probe_kwargs=probe)
    assert _codes(out)[-1] == "flash.jlink-still-running" and fake.scripts == []
    assert ("Without `--probe-serial`, tan asks this at every flash." in _message(out)) is hint


def test_several_folders_with_a_mark_are_all_named():
    question = about_jlink([ONE, TWO], True, OURS, False, False)
    # This question comes before tan has read the board.
    assert "restore: put back the data saved in this folder, if some is lost\n" in question.ask()
    assert "restore: put the copy back\n" in _question().ask()
    assert question.what == (
        "An earlier flash did not end properly, and its J-Link may still run. tan cannot list the "
        "programs of this PC, so check the PC with the probe first. Folders: /s/1, /s/2.")
    assert "/s/2 (J-Link 5)" in about_jlink(
        [ONE, TWO._replace(serial="5")], True, OURS, False, False).what


# ── the answer at the terminal ──────────────────────────────────────────────


def test_a_typed_answer_counts_for_one_question(monkeypatch):
    asked = _typed(monkeypatch, "keep\nrestore\n")
    given, one, two = OldDataAnswer(may_ask=True), _question(), _question(saved=[TWO])
    assert [given.get(q) for q in (one, one, two, one)] == ["keep", "keep", "restore", "keep"]
    assert asked.getvalue().count("Your answer") == 2


def test_after_another_text_tan_does_not_ask_again(monkeypatch):
    asked = _typed(monkeypatch, "what?\nkeep\n")
    given = OldDataAnswer(may_ask=True)
    assert given.get(_question()) is None and given.get(_question()) is None
    assert asked.getvalue().count("Your answer") == 1


def test_an_answer_that_was_not_offered_is_none(monkeypatch):
    question = _question(newer=True)
    _typed(monkeypatch, "restore\n")
    assert OldDataAnswer(may_ask=True).get(question) is None
    assert OldDataAnswer((f"restore:{question.id}",)).get(question) is None


def test_the_question_ends_without_an_answer(monkeypatch):
    read, write = os.pipe()
    monkeypatch.setattr(flash_options, "WAIT_S", 0.3)
    with os.fdopen(read) as stdin, os.fdopen(write, "w") as out:
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stderr", asked := io.StringIO())
        given, start = OldDataAnswer(may_ask=True), time.monotonic()
        assert given.get(_question()) is None and time.monotonic() - start < 10
        assert "No answer in 0.3 seconds." in asked.getvalue()
        # The first read still waits, so a second question would lose its answer.
        assert given.get(_question(saved=[TWO])) is None
        assert asked.getvalue().count("Your answer") == 1
        out.write("\n")
        out.flush()
        time.sleep(0.1)


def test_a_line_from_a_real_file(monkeypatch):
    read, write = os.pipe()
    with os.fdopen(read) as stdin, os.fdopen(write, "w") as out:
        out.write("keep\n")
        out.flush()
        monkeypatch.setattr(sys, "stdin", stdin)
        assert flash_options.read_line(10).strip() == "keep"


def test_jlink_is_looked_for_again_after_the_answer(tmp_path, monkeypatch):
    _wrapped(monkeypatch)
    board, _data = _interrupted(tmp_path, monkeypatch)
    seen = iter([False, True])
    monkeypatch.setattr(jlink_running, "running", lambda _exe: next(seen))
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert _codes(out) == ["flash.jlink-still-running"] and fake.scripts == []
    assert "a J-Link still runs on this PC" in _message(out) and _records()[0].jlink_may_run


@pytest.mark.parametrize("flags, terminal, asks", [
    ({}, True, True), ({}, False, False), ({"non_interactive": True}, True, False),
    ({"ci": True}, True, False), ({"json_mode": True}, True, False)])
def test_when_tan_may_ask(monkeypatch, flags, terminal, asks):
    monkeypatch.setattr("tan.core.consent.stdin_is_tty", lambda: terminal)
    monkeypatch.setattr("tan.core.consent.stderr_is_tty", lambda: terminal)
    args = {"non_interactive": False, "ci": False, "json_mode": False, "ram": False, **flags}
    assert old_data_answer(None, **args).may_ask is asks
    two = ["keep:1a2b3c4d", "restore:00000000"]
    given = old_data_answer([*two, two[0]], **args)
    assert (given.options, given.may_ask) == (tuple(two), False)


def test_the_option_means_nothing_without_a_write_to_mram():
    with pytest.raises(typer.BadParameter, match="--ram never writes MRAM"):
        old_data_answer(["keep"], False, False, False, True)
    # A direct call of `flash` leaves typer's own objects.
    given = old_data_answer(
        flash_options.OLD_DATA, flash_options.NON_INTERACTIVE, flash_options.CI, True, None)
    assert given == OldDataAnswer()


@pytest.mark.parametrize("text", ["", "yes", "keep:", "keep:12", "keep:1A2B3C4D", "drop:1a2b3c4d"])
def test_a_wrong_option_is_refused_with_an_example(text):
    with pytest.raises(typer.BadParameter, match="for example restore:1a2b3c4d"):
        old_data_answer(["keep:1a2b3c4d", text], False, False, False, False)


def test_two_answers_for_one_question_are_refused():
    with pytest.raises(typer.BadParameter, match="two answers for the same question"):
        old_data_answer(["keep:1a2b3c4d", "restore:1a2b3c4d"], False, False, False, False)


def test_the_option_is_refused_for_other_methods(tmp_path, monkeypatch):
    JLink(monkeypatch)
    monkeypatch.setattr(flash_cmd, "select_flash_method", lambda _t: "west_flash")
    out = _run(tmp_path, monkeypatch, Board(), "keep:1a2b3c4d")
    assert out[0] != 0 and _codes(out) == ["flash.old-data-invalid"]
    assert "no entry of this run uses one" in _issue(out, "flash.old-data-invalid").message


# ── the folders that tan closes ─────────────────────────────────────────────


def _lines(out, start):
    return [line for line in out[3] if line.startswith(start)]


def test_keep_closes_the_folder_only_after_the_write(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    fake = JLink(monkeypatch, board=board, stop_at=lambda line: line.startswith("loadbin"))
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep", fake=fake)
    assert out[0] == 1 and _records()[0].state == "open" and "closedBackups" not in _jlink(out)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "keep")
    assert _lines(out, "tan closed") == [
        f"tan closed the folder {record.path}: you answered keep. tan does not delete it."]
    (row,) = [r for r in _jlink(out)["closedBackups"] if r["path"] == str(record.path)]
    assert (row["path"], row["state"], row["reason"]) == (str(record.path), "kept", "answered-keep")


def test_a_folder_whose_data_a_new_image_covers_is_never_deleted(tmp_path, monkeypatch):
    record = _save(b"\x11" * SECTOR, 1, probe_serial=C_SERIAL, usb_path=USB)
    board = Board()
    board.sectors[ATOC_SECTOR] = bytearray(b"\x11" * SECTOR)
    board.poke(ATOC_AT - 0x100, b"\xff" * 0x100)
    _fake, out = _rerun(
        tmp_path, monkeypatch, board, atoc=b"\1" * 0x100 + ATOC,
        flash_args=ARGS.replace("0x8057F5B0", f"0x{ATOC_AT - 0x100:X}"))
    assert out[0] == 0 and _records()[0].state == "kept"
    assert str(record.path) in _issue(out, "flash.backup-closed").message


@pytest.mark.parametrize("raw_at, size, warns", [
    (APP_AT, SECTOR, False), (0x80100000, SECTOR, True), (ATOC_SECTOR, 0x100, True)])
def test_a_program_that_was_not_written_again_keeps_the_record_open(
        tmp_path, monkeypatch, raw_at, size, warns):
    """The last case: this flash wrote its sector, but not its image."""
    assert _rerun(tmp_path, monkeypatch, Board())[1][0] == 0
    (first,) = _records()
    record = backup.set_jlink_may_run(backup.save_record(
        _store(), "m55_hp", [(Region("raw", raw_at, size), b"\1" * size)],
        {ATOC_SECTOR: Board().read(ATOC_SECTOR, SECTOR)} if size < SECTOR else {},
        probe_serial=first.probe_serial, usb_path=first.usb_path), False)
    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and _codes(out) == ["flash.backup-open"] * warns
    assert _records()[1].path == record.path and (_records()[1].state == "open") is warns
    if warns:
        assert _issue(out, "flash.backup-open").message == "m55_hp: " + program_not_written(
            "m55_hp", record.created, [f"0x{raw_at:08X}"], str(record.path), False)
        (row,) = _jlink(out)["openBackups"]["records"]
        assert row["programNotWritten"] == [f"0x{raw_at:08X}"] and "closedBackups" not in _jlink(out)


def test_a_sleeping_program_that_erases_its_storage_never_stops_the_next_flash(
        tmp_path, monkeypatch):
    """No flash of this program can be compared, so the older folder is closed without that."""
    fake = JLink(monkeypatch, after=_asleep)
    for cycle in range(3):
        out = _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
        assert out[0] == 0 and _codes(out) == [
            *["flash.backup-closed"] * (cycle == 1), "flash.readback-fresh-unconfirmed"]
        assert [r.state for r in _records()] == [*["kept", "done"][:cycle], "open"]
        fake.board.poke(ATOC_SECTOR + 0x20, b"\xff" * 64)


def test_a_folder_that_cannot_be_closed_is_a_line_of_text(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    real = backup.settle_sectors

    def fails(record, states, *more):
        if states:
            raise backup.StoreError("cannot update the flash backup: no space")
        return real(record, states, *more)

    monkeypatch.setattr(backup, "settle_sectors", fails)
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and _jlink(out)["backup"]["error"].endswith("no space")
    assert any(line.startswith("tan could not update a folder with old data (") for line in out[3])
