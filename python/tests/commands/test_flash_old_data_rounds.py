# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: old data over several runs. Only the newest record of a sector counts, and without
a terminal the questions come to an end. The harness is that of `test_flash_old_records.py`."""
from __future__ import annotations

import errno
import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_sector_guard, jlink_running
from tan.commands.flash_options import OldDataAnswer
from tan.core import flash_backup as backup
from tan.core.flash_plan import FlashTarget
from tan.core.old_data_question import about_data, not_seen
from tan.core.sector_pad import Region
from tests.commands.fake_board import SECTOR, Board
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT, is_halt_check
from tests.commands.test_flash_old_records import FF, _erased_board, _interrupted, _rerun, _save
from tests.commands.test_flash_sector_guard import (
    APP_AT, ATOC_SECTOR, C_SERIAL, ON_C, JLink, Says, _change_before, _codes, _flash, _issue, _jlink,
    _message, _records, _store,
)
from tests.commands.test_flash_sector_guard_faults import _asleep
from tests.commands.test_flash_write_guard import _two_slices

USB = "3-4.3"  # where the probe of `ON_C` is
SETTING = ATOC_SECTOR + 0x20
HE_ATOC = 0x80300A50  # the ATOC of `m55_he` in `_two_slices`


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


# ── only the newest record counts ───────────────────────────────────────────


def test_an_interrupted_record_is_never_used_after_a_later_good_write(tmp_path, monkeypatch):
    """The later write could not be compared, because its program slept."""
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()
    board.poke(SETTING, b"\x02" * 16)  # a program saves a new version of its setting
    _fake, out = _rerun(tmp_path, monkeypatch, board, fake=JLink(
        monkeypatch, board=board, after=_asleep))
    assert out[0] == 0 and [(r.state, r.write_good) for r in _records()] == [
        ("kept", False), ("open", True)]
    # tan cannot tell this from a swapped board, so it names the folder here, one time.
    assert _issue(out, "flash.backup-closed").message == f"m55_hp: {not_seen(str(old.path))}"
    board.sectors[ATOC_SECTOR][:0x100] = FF[:0x100]  # and then it erases the storage
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0 and board.read(SETTING, 16) == FF[:16]
    assert "oldData" not in _jlink(out) and _codes(out) == ["flash.backup-closed"]
    said = _issue(out, "flash.backup-closed").message  # only about the newer record
    assert str(old.path) not in said and str(_records()[1].path) in said


def test_a_swapped_board_leaves_one_hint_about_the_first_one(tmp_path, monkeypatch):
    """A is interrupted, B is flashed on the same probe, then A comes back."""
    board_a, _data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    board_b = Board()
    board_b.poke(ATOC_SECTOR, b"\x42" * 0x1000)
    _fake, out = _rerun(tmp_path, monkeypatch, board_b)
    said = _issue(out, "flash.backup-closed")
    assert out[0] == 0 and _codes(out) == ["flash.backup-closed"] and said.severity == "warning"
    assert said.message == (
        "m55_hp: An earlier flash through this probe was interrupted, and tan did not see the data "
        "that it saved on this board. If you miss data here or on another board, the copy is still "
        f"in {record.path}.")
    assert _jlink(out)["closedBackups"][0]["reason"] == "not-seen"
    for board in (board_a, board_b):
        _fake, out = _rerun(tmp_path, monkeypatch, board)
        assert out[0] == 0 and _codes(out) == []
    assert _records()[0].path == record.path and _records()[0].state == "kept"


@pytest.mark.parametrize("answer", ["keep", "restore"])
def test_no_hint_about_a_folder_that_the_user_has_just_answered(tmp_path, monkeypatch, answer):
    board, _data = _interrupted(tmp_path, monkeypatch)
    fake = JLink(monkeypatch, board=board, after=_asleep)  # so nothing shows the data on the board
    _fake, out = _rerun(tmp_path, monkeypatch, board, answer, fake=fake)
    assert out[0] == 0 and _records()[0].state == "kept"
    assert _codes(out) == ["flash.readback-fresh-unconfirmed"]


@pytest.mark.parametrize("same", [True, False])
def test_no_hint_about_an_older_folder_whose_data_was_just_put_back(tmp_path, monkeypatch, same):
    """A flash and a `restore` are interrupted, and then the program sleeps after a good one."""
    board, _data = _interrupted(tmp_path, monkeypatch)
    if not same:  # a program has saved another setting since then
        board.sectors[ATOC_SECTOR] = bytearray(b"\x42" * SECTOR)
    _interrupted(
        tmp_path, monkeypatch, board=board, probe={**ON_C, "old_data": Says("restore")})
    first, second = _records()
    fake = JLink(monkeypatch, board=board, after=_asleep)
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake)
    assert out[0] == 0 and [r.state for r in _records()] == ["kept", "kept", "open"]
    assert [r["path"] for r in _jlink(out)["oldData"]["restoredFrom"]] == [str(second.path)]
    reasons = {r["path"]: r["reason"] for r in _jlink(out)["closedBackups"]}
    assert reasons[str(first.path)] == ("superseded" if same else "not-seen")
    assert ("flash.backup-closed" in _codes(out)) is not same


def test_no_hint_about_a_good_write_whose_program_slept(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, after=_asleep)
    for value in range(3):
        _fake, out = _rerun(tmp_path, monkeypatch, fake.board, fake=fake)
        assert out[0] == 0 and _codes(out) == ["flash.readback-fresh-unconfirmed"]
        fake.board.poke(SETTING, bytes([value]) * 16)  # its data is not that of the record any more
    assert [r.state for r in _records()] == ["kept", "kept", "open"]


@pytest.mark.parametrize("good", [False, True])
def test_the_newest_record_hides_an_older_open_one(tmp_path, monkeypatch, good):
    """For example, tan was killed before it could close the older one."""
    probe = {"probe_serial": C_SERIAL, "usb_path": USB}
    _save(b"\x11" * SECTOR, 1, **probe)
    newer = _save(b"\x22" * SECTOR, 2, **probe)
    if good:
        backup.set_write_good(newer, True)
    board = _erased_board()
    _fake, out = _rerun(tmp_path, monkeypatch, board, None if good else "restore")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 16) == (FF[:16] if good else b"\x22" * 16)
    assert ("oldData" in _jlink(out)) is not good and _records()[0].state == "kept"


@pytest.mark.parametrize("newer", [FF, None])
def test_an_older_record_counts_where_the_newer_one_saw_the_data_missing(
        tmp_path, monkeypatch, newer):
    """An interrupted flash after the loss, or an answer `other-board`."""
    probe = {"probe_serial": C_SERIAL, "usb_path": USB}
    _save(b"\x11" * SECTOR, 1, **probe)
    board = _erased_board()
    if newer:
        _save(newer, 2, **probe)
    else:
        assert _rerun(tmp_path, monkeypatch, board, "other-board")[1][0] == 0
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    assert out[0] == 0 and board.read(ATOC_SECTOR, 16) == b"\x11" * 16


def test_a_sleeping_program_lets_old_folders_close(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    fake = JLink(monkeypatch, board=board, after=_asleep)
    for _ in range(3):
        _fake, out = _rerun(tmp_path, monkeypatch, board, fake=fake)
        assert out[0] == 0 and _codes(out) == ["flash.readback-fresh-unconfirmed"]
    assert [r.state for r in _records()] == ["done", "done", "done", "open"]


@pytest.mark.parametrize("probe, state", [({}, "open"), (ON_C, "done")])
def test_only_an_answer_closes_an_interrupted_record_without_a_probe(
        tmp_path, monkeypatch, probe, state):
    """It can be of any board."""
    board, _data = _interrupted(tmp_path, monkeypatch, erase=(), probe=probe)
    _fake, out = _rerun(tmp_path, monkeypatch, board, probe=probe)
    assert out[0] == 0 and [r.state for r in _records()] == [state, "done"]
    assert _codes(out) == ["flash.backup-open"] * (state == "open")


def test_a_folder_that_was_moved_away_does_not_keep_the_own_record_open(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()

    def before(n, _script, _board):
        if n == 1 and old.path.is_dir():
            shutil.move(old.path, tmp_path / "moved")

    _fake, out = _rerun(
        tmp_path, monkeypatch, board, fake=JLink(monkeypatch, board=board, before=before))
    assert out[0] == 0 and [r.state for r in _records()] == ["done"]
    assert _jlink(out)["backup"]["state"] == "done" and _jlink(out)["backup"]["error"]


# ── without a terminal, the questions come to an end ────────────────────────


def _until_done(tmp_path, monkeypatch, board, word, *, probe=ON_C, between=lambda _run: None):
    """A user who runs the printed command each time: `(runs, the entries that were written)`."""
    options, core, written = [], None, []
    real = flash_cmd._run
    for run in range(1, 8):
        fake = JLink(monkeypatch, board=board)
        monkeypatch.setattr(
            flash_cmd, "_run", lambda _core=core, **kw: real(**{**kw, "core": _core}))
        out = _flash(tmp_path, monkeypatch, probe_kwargs={
            **probe, "old_data": OldDataAnswer(tuple(options))})
        written += [
            "m55_he" if "0x80200000" in s else "m55_hp" for s in fake.scripts if "loadbin" in s]
        if out[0] == 0:
            return run, written
        said = "\n".join(e["message"] for e in out[1]["entries"])
        options.append(re.search(rf"`--old-data ({word}:[0-9a-f]{{8}})`", said).group(1))
        core = (re.search(r"\(`--core (\w+)`\)", said) or [None, core])[1]
        between(run)
    raise AssertionError(f"no end: {options}")


@pytest.mark.parametrize("word", ["other-board", "keep", "restore"])
def test_two_entries_with_a_question_each_are_written_once(tmp_path, monkeypatch, word):
    _two_slices(monkeypatch)
    probe = {"probe_serial": C_SERIAL, "usb_path": USB}
    _save(b"\x11" * SECTOR, 1, **probe)
    base = HE_ATOC // SECTOR * SECTOR
    backup.set_jlink_may_run(backup.save_record(
        _store(), "m55_he", [(Region("atoc", HE_ATOC, 16), b"\1" * 16)],
        {base: b"\x33" * SECTOR}, wrapper=False, **probe), False)
    board = _erased_board()
    board.sectors[base] = bytearray(FF)
    assert _until_done(tmp_path, monkeypatch, board, word) == (3, ["m55_he", "m55_hp"])


HELPER = ("helper_mcus:\n- {name: gd32, chip: x, firmware_path: f.bin, "
          "flash_method: alif_mram_jlink, flash_args: {}UPDATE}\n")


def _question_in_the_middle(tmp_path, monkeypatch, helper=""):
    """`a32_0` is written, `m55_he` asks, `m55_hp` and a helper follow: the result of the run."""
    _two_slices(monkeypatch)
    real = Path.write_text

    def write_text(self, text, *a, **k):
        if self.name == "system-manifest.yaml":
            one = re.search(r"- \{core_id: m55_hp.*?\}\}\n", text, re.S)[0]
            first = one.replace("m55_hp", "a32_0").replace("0x80010000", "0x80400000").replace(
                "0x8057F5B0", "0x80480000")
            text = text.replace("slices:\n", "slices:\n" + first)
            text = text.replace("helper_mcus: []\n", helper or "helper_mcus: []\n")
        return real(self, text, *a, **k)

    monkeypatch.setattr(Path, "write_text", write_text)
    base = HE_ATOC // SECTOR * SECTOR
    backup.set_jlink_may_run(backup.save_record(
        _store(), "m55_he", [(Region("atoc", HE_ATOC, 16), b"\1" * 16)],
        {base: b"\x33" * SECTOR}, wrapper=False, probe_serial=C_SERIAL, usb_path=USB), False)
    board = Board()
    board.sectors[base] = bytearray(FF)
    out = _rerun(tmp_path, monkeypatch, board)[1]
    assert [(e["id"], e["status"]) for e in out[1]["entries"]][:3] == [
        ("a32_0", "ok"), ("m55_he", "failed"), ("m55_hp", "skipped")]
    return out


@pytest.mark.parametrize("helper, last", [
    ("", ""), (HELPER.replace("UPDATE", ""), ", then with `--helper gd32`"),
    # A run never flashes this one by itself.
    (HELPER.replace("UPDATE", ", flash_policy: factory"), "")])
def test_the_message_lists_everything_that_is_not_flashed_yet(
        tmp_path, monkeypatch, helper, last):
    said = _message(_question_in_the_middle(tmp_path, monkeypatch, helper), 1)
    assert (
        "run the same command again one time for each entry that is not flashed yet: with `--core "
        f"m55_he` and one of the options below, then with `--core m55_hp`{last}.\n") in said


def _target(name, **kw):
    return FlashTarget("slice", name, "alif_mram_jlink", {}, **kw)


def test_one_write_for_several_cores_is_never_broken_up():
    first, both = _target("a32_0"), _target("m55_he", co_slices=(_target("m55_hp"),))
    given = OldDataAnswer(open=[first, both])
    assert given.left("m55_he") is None  # nothing is written yet
    given.ended(first, 0, "ok")
    assert given.left("m55_he") == []
    said = about_data([(0, 16)], [], ("", ""), False).refusal(left=[])
    assert "run the same command again. That also writes again what is already flashed" in said


@pytest.mark.parametrize("rc, status, left", [
    (1, "failed", ["--core m55_he", "--core a32_0"]), (0, "planned", ["--core m55_he", "--core a32_0"]),
    (-1, "skipped", ["--core m55_he", "--core a32_0"]), (0, "ok", ["--core m55_he"])])
def test_an_entry_that_was_not_flashed_is_still_open(rc, status, left):
    first, second, asks = _target("a32_0"), _target("m55_hp"), _target("m55_he")
    given = OldDataAnswer(open=[first, second, asks])
    given.ended(first, rc, status)
    given.ended(second, 0, "ok")
    assert given.left("m55_he") == left


@pytest.mark.parametrize("word", ["other-board", "keep"])
def test_a_run_without_a_probe_serial_comes_to_an_end(tmp_path, monkeypatch, word):
    """One question about J-Link and one about data, from two folders."""
    backup.save_record(
        _store(), "m55_hp", [(Region("raw", APP_AT, SECTOR), b"\1" * SECTOR)], {},
        probe_serial=C_SERIAL, wrapper=True)
    _save(b"\x11" * SECTOR, 1)
    assert _until_done(tmp_path, monkeypatch, _erased_board(), word, probe={}) == (3, ["m55_hp"])


@pytest.mark.parametrize("word", ["other-board", "keep"])
def test_a_program_that_writes_its_log_between_two_runs(tmp_path, monkeypatch, word):
    board, _data = _interrupted(tmp_path, monkeypatch)
    board.poke(ATOC_SECTOR, b"\x77" * 32)

    def log(run):
        board.poke(ATOC_SECTOR + 32 * run, b"\x78" * 32)

    assert _until_done(tmp_path, monkeypatch, board, word, between=log) == (2, ["m55_hp"])


def test_an_answer_with_restore_never_counts_for_other_ranges(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch)
    before = _rerun(tmp_path, monkeypatch, board)[1]
    option = re.search(r"restore:[0-9a-f]{8}", _message(before)).group()
    board.poke(ATOC_SECTOR, _records()[0].sectors[-1].old[:16])  # 16 bytes are there again
    fake = JLink(monkeypatch, board=board)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={**ON_C, "old_data": OldDataAnswer((option,))})
    assert _codes(out) == ["flash.old-data-missing"] and "write" not in fake.kinds


# ── the second read after a failed check of the old data ────────────────────


def test_a_second_read_without_a_halt_is_a_board_in_doubt(tmp_path, monkeypatch):
    """Nothing shows then that the first write session wrote nothing."""
    def after(n, script, _board, _text):
        return STOPPED_AT_HALT if n >= 2 and is_halt_check(script) else None

    fake = JLink(monkeypatch, before=_change_before(1), after=after)
    out = _flash(tmp_path, monkeypatch)
    said = _message(out)
    assert out[0] == 1 and fake.kinds == ["read", "write", "read", "read", "read"]
    assert str(_records()[0].path) in said and "may hold an incomplete program" in said
    assert "witched on" in said and "tan reset" not in said and "wrote nothing" not in said
    assert _records()[0].state == "open"
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"


FULL_DISK = OSError(errno.ENOSPC, "No space left on device")
IN_HE = 0x80301010  # a value beside the ATOC of `m55_he`, the first entry of `_two_slices`


@pytest.mark.parametrize("what", ["image", "folder"])
def test_a_second_round_that_tan_cannot_prepare_is_a_board_in_doubt(tmp_path, monkeypatch, what):
    """The image file is gone, or the disk is full. Only J-Link says that the first write session wrote
    nothing, so the next entry must not start: its boot step would reset the board."""
    _two_slices(monkeypatch)
    real = flash_sector_guard.tempfile.mkdtemp

    def full(*args, prefix="", **kw):
        if prefix == "tan-sectors-":
            raise FULL_DISK
        return real(*args, prefix=prefix, **kw)

    def after(n, _script, _board, _text):
        if n == 1 and what == "image":
            (tmp_path / "build" / "app.bin").unlink()
        elif n == 1:
            monkeypatch.setattr(flash_sector_guard.tempfile, "mkdtemp", full)

    fake = JLink(monkeypatch, before=lambda n, _s, board: n == 1 and board.poke(IN_HE, b"\x81"), after=after)
    out = _flash(tmp_path, monkeypatch)
    said, (record,) = _message(out), _records()
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert ("app.bin" if what == "image" else "No space left on device") in said
    assert "could not read it again" in said and "may hold an incomplete program" in said
    assert "Keep the board switched on" in said and str(record.path) in said and "wrote nothing" not in said
    assert record.state == "open" and _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]


@pytest.mark.parametrize("state", ["done", "open"])
def test_a_full_disk_after_the_second_read_says_that_nothing_was_written(tmp_path, monkeypatch, state):
    """That read has shown it, so the next entry starts as before. `open`: the full disk also kept tan from
    closing the first record."""
    _two_slices(monkeypatch)
    real, calls = flash_sector_guard.swaps_of, []
    done, closing = backup.mark_done, []

    def mark_done(record):
        closing.append(1)
        if state == "open" and len(closing) == 1:
            raise backup.StoreError("No space left on device")
        return done(record)

    monkeypatch.setattr(backup, "mark_done", mark_done)

    def swaps(*args):
        calls.append(1)
        if len(calls) == 2:
            raise FULL_DISK
        return real(*args)

    monkeypatch.setattr(flash_sector_guard, "swaps_of", swaps)
    fake = JLink(monkeypatch, before=lambda n, _s, board: n == 1 and board.poke(IN_HE, b"\x81"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "read", "read", "write", "boot", "compare"]
    assert "tan wrote nothing for this entry" in _message(out) and "incomplete" not in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing" and _records()[0].state == state
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "ok"]


@pytest.mark.parametrize("block, wanted", [
    ({}, "the output of this run"), ({"path": "saved", "sectors": []}, "the output of this run"),
    ({"path": "saved", "sectors": ["0x80014000"]}, "saved")])
def test_without_saved_data_support_gets_the_output(block, wanted):
    guard = SimpleNamespace(
        _may_be_incomplete=lambda _first: None, _block=lambda: {"backup": block},
        ctx=SimpleNamespace(stopped_by=[]))
    said = flash_sector_guard.SectorGuard._not_read_again(guard, None, "J-Link crashed.")
    assert f"contact Alp Lab support with {wanted}" in said and "None" not in said
    assert "could not read it again: J-Link crashed. The board" in said
