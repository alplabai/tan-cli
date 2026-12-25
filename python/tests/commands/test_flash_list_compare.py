# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the write session compares the boot list with what tan read, before it writes. The
helpers and the simulated board are those of `test_flash_boot_list.py`. The board answers from a
cache as J-Link does: a `verifybin` after another access to the same sector always passes."""
from __future__ import annotations

import hashlib
import os
from dataclasses import replace

import pytest

from tan.commands import flash_boot_list, flash_cmd
from tan.core import flash_backup as backup
from tan.core.atoc_region import AtocRegion
from tan.core.flash_list_compare import WHAT, erased, what_changed, written
from tan.core.sector_pad import Region, SectorImage
from tests.commands import test_flash_combined_atoc as combined
from tests.commands.fake_board import SECTOR, Board, parse
from tests.commands.flow_d_transcripts import DONE, NOT_HALTED
from tests.commands.test_flash_boot_list import (
    CRC, FULL, LONG, LONG_START, M55_HP, MIDDLE, NEW_HP, NOW, NOW_2, ROW, THEN, THEN_2, ZERO, _block,
    _board, _change, _kinds, _run, _spawns,
)
from tests.commands.test_flash_boot_list_rounds import BESIDE, TWO_ROUNDS, _log_once
from tests.commands.test_flash_read_session import CRASHED
from tests.commands.test_flash_sector_guard import JLink, _codes, _jlink, _message, _records
from tests.core import atoc_bytes
from tests.core.atoc_bytes import DEVICE, HE, HP

LOW = LONG_START - LONG_START % SECTOR
FF = b"\xff" * 16


def _writes(fake):
    return [s for s in fake.scripts if "loadbin" in s]


def _checked(script):
    """The sectors that `script` compares before it writes. Nothing may touch them earlier."""
    commands = parse(script)
    first = next(n for n, c in enumerate(commands) if c[0] == "loadbin")
    assert {c[0] for c in commands[:first]} == {"verifybin"}
    checked = [c[2] for c in commands[:first]]
    assert len(checked) == len(set(checked))
    return checked


def _always(address):
    """Another program writes something new to `address` right before every write session."""
    count = []

    def before(_n, script, board):
        if "loadbin" in script:
            count.append(1)
            board.poke(address, bytes([0x40 + len(count)]))

    return before


# ── every sector is compared ────────────────────────────────────────────────


@pytest.mark.parametrize("now, then, checked, kinds", [
    (NOW, THEN, [HP, ROW[1], ROW[0]], FULL),
    (NOW_2, THEN_2, [HP, *ROW], FULL),  # here the write keeps a part of the first sector
    (LONG, THEN, [HP, ROW[1], LOW, ROW[0]], ["read", "list", *FULL]),
])
def test_all_sectors_of_the_list_are_compared(tmp_path, monkeypatch, now, then, checked, kinds):
    """Each one time, also when the write keeps the sector. A long package has one more."""
    fake = JLink(monkeypatch, board=_board(*now))
    old = {at: bytes(fake.board.sectors[at]) for at in {*ROW, *([LOW] if now is LONG else [])}}
    out = _run(tmp_path, monkeypatch, then)
    assert out[0] == 0 and _kinds(fake) == kinds
    assert _codes(out) == (["flash.programs-delisted"] if now is LONG else [])  # its m55_he moves
    (script,) = _writes(fake)
    assert _checked(script) == checked  # those that the write keeps, then the others
    # The record has the old list in a field of its own, and nothing of it is offered as old data.
    (record,) = _records()
    assert record.boot_list == tuple(
        (at, hashlib.sha256(data).hexdigest()) for at, data in sorted(old.items()))
    for at, data in old.items():
        assert (record.path / f"atoc-{at:08X}.bin").read_bytes() == data
    assert [s.address for s in record.sectors] == checked[:2]
    assert _jlink(out)["backup"]["bootList"] == [f"0x{at:08X}" for at in sorted(old)]


@pytest.mark.parametrize("now, address", [
    (NOW_2, ROW[0] + 0x100), (NOW_2, CRC), (LONG, LONG_START)])
def test_a_list_that_changes_before_the_write_stops_that_write(tmp_path, monkeypatch, now, address):
    """One second round, which decides about the new list."""
    fake = JLink(monkeypatch, board=_board(*now), before=_log_once(at=address))
    out = _run(tmp_path, monkeypatch, THEN_2)
    first = ["read", "list", "read"] if now is LONG else ["read"]
    assert out[0] == 0 and _kinds(fake) == [*first, "write", *FULL]
    assert {r.state for r in _records()} == {"done"} and "oldDataRetry" in _jlink(out)


@pytest.mark.parametrize("address, what", [
    (ROW[1] + 0x100, WHAT), (BESIDE, "The data beside the new program")])
def test_a_list_that_changes_all_the_time_stops_the_flash(tmp_path, monkeypatch, address, what):
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_always(address))
    out = _run(tmp_path, monkeypatch, THEN_2)
    old = _board(*NOW_2)
    assert out[0] == 1 and _kinds(fake) == ["read", "write", "read", "write"]
    assert "flash.old-data-changed" in _codes(out)
    assert f"{what} changed before the write, also when tan tried again" in _message(out)
    for at in (HP, *ROW):  # nothing was written
        assert fake.board.read(at + 0x200, 0x2000) == old.read(at + 0x200, 0x2000)


# ── a list that is not good ─────────────────────────────────────────────────


@pytest.mark.parametrize("image, state", [
    (None, "damaged"), (bytes(0x40000), "empty"), (b"\xff" * 0x40000, "empty")])
def test_bytes_are_compared_whatever_they_mean(tmp_path, monkeypatch, image, state):
    board = _board(*NOW_2, image=image)
    if image is None:
        board.poke(CRC, ZERO)
    fake = JLink(monkeypatch, board=board)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _block(out)["state"] == state and len(_writes(fake)) == 1
    assert set(ROW) <= set(_checked(_writes(fake)[0]))


@pytest.mark.parametrize("answer", [
    CRASHED, flash_cmd._Outcome(success=True, stdout=NOT_HALTED + DONE, returncode=0)])
def test_the_first_read_is_compared_when_the_second_one_fails(tmp_path, monkeypatch, answer):
    """The first read had a wrong word that the board does not have."""
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    _spawns(monkeypatch, fake, lambda kind, _n, _s: answer if kind == "list" else None)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and len(_writes(fake)) == 2 and _block(out)["state"] == "ok"


@pytest.mark.parametrize("case", ["no metadata", "no file"])
def test_without_bytes_nothing_is_compared(tmp_path, monkeypatch, case):
    def after(_n, script, _board, _text):
        for name, path, address, _size in parse(script):
            if name == "savebin" and "list-" in path:
                flash_boot_list.Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW_2), after=after if case == "no file" else None)
    out = _run(tmp_path, monkeypatch, THEN_2, metadata=case == "no file")
    assert out[0] == 0 and _block(out)["state"] == "unreadable"
    assert _checked(_writes(fake)[0]) == [HP, ROW[0]]  # only what the write keeps, as before
    assert _records()[0].boot_list == () and "bootList" not in _jlink(out)["backup"]


# ── the second round ────────────────────────────────────────────────────────


def _stopped(out, fake, first_kinds):
    assert out[0] == 1 and _kinds(fake) == [*first_kinds, "write", "read"]
    assert "flash.old-data-changed" in _codes(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"
    (record,) = _records()
    assert record.state == backup.OPEN and record.boot_list
    assert str(record.path) in _message(out)
    return _message(out)


def test_a_list_that_cannot_be_read_again_stops_the_flash(tmp_path, monkeypatch):
    """Only the list had changed, so nothing shows any more that the first write wrote nothing."""
    def after(n, script, _board, _text):
        for name, path, address, _size in parse(script):
            if n == 2 and name == "savebin" and address == ROW[1]:
                flash_boot_list.Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once(at=CRC), after=after)
    said = _stopped(_run(tmp_path, monkeypatch, THEN_2), fake, ["read"])
    assert "The boot list on the board changed after tan had read it, and tan could not read it " \
           "again: J-Link did not read all of it." in said


def test_a_list_that_became_0xff_stops_the_flash(tmp_path, monkeypatch):
    """That is what J-Link's loader leaves when it is cut off, so a write may have started."""
    at = ROW[1] + 0x3F00
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once((at, FF * 2), at=at))
    said = _stopped(_run(tmp_path, monkeypatch, THEN_2), fake, ["read"])
    assert f"32 bytes of the boot list became 0xFF after tan had read it, the first at 0x{at:08X}" \
        in said
    assert "Keep the board switched on" in said


# ── the first write session may have written ────────────────────────────────


def _hidden_write(*sectors, new):
    """The first write session finds other data, and these sectors have the new data after it, as when
    a wrapper started J-Link two times and shows only the second one."""
    wrote = []

    def before(_n, script, board):
        if "loadbin" in script and not wrote:
            wrote.append(1)
            for at in sectors:
                board.sectors[at] = bytearray(new[at])

    return before


def _planned(tmp_path, monkeypatch, now, then):
    """What a good flash leaves on this board."""
    fake = JLink(monkeypatch, board=_board(*now))
    folder = tmp_path / "good"
    folder.mkdir()
    assert _run(folder, monkeypatch, then)[0] == 0
    for record in _records():
        backup.shutil.rmtree(record.path)
    return {at: bytes(fake.board.sectors[at]) for at in (HP, *ROW)}


@pytest.mark.parametrize("sectors", [(HP,), (ROW[0],), (ROW[1],), tuple(ROW), (HP, *ROW)])
@pytest.mark.parametrize("now, then", [(NOW, THEN), (NOW_2, THEN_2)])
def test_new_data_after_the_first_round_stops_the_flash(tmp_path, monkeypatch, sectors, now, then):
    """No 0xFF is left to see, but a write that may have started is never repeated."""
    new, old = _planned(tmp_path, monkeypatch, now, then), _board(*now)
    changed = [at for at in sectors if new[at] != bytes(old.sectors[at])]
    fake = JLink(monkeypatch, board=old, before=_hidden_write(*sectors, new=new))
    out = _run(tmp_path, monkeypatch, then)
    if not changed:  # this sector of the package did not get new data
        assert out[0] == 0 and _kinds(fake) == FULL
        return
    said = _stopped(out, fake, ["read"])
    where = ", ".join(f"0x{at:08X}" for at in changed)
    assert f"The board now holds at {where} what this run was going to write there" in said


@pytest.mark.parametrize("sectors", [(HP,), (HP, ROW[0])])
@pytest.mark.parametrize("unread", [False, True])
def test_a_change_beside_the_new_program_does_not_hide_it(tmp_path, monkeypatch, sectors, unread):
    """A program writes 3 bytes beside the image in the same moment. `unread`: J-Link gave nothing of
    the list in the first round. The image covers only a small part of its sector."""
    assert len(NEW_HP.image) < 0x400
    new = _planned(tmp_path, monkeypatch, NOW_2, THEN_2)
    hidden, log = _hidden_write(*sectors, new=new), _log_once()

    def before(*a):
        hidden(*a)
        log(*a)

    def after(n, script, _board, _text):
        for name, path, _address, _size in parse(script):
            if unread and n == 0 and name == "savebin" and "list-" in path:
                flash_boot_list.Path(path).unlink()

    after = after if unread else None
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=before, after=after)
    if unread:  # nor in the repeat of that read
        _spawns(monkeypatch, fake, lambda kind, _n, _s: CRASHED if kind == "list" else None)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and len(_writes(fake)) == 1 and _records()[0].state == backup.OPEN
    assert f"holds at 0x{HP:08X}" in _message(out) and "going to write there" in _message(out)
    assert fake.board.read(BESIDE, 3) == b"log"


@pytest.mark.parametrize("now", [NOW, NOW_2])
def test_the_same_program_again_goes_on_after_a_change(tmp_path, monkeypatch, now):
    """The list sectors hold the new data already before the first round, so they prove nothing."""
    fake = JLink(monkeypatch, board=_board(*now), before=_log_once())
    out = _run(tmp_path, monkeypatch, now, app=M55_HP)
    assert out[0] == 0 and _kinds(fake) == TWO_ROUNDS


def test_new_data_is_seen_when_another_sector_of_the_list_is_missing(tmp_path, monkeypatch):
    new = _planned(tmp_path, monkeypatch, LONG, THEN_2)
    hidden, log = _hidden_write(ROW[1], new=new), _log_once()

    def before(*a):
        hidden(*a)
        log(*a)

    def after(n, script, _board, _text):
        for name, path, address, _size in parse(script):
            if n == 4 and name == "savebin" and address == LOW:
                flash_boot_list.Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*LONG), before=before, after=after)
    said = _stopped(_run(tmp_path, monkeypatch, THEN_2), fake, ["read", "list", "read"])
    assert f"holds at 0x{ROW[1]:08X} what" in said


def test_a_list_that_was_never_read_is_not_the_reason(tmp_path, monkeypatch):
    """The data beside the program changes and changes back. Without bytes of the list the write
    session did not check it, so a list that is missing again proves nothing."""
    old = _board(*NOW_2).read(BESIDE, 3)

    def after(_n, script, board, _text):
        if "loadbin" in script:
            board.poke(BESIDE, old)
        for name, path, _address, _size in parse(script):
            if name == "savebin" and "list-" in path:
                flash_boot_list.Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once(), after=after)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and len(_writes(fake)) == 2


# ── two reads that are not the same ─────────────────────────────────────────


def test_the_same_program_again_after_one_right_and_one_wrong_read(tmp_path, monkeypatch):
    """The last sector was read right, then wrong, and in the second round right again. It has the
    new data all the time, so nothing shows that a write started."""
    low, last = _change(LONG_START + 0x30, FF[:4], 1), _change(CRC, ZERO, 2)
    fake = JLink(monkeypatch, board=_board(*LONG), before=_log_once(),
                 after=lambda *a: low(*a) or last(*a))
    out = _run(tmp_path, monkeypatch, LONG, app=M55_HP)
    assert out[0] == 0 and _block(out)["state"] == "ok", _message(out)
    assert [ROW[1] in _checked(s) for s in _writes(fake)] == [False, True]


def _each_read_is_wrong(address):
    """Another wrong word in every read. The board has the right one."""
    count = []

    def after(n, script, board, text):
        count.append(1)
        return _change(address, bytes([len(count), 0, 0, 0]), 0)(n, script, board, text)

    return after


@pytest.mark.parametrize("log", [False, True])
def test_reads_that_are_all_wrong_do_not_stop_the_flash(tmp_path, monkeypatch, log):
    """The board stays unchanged. tan asks, and compares only what the write keeps. `log`: with a
    second round, because the data beside the program changes."""
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_each_read_is_wrong(CRC),
                 before=_log_once() if log else None)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _block(out)["state"] in ("damaged", "unreadable")
    assert _kinds(fake) == ["read", "list", *(["read", "write"] if log else []), *FULL]
    assert all(_checked(s) == [HP, ROW[0]] for s in _writes(fake))
    assert _records()[0].boot_list and ROW[1] not in dict(_records()[0].boot_list)


def test_a_log_in_the_start_of_a_damaged_long_package(tmp_path, monkeypatch):
    """The program on the board writes there all the time."""
    count = []

    def before(_n, _script, board):
        count.append(1)
        board.poke(LONG_START + 0x40, bytes([len(count)]))

    fake = JLink(monkeypatch, board=_board(*LONG), before=before)
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _block(out)["state"] != "ok" and len(_writes(fake)) == 1
    assert _checked(_writes(fake)[0]) == [HP, ROW[1]]


def test_a_hidden_write_is_seen_after_two_different_reads(tmp_path, monkeypatch):
    """The sector is not compared, but tan knows both reads of it, and neither was the new data."""
    new = _planned(tmp_path, monkeypatch, NOW_2, THEN_2)
    hidden, log = _hidden_write(ROW[1], new=new), _log_once()

    def before(*a):
        hidden(*a)
        log(*a)

    fake = JLink(
        monkeypatch, board=_board(*NOW_2), before=before, after=_each_read_is_wrong(CRC))
    # The third read of the list is right.
    fake.after = lambda n, *a, wrong=fake.after: wrong(n, *a) if n < 2 else None
    said = _stopped(_run(tmp_path, monkeypatch, THEN_2), fake, ["read", "list", "read"])
    assert f"holds at 0x{ROW[1]:08X} what" in said


def test_a_good_new_list_may_have_0xff(tmp_path, monkeypatch):
    """Its checksum and signatures show that it was written completely."""
    new = _board(DEVICE, replace(MIDDLE, name=b"blank", image=b"\xff" * 8000), MIDDLE, M55_HP)
    changed = [(at, bytes(new.sectors[at])) for at in new.sectors if at >= HP + SECTOR]
    assert FF * 8 in new.read(ROW[0], SECTOR) and FF not in new.read(ROW[1], SECTOR)
    fake = JLink(monkeypatch, board=_board(*LONG), before=_log_once(*changed, at=HP + SECTOR))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _block(out)["state"] == "ok", out
    assert _kinds(fake) == ["read", "list", "read", "write", *FULL]


def test_a_list_that_is_short_now_is_compared_without_the_sector_below_it(tmp_path, monkeypatch):
    """The second round reads the start of the long package again, but the new list does not use it."""
    new = _board(*NOW)
    changed = [(at, bytes(new.sectors[at])) for at in ROW]
    fake = JLink(monkeypatch, board=_board(*LONG), before=_log_once(*changed, at=ROW[0]))
    out = _run(tmp_path, monkeypatch, THEN)
    assert out[0] == 0 and _block(out)["state"] == "ok"
    assert [_checked(s) for s in _writes(fake)] == [[HP, ROW[1], LOW, ROW[0]], [HP, ROW[1], ROW[0]]]


def test_an_error_in_tan_itself_does_not_stop_the_second_round(tmp_path, monkeypatch):
    calls, real = [], flash_boot_list.core.decode

    def broken(*a, **k):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("broken")
        return real(*a, **k)

    monkeypatch.setattr(flash_boot_list.core, "decode", broken)
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once())
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == TWO_ROUNDS and "RuntimeError" in _block(out)["reason"]


# ── the order of the write ──────────────────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="the fake app-gen-toc is a python shebang")
@pytest.mark.parametrize("used, order", [
    ([(int(combined.HE, 16), int(combined.HE, 16) + 1)], [combined.HP, combined.HE]),
    ([(int(combined.HP, 16), int(combined.HP, 16) + 1)], [combined.HE, combined.HP]),
    (None, [combined.HE, combined.HP]),
])
def test_a_program_at_a_new_place_is_written_first(tmp_path, monkeypatch, used, order):
    """One write of two programs. The boot list is always the last one."""
    monkeypatch.setattr(flash_boot_list.BootList, "used", lambda _self: used)
    out, _order, scripts = combined._confirmed(tmp_path, monkeypatch, atoc_unqueryable=True)
    assert out[0] == 0, out
    written = [c[2] for c in parse(scripts[0]) if c[0] == "loadbin"]
    assert written[:2] == [int(a, 16) for a in order] and written[2] == 0x8057C000


@pytest.mark.skipif(os.name == "nt", reason="the fake app-gen-toc is a python shebang")
@pytest.mark.parametrize("listed, first", [
    (combined.HE, combined.HP), (combined.HP, combined.HE), (None, combined.HE)])
def test_the_order_of_two_programs_comes_from_the_list_on_the_board(
        tmp_path, monkeypatch, listed, first):
    """The real list, decoded: it names a program at `listed`, or (`None`) it is damaged."""
    region = AtocRegion(0x80000000, 0x80578000, 0x80580000)
    monkeypatch.setattr(atoc_bytes, "REGION", region)
    at = int(listed or combined.HP, 16)
    old = atoc_bytes.Prog(b"old", 0x43, address=at)
    image = atoc_bytes.memory(atoc_bytes.package(DEVICE, old)[0], old)
    board = Board()
    for base in range(0, len(image), SECTOR):
        board.sectors[region.mram_start + base] = bytearray(image[base : base + SECTOR])
    if listed is None:
        board.poke(region.end - 16, ZERO)
    monkeypatch.setattr(combined, "Board", lambda: board)
    rows = tmp_path / "sdk" / "metadata" / "e1m_modules"
    rows.mkdir(parents=True)
    (rows / "S.yaml").write_text(
        "schema_version: 2\nsilicon: alif:ensemble:e8\nmemory_map:\n"
        "  - { name: atoc, base: 0x80578000, size_kib: 32 }\n"
        "  - { name: mram_main, base: 0x80000000, size_kib: 5632 }\n", encoding="utf-8")
    out, _order, scripts = combined._confirmed(
        tmp_path, monkeypatch, combined.CONFIRMED.replace("0x6BA02477", "0x4C013477"),
        atoc_unqueryable=True)
    assert out[0] == 0, out
    assert _block(out)["state"] == ("ok" if listed else "damaged")
    written_at = [c[2] for c in parse(scripts[0]) if c[0] == "loadbin"]
    second = combined.HP if first == combined.HE else combined.HE
    assert written_at == [int(first, 16), int(second, 16), 0x8057C000]


@pytest.mark.parametrize("damaged", [False, True])
def test_the_order_comes_from_a_good_list_only(tmp_path, monkeypatch, damaged):
    seen, real = [], flash_boot_list.BootList.used
    monkeypatch.setattr(
        flash_boot_list.BootList, "used", lambda self: seen.append(real(self)) or seen[-1])
    board = _board(*NOW)
    if damaged:
        board.poke(CRC, ZERO)
    JLink(monkeypatch, board=board)
    assert _run(tmp_path, monkeypatch, THEN)[0] == 0
    if damaged:
        assert seen == [None]
    else:
        assert {(p.address, p.address + len(p.image)) for p in NOW if p.address} < set(seen[0])


# ── the pure parts ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("line, what", [
    ('verifybin C:\\a b\\atoc-80578000.bin 0x80578000', WHAT),
    ('verifybin "C:\\a b\\atoc-80578000.bin" 0x80578000', WHAT),
    ("verifybin /tmp/tan-sectors-x/old-80578000.bin 0x80578000", "The data beside the new program"),
    ("verifybin /tmp/atoc-80578000.bin/old-80010000.bin 0x80010000",
     "The data beside the new program"),
])
def test_the_message_names_what_was_compared(line, what):
    text = f"J-Link>h\nJ-Link>{line}\nVerify failed @ address 0x80578000.\nERROR: Verify failed.\n"
    assert what_changed(text) == what
    assert what_changed("") == "The data beside the new program"


def test_only_whole_blocks_that_were_not_0xff_before_count():
    was = bytearray(SECTOR)
    was[32:48] = FF
    now = bytearray(was)
    now[16:32] = now[64:80] = FF
    now[100:112] = FF[:12]
    now, blank = bytes(now), FF * 1024
    assert erased({HP: [bytes(was)]}, {HP: now, HE: blank}) == [HP + 16, HP + 64]
    assert erased({HP: [bytes(was), now]}, {HP: now}) == []  # one read had it already


def test_what_a_read_had_already_was_not_written():
    image = SectorImage(Region("app", HP, 2 * SECTOR), HP, b"a" * SECTOR + b"b" * SECTOR)
    a, b, c = (x * SECTOR for x in (b"a", b"b", b"c"))
    before = {HP: [c], HP + SECTOR: [c]}
    assert written(before, {HP: a, HP + SECTOR: b, HE: a}, [image]) == [HP, HP + SECTOR]
    assert written(before, {HP: b, HP + SECTOR: a}, [image]) == []
    assert written({HP: [a], HP + SECTOR: [c, b]}, {HP: a, HP + SECTOR: b}, [image]) == []


@pytest.mark.parametrize("start, end", [
    (0x10, 0x20), (0, 0x10), (SECTOR - 0x10, SECTOR), (0x10, SECTOR + 0x10)])
def test_only_the_bytes_of_the_image_count(start, end):
    """`start` and `end`: the image in its sectors. Everything beside it changes too."""
    size = SECTOR * (2 if end > SECTOR else 1)
    data = bytearray(b"o" * size)
    data[start:end] = b"n" * (end - start)
    image = SectorImage(Region("app", HP + start, end - start), HP, bytes(data))
    bases = range(0, size, SECTOR)

    def board(inside, beside, but=None):
        out = bytearray(beside * size)
        out[start:end] = inside * (end - start)
        if but is not None:
            out[but] = 0
        return {HP + at: bytes(out[at : at + SECTOR]) for at in bases}

    def reads(now):
        return {at: [part] for at, part in now.items()}

    every = [HP + at for at in bases]
    assert written(reads(board(b"o", b"o")), board(b"n", b"x"), [image]) == every
    assert written(reads(board(b"n", b"o")), board(b"n", b"x"), [image]) == []  # it was there before
    for edge in (start, end - 1):  # one byte of the image is not the new one
        hit = HP + edge - edge % SECTOR
        old, now = reads(board(b"o", b"o")), board(b"n", b"x", but=edge)
        assert written(old, now, [image]) == [at for at in every if at != hit]
        old, now = reads(board(b"n", b"o", but=edge)), board(b"n", b"x")
        assert written(old, now, [image]) == [hit]
