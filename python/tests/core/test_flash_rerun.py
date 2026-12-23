# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: which saved data belongs on the board after an interrupted flash."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from tan.core.flash_backup import DONE, KEPT, OPEN, Record, SavedSector
from tan.core.flash_rerun import (
    changed_ranges, data_beside, fill, find_missing, has_newer, judge_sector, sectors_of,
)
from tan.core.flow_d_report import SECTOR_BYTES as S
from tan.core.sector_pad import Region

BASE = 0x80010000
FF = b"\xff" * S
A, B, C = b"\x11" * S, b"\x22" * S, b"\x33" * S
#: The image of the old and of the new write: 0x100 bytes at 0x200 of the sector.
IMAGE = Region("app", BASE + 0x200, 0x100)
BESIDE = S - 0x100


def _record(old, *, name="r", image=IMAGE, state=OPEN, changed=(), planned=b""):
    return Record(
        path=Path(name), entry="e", created=name, state=OPEN, jlink_may_run=False, chip_id=None,
        probe_serial=None, usb_path=None, images=(image,), changed=tuple(changed),
        sectors=(SavedSector(BASE, old, hashlib.sha256(planned).hexdigest(), state),))


def _merged(board, *records, regions=(IMAGE,)):
    found = find_missing(BASE, board, regions, records)
    return fill(BASE, board, found), found


def _with(data, at, part):
    return data[:at] + part + data[at + len(part):]


# ── the board against the saved data ────────────────────────────────────────


def test_erased_data_comes_back_but_never_from_under_an_image():
    out, found = _merged(FF, _record(A))
    assert out == _with(A, 0x200, b"\xff" * 0x100)
    assert sum(len(m.data) for m in found) == BESIDE and found[0].address == BASE


def test_data_on_the_board_always_wins():
    board = _with(FF, 0x1000, b"\x77" * 0x20)
    out, _found = _merged(board, _record(A))
    assert out[0x1000:0x1020] == b"\x77" * 0x20
    assert out[0xFF0:0x1000] == b"\x11" * 0x10 and out[0x1020:] == A[0x1020:]


def test_a_block_with_one_byte_of_data_is_not_erased():
    board = _with(FF, 0x1005, b"\x00")
    out, _found = _merged(board, _record(A))
    assert out[0x1000:0x1010] == board[0x1000:0x1010]


@pytest.mark.parametrize("record", [
    _record(FF), _record(A, state=DONE), _record(A, state=KEPT), None])
def test_nothing_is_missing_without_open_data(record):
    assert find_missing(BASE, FF, [IMAGE], [record] if record else []) == []


def test_images_of_another_size_and_address():
    """The old image was larger: under it the record has a program that was to be replaced."""
    old = _record(A, image=Region("app", BASE + 0x200, 0x400))
    new = Region("app", BASE + 0x1008, 8)
    out, _found = _merged(FF, old, regions=(new,))
    assert out[:0x200] == A[:0x200] and out[0x200:0x600] == FF[:0x400]
    assert out[0x600:0x1008] == A[0x600:0x1008]
    assert out[0x1008:0x1010] == FF[:8] and out[0x1010:] == A[0x1010:]


def test_borders_that_are_not_on_16_bytes():
    image = Region("app", BASE + 0x205, 6)
    board = _with(FF, 0x205, b"\x99" * 6)  # the image itself says nothing about its neighbours
    out, _found = _merged(board, _record(A, image=image), regions=(image,))
    assert out == _with(A, 0x205, b"\x99" * 6)


# ── several records ─────────────────────────────────────────────────────────


def test_the_newest_real_data_wins_and_the_other_is_named():
    old, new = _record(A, name="old"), _record(B, name="new")
    out, found = _merged(FF, old, new)
    assert out[:0x200] == B[:0x200]
    assert {m.record.path.name for m in found} == {"new"} and found[0].others == (old,)


def test_a_record_that_saw_only_0xff_never_wins():
    out, found = _merged(FF, _record(A, name="old"), _record(FF, name="new"))
    assert out[:0x200] == A[:0x200] and found[0].others == ()


def test_each_block_has_its_own_winner():
    half = _with(B, 0x2000, FF[0x2000:])
    out, _found = _merged(FF, _record(A), _record(half))
    assert out[0x1000:0x2000] == B[0x1000:0x2000] and out[0x2000:] == A[0x2000:]


# ── other data after a failed write ─────────────────────────────────────────


def test_changed_neighbours_come_back_only_where_the_failed_write_left_them():
    record = _record(A, changed=[(BASE + 0x1000, b"\x99" * 0x20)])
    board = _with(_with(A, 0x1000, b"\x99" * 0x20), 0x3000, b"\x77" * 0x10)
    out, found = _merged(board, record)
    assert [(m.address, len(m.data)) for m in found] == [
        (BASE + 0x1000, 0x10), (BASE + 0x1010, 0x10)]
    assert out == _with(A, 0x3000, b"\x77" * 0x10)


@pytest.mark.parametrize("later, back", [(b"\x99", A), (b"\x77", _with(A, 0x1000, b"\x77" * 0x10))])
def test_a_later_record_wins_unless_it_saw_the_damage(later, back):
    first = _record(A, name="first", changed=[(BASE + 0x1000, b"\x99" * 0x10)])
    out, _found = _merged(FF, first, _record(_with(A, 0x1000, later * 0x10), name="second"))
    assert out[0x1000:0x1010] == back[0x1000:0x1010]


def test_changed_data_that_is_back_is_not_missing():
    record = _record(A, changed=[(BASE + 0x1000, b"\x99" * 0x20)])
    assert find_missing(BASE, A, [IMAGE], [record]) == []


def test_a_new_value_that_a_program_wrote_later_is_not_missing():
    record = _record(A, changed=[(BASE + 0x1000, b"\x99" * 0x20)])
    board = _with(_with(A, 0x1000, b"\x77" * 0x10), 0x1010, b"\x99" * 0x10)
    assert [m.address for m in find_missing(BASE, board, [IMAGE], [record])] == [BASE + 0x1010]


@pytest.mark.parametrize("board, records, newer", [
    (FF, [_record(A)], False),
    (_with(FF, 0, A[:0x40]), [_record(A)], False),               # a part was not lost
    (_with(FF, 0, b"\x77" * 0x20), [_record(A)], True),          # a new header
    (_with(FF, 0x200, b"\x77" * 0x100), [_record(A)], False),    # the image
    (_with(FF, 0x40, b"\x99" * 0x10), [_record(A, changed=[(BASE + 0x40, b"\x99" * 0x10)])], False),
    # Where the copy had 0xFF, a program has written since.
    (_with(FF, 0x3000, b"\x77" * 0x10), [_record(_with(A, 0x3000, FF[:0x1000]))], True),
    # What the failed write left there is no data of a program.
    (_with(FF, 0x3000, b"\x99" * 0x10), [_record(
        _with(A, 0x3000, FF[:0x1000]), changed=[(BASE + 0x3000, b"\x99" * 0x10)])], False),
    # Two copies of different times for one sector.
    (FF, [_record(A, name="a"), _record(_with(B, 0x2000, FF[0x2000:]), name="b")], True),
    (FF, [_record(A, name="a"), _record(B, name="b")], False),
])
def test_old_data_is_never_mixed_with_newer_data(board, records, newer):
    missing = find_missing(BASE, board, [IMAGE], records)
    assert missing and has_newer(BASE, board, [IMAGE], records, missing) is newer


def test_the_ranges_of_changed_data():
    planned = _with(A + A, 0x200, b"\x55" * 0x100)
    board = _with(planned, 0x200, b"\x00" * 0x100)     # inside the image
    board = _with(board, 0x1008, b"\x99" * 0x10)       # two blocks that follow each other
    board = _with(board, 0x2000, b"\xff" * 0x10)       # erased: shows itself
    board = _with(board, S + 0x40, b"\x99")
    assert changed_ranges(planned, board, BASE, IMAGE) == [
        (BASE + 0x1000, board[0x1000:0x1020]), (BASE + S + 0x40, board[S + 0x40 : S + 0x50])]


# ── when a saved sector needs no attention any more ─────────────────────────


@pytest.mark.parametrize("board, regions, state", [
    (A, [IMAGE], DONE),
    (_with(A, 0x200, b"\x00" * 0x100), [IMAGE], DONE),       # only the image is another one
    (_with(A, 0x1000, b"\xff" * 0x10), [IMAGE], OPEN),       # a part is still lost
    (_with(A, 0x1000, b"\x99" * 0x10), [IMAGE], OPEN),
    (_with(A, 0x1000, b"\x99" * 0x10), [Region("n", BASE + 0x1000, 0x10)], KEPT),
    (_with(_with(A, 0x1000, b"\x99" * 0x10), 0x2000, b"\x99"), [Region("n", BASE + 0x1000, 0x10)],
     OPEN),
])
def test_the_state_after_a_good_compare(board, regions, state):
    assert judge_sector(_record(A), BASE, board, regions) == state


def test_the_planned_data_closes_the_sector_too():
    assert judge_sector(_record(A, planned=B), BASE, B, [IMAGE]) == DONE
    assert judge_sector(_record(_with(A, 0, FF[:0x10])), BASE, _with(A, 0, b"\1"), [IMAGE]) == DONE


def test_the_data_of_a_preview():
    assert len(data_beside(_record(A), [IMAGE])) == BESIDE
    assert data_beside(_record(FF), [IMAGE]) == set()
    assert data_beside(_record(A), [Region("n", BASE + S, 0x10)]) == set()
    assert sectors_of([Region("n", BASE + 0x10, S)]) == {BASE, BASE + S}
