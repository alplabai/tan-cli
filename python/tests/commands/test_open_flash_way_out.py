# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: the question about an earlier flash must not come back for ever. A good repeat closes the
record only with the same probe at the same USB port and the same chip, because two probes can have one
serial number. So the question says how to end it, and says it when a later good flash covered the same
places. The flashes are those of `test_flash_old_records.py`, with the real `tan flash`."""
from __future__ import annotations

import os
import shutil

import pytest

from tan.commands import flash_old_records, flash_sector_guard, jlink_running
from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.jlink_probe import JLinkProbe
from tan.core.open_flash_record import find
from tan.core.sector_pad import Region
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_sector_guard import C_SERIAL, ON_C, _records

AGAIN = "run that `tan flash` again first"
MOVED = {"enumerate_probes": lambda: [JLinkProbe("7-7", C_SERIAL)], "probe_serial": C_SERIAL}
AT = 0x80300A50


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _asked(command=words.RESET, port="7-7"):
    found = find(command, C_SERIAL, port)
    return found and found[0]


def _way_out(folder):
    return f"If you have already repeated it, or that was another board, move {folder} to another place."


def _way_out_after_a_good_one(folder):
    return ("If that was this board, or the earlier one was another board, move "
            f"{folder} to another place. If only the later one was another board, keep this one switched on and run "
            "the earlier `tan flash` again first.")


def _record(*images, chip=None, port="3-4.3", serial=C_SERIAL, done=False):
    """A flash that wrote `images`, `(address, size)`; `done`: tan read it back."""
    regions = [(Region(f"i{n}", at, size), b"\1" * size) for n, (at, size) in enumerate(images)]
    edges = backup.edge_sectors([r for r, _data in regions])
    made = backup.set_jlink_may_run(backup.save_record(
        backup.default_store(os.environ), "m55_he", regions, {base: b"\x33" * 0x4000 for base in edges},
        probe_serial=serial, usb_path=port, chip_id=chip), False)
    return backup.mark_done(made) if done else made


def _claims(text):
    return "was good and covered the same places" in text


# ── with the real `tan flash` ───────────────────────────────────────────────


@pytest.mark.parametrize("command", [words.RESET, words.RAM])
def test_a_good_repeat_with_the_probe_at_another_port(tmp_path, monkeypatch, command):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()
    backup.set_jlink_may_run(old, False)
    assert AGAIN in _asked(command) and _way_out(old.path) in _asked(command)
    _fake, out = _rerun(tmp_path, monkeypatch, board, probe=MOVED)
    assert out[0] == 0, out
    assert [r.state for r in _records()] == ["open", "done"]  # nobody knows that it was the same board
    said = _asked(command)
    assert "A later flash at USB port 7-7 was good and covered the same places (20" in said
    assert AGAIN not in said and said.endswith(_way_out_after_a_good_one(old.path))
    # The way out ends it, and the good flash is no question.
    shutil.move(old.path, tmp_path / "kept")
    assert _asked(command) is None


def test_a_good_repeat_on_a_module_with_another_chip_id(tmp_path, monkeypatch):
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()
    old = backup.set_jlink_may_run(old, False)
    other = _record(*((i.address, i.size) for i in old.images), chip="0x2BA01477")  # of that module
    for module in (flash_old_records, flash_sector_guard):
        monkeypatch.setattr(module, "known_chip", lambda _block: "0x4C013477")
    _fake, out = _rerun(tmp_path, monkeypatch, board, probe=ON_C)
    assert out[0] == 0, out
    states = {r.path: r.state for r in _records()}
    assert states[old.path] == "done" and states[other.path] == "open"
    said = _asked(port="3-4.3")
    assert AGAIN in said and _way_out(other.path) in said and not _claims(said)


# ── when tan may say that a later flash was good ────────────────────────────


PLACE = (AT, 0x100)


@pytest.mark.parametrize("old,later,says", [
    ({}, {}, True),
    ({"chip": "0x4C013477"}, {"chip": "0x4c013477"}, True),
    ({"chip": "0x4C013477"}, {"chip": "0x2BA01477"}, False),  # certainly another board
    ({}, {"serial": "000999000777"}, False),
    ({"serial": None}, {"serial": None}, False),
    ({}, {"done": False, "good": True}, False),  # nobody read that one back
])
def test_only_a_later_flash_that_can_be_of_this_board(old, later, says):
    later = {"done": True, "port": "7-7", **later}
    good = later.pop("good", False)
    made = _record(PLACE, **old)
    new = _record(PLACE, **later)
    if good:
        backup.set_write_good(new, True)
    said = _asked()
    assert str(made.path) in said and _claims(said) is says and (AGAIN in said) is not says


@pytest.mark.parametrize("images,says", [
    ([(AT, 0x100)], True), ([(AT - 16, 0x200)], True),
    ([(AT, 0xF0)], False), ([(AT + 16, 0xF0)], False),
    ([(AT - 0x100, 0x100)], False)])
def test_every_byte_must_be_covered(images, says):
    _record(PLACE)
    _record(*images, done=True)
    assert _claims(_asked()) is says


@pytest.mark.parametrize("last,says", [(0x100, True), (0xF0, False)])
def test_two_images_together_can_cover_it(last, says):
    border = 0x80304000
    _record((border - 0x100, 0x200))
    _record((border - 0x100, 0x100), (border, last), done=True)
    assert _claims(_asked()) is says


def test_a_failed_flash_that_a_later_one_closed_was_not_good():
    """`done`, because its old data is on the board. Its own program can still be incomplete."""
    _record(PLACE)
    failed = _record(PLACE, port="7-7")
    assert backup.settle_sectors(failed, {s.address: backup.DONE for s in failed.sectors}).state == "done"
    assert not _claims(_asked())


def test_an_earlier_good_flash_says_nothing():
    _record(PLACE, done=True)
    _record(PLACE)
    assert not _claims(_asked())


def test_the_refusal_has_it_too():
    made = _record(PLACE)
    _record(PLACE, done=True, port=None)
    said = words.refusal(_asked())
    assert "A later flash with the same J-Link serial number was good" in said
    assert _way_out_after_a_good_one(made.path) in said
