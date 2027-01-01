# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: a good flash closes an older open record only when it wrote every program of it again. Else
the board can still hold an incomplete one, and `tan reset` must go on asking. With the real `tan flash`."""
from __future__ import annotations

import json
import os
import shutil

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, jlink_running
from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.old_data_question import not_seen, program_not_written
from tan.core.jlink_probe import JLinkProbe
from tan.core.open_flash_record import find
from tan.core.sector_pad import Region
from tests.commands import test_flash_raw as raw
from tests.commands import test_reset_command as reset
from tests.commands.fake_board import SECTOR, Board
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, ARGS, ATOC, ATOC_AT, ATOC_SECTOR, C_SERIAL, _codes, _issue, _jlink, _records,
)
from tests.commands.test_flash_write_guard import _two_slices

reset_env = reset.env
USB, ELSEWHERE = "3-4.3", 0x80100000
LATER = Region("app", ELSEWHERE, SECTOR)  # it ends on a sector border, so nothing is saved for it
LIST = Region("atoc", ATOC_AT, len(ATOC))


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _open(*images, board=None):
    board = board or Board()
    made = backup.save_record(
        backup.default_store(os.environ), "m55_he", [(i, b"\1" * i.size) for i in images],
        {at: board.read(at, SECTOR) for at in backup.edge_sectors(images) if images[0].name != "raw"},
        probe_serial=C_SERIAL, usb_path=USB)
    return backup.set_jlink_may_run(made, False)


def _asked():
    found = find(words.RESET, C_SERIAL, USB)
    return found and found[0]


def _state(record):
    return backup.load_record(record.path).state


@pytest.mark.parametrize("images", [[Region("raw", ELSEWHERE, SECTOR)], [LATER, LIST]], ids=["raw", "program"])
def test_a_program_that_was_not_written_again_keeps_the_question(tmp_path, monkeypatch, images):
    old = _open(*images)
    for _time in range(2):  # and it is said at each flash
        _fake, out = _rerun(tmp_path, monkeypatch, Board())
        assert out[0] == 0 and _codes(out) == ["flash.backup-open"]
        said = _issue(out, "flash.backup-open")
        assert said.severity == "warning" and said.message == "m55_hp: " + program_not_written(
            "m55_he", old.created, ["0x80100000"], str(old.path), False)
        assert "closedBackups" not in _jlink(out) and _state(old) == "open"
        assert str(old.path) in _asked() and "do not need that program any more" in _asked()
    # The flash of that program ends it.
    _fake, out = _rerun(
        tmp_path, monkeypatch, Board(), app=b"\xa5" * SECTOR,
        flash_args=ARGS.replace("0x80010000", "0x80100000"))
    assert out[0] == 0 and "flash.backup-open" not in _codes(out) and _state(old) != "open"
    assert _asked() is None


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_a_failed_raw_write_and_then_a_shorter_program_at_its_address(tmp_path, monkeypatch, request):
    """The whole way with the real commands: the raw file can hold more than that program."""
    folder = tmp_path / "raw"
    folder.mkdir()
    with monkeypatch.context() as patch:
        blobs, (path,) = raw._setup(folder, patch, blobs=[b"\x11" * (4 * SECTOR)])
        raw.FakeJlink(patch, write_out=HALTED + LOADED + DONE, write_rc=1).blobs = blobs
        assert raw._run(folder, [f"{path}@0x{APP_AT:08X}"])[0] == 1
    (old,) = _records()
    assert (old.state, old.jlink_may_run, old.probe_serial, old.usb_path) == ("open", False, C_SERIAL, USB)
    assert [(i.name, i.address, i.size) for i in old.images] == [("raw", APP_AT, 4 * SECTOR)]

    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and _codes(out) == ["flash.backup-open"] and _state(old) == "open"
    said = _issue(out, "flash.backup-open").message
    assert f"did not write its program at 0x{APP_AT:08X} again" in said and f"move {old.path} to" in said

    project = request.getfixturevalue("reset_env")
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [JLinkProbe(USB, C_SERIAL)])
    jlink = reset.FakeJlink(monkeypatch, banner=(
        f"TAN_PROBE_ISOLATED_USB_PATH={USB}\nS/N: 999000001\nScript processing completed.\n"))
    args = ["reset", "--probe-usb-path", USB, "--project", str(project), "--format", "json"]
    done = CliRunner().invoke(app, args)
    body = json.loads(done.stdout)
    assert done.exit_code == 1 and [i["code"] for i in body["issues"]] == ["flash.earlier-flash-open"]
    assert str(old.path) in body["issues"][0]["message"] and jlink.scripts == []
    shutil.move(old.path, tmp_path / "kept")
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 0 and "flash.earlier-flash-open" not in done.stdout and jlink.reset_scripts()


def test_data_of_a_settled_sector_is_no_question_again(tmp_path, monkeypatch):
    """The first good flash wrote the sector of the list. Later a program erases its own storage there."""
    board = Board()
    old = _open(LATER, LIST, board=board)
    assert _rerun(tmp_path, monkeypatch, board)[1][0] == 0
    assert [s.state for s in backup.load_record(old.path).sectors] == ["done"]
    board.sectors[ATOC_SECTOR][:0x1000] = b"\xff" * 0x1000
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and "oldData" not in _jlink(out) and _state(old) == "open"


def test_data_that_was_not_seen_is_still_said_at_the_end(tmp_path, monkeypatch):
    """The sector was settled by an earlier good flash, and the record is closed by a later one."""
    board = Board()
    old = _open(LATER, LIST, board=board)
    board.poke(ATOC_SECTOR, b"\x42" * 0x1000)  # another program has written there
    assert _rerun(tmp_path, monkeypatch, board)[1][0] == 0 and _state(old) == "open"
    _fake, out = _rerun(
        tmp_path, monkeypatch, board, app=b"\xa5" * SECTOR,
        flash_args=ARGS.replace("0x80010000", "0x80100000"))
    assert out[0] == 0 and _state(old) == "kept"
    assert _issue(out, "flash.backup-closed").message == f"m55_hp: {not_seen(str(old.path))}"


def test_the_normal_repair_closes_it(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()
    backup.set_jlink_may_run(old, False)
    assert str(old.path) in _asked()
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and _codes(out) == [] and "openBackups" not in _jlink(out)
    assert [r.state for r in _records()] == ["done", "done"] and _asked() is None


def test_data_that_this_flash_did_not_reach_is_in_the_same_warning(tmp_path, monkeypatch):
    """One warning for one folder."""
    old = _open(Region("app", ELSEWHERE, 0x100), LIST)
    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and _codes(out) == ["flash.backup-open"]
    said = _issue(out, "flash.backup-open").message
    assert said == "m55_hp: " + program_not_written("m55_he", old.created, ["0x80100000"], str(old.path), True)
    assert "asks whether to put it back" in said and _state(old) == "open"


@pytest.mark.parametrize("at, left", [("0x80010000", []), ("0x80100000", ["0x80100000"])])
def test_a_later_entry_of_the_same_run_repairs_it(tmp_path, monkeypatch, at, left):
    """`m55_he` is flashed first, and then `m55_hp`, whose flash was interrupted. What the first entry says
    about it is not true any more at the end."""
    _two_slices(monkeypatch)
    old = _open(Region("app", int(at, 16), len(APP)), LIST)
    _fake, out = _rerun(tmp_path, monkeypatch, Board())
    assert out[0] == 0 and [e["id"] for e in out[1]["entries"]] == ["m55_he", "m55_hp"]
    assert ("flash.backup-open" in _codes(out)) is bool(left) is (_state(old) == "open")
    assert any(str(old.path) in line for line in out[3]) is bool(left)


# ── a shorter new build of the same program ─────────────────────────────────


def _shorter(tmp_path, monkeypatch, board, size):
    return _rerun(tmp_path, monkeypatch, board, app=b"\xa6" * size)[1]


@pytest.mark.parametrize("size", [SECTOR + 0x10, 0x100])
def test_a_shorter_build_closes_it(tmp_path, monkeypatch, size):
    """In both cases nothing but 0xFF was behind the old program, also where the new one does not reach."""
    board = Board()
    board.sectors[APP_AT + SECTOR] = bytearray(b"\xff" * SECTOR)
    old = _open(Region("app", APP_AT, len(APP)), LIST, board=board)
    out = _shorter(tmp_path, monkeypatch, board, size)
    assert out[0] == 0 and _codes(out) == [] and _state(old) == "done" and _asked() is None


def test_a_shorter_build_that_does_not_reach_saved_data_leaves_it_open(tmp_path, monkeypatch):
    """Behind the old program was other data. The interrupted flash can have erased it, and this one did not
    look there, so tan cannot know."""
    board = Board()
    old = _open(Region("app", APP_AT, len(APP)), LIST, board=board)
    out = _shorter(tmp_path, monkeypatch, board, 0x100)
    assert out[0] == 0 and _codes(out) == ["flash.backup-open"] and _state(old) == "open"
    said = _issue(out, "flash.backup-open").message
    assert "tan asks when data is missing there" in said and "did not write its program" not in said
    assert str(old.path) in _asked()


def test_what_a_failed_write_left_behind_a_shorter_build_is_not_hidden(tmp_path, monkeypatch):
    board = Board()
    board.sectors[APP_AT + SECTOR] = bytearray(b"\xff" * SECTOR)
    old = _open(Region("app", APP_AT, len(APP)), LIST, board=board)
    backup.set_changed(old, [(APP_AT + 2 * SECTOR - 16, b"\x42" * 16)])
    assert _shorter(tmp_path, monkeypatch, board, 0x100)[0] == 0 and _state(old) == "open"


# ── the repeat test on a board ──────────────────────────────────────────────


def test_the_flashes_of_the_repeat_test_do_not_block_the_next_one(tmp_path, monkeypatch):
    """It writes two projects in turn, with other sizes."""
    board = Board()
    for turn in range(4):
        _fake, out = _rerun(tmp_path, monkeypatch, board, app=APP[: len(APP) - 0x3000 * (turn % 2)],
                            atoc=ATOC, options={"readback": True})
        assert out[0] == 0 and find(words.TEST, C_SERIAL, USB) is None
