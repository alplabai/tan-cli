# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the pure functions that keep the bytes beside an image."""
from __future__ import annotations

import pytest

from tan.core.flow_d_report import SECTOR_BYTES as S
from tan.core.flow_d_report import SectorOverlapError
from tan.core.sector_pad import (
    DIFFERENT, LOOKS_ERASED, SAME, Difference, Region, SectorPadError, build_sector_image,
    compare_sectors, edge_sectors, judge_saved_sector, whole_sectors,
)

BASE = 0x80000000
MRAM = (BASE, 5767168)
END = BASE + 5767168
OLD = bytes(i % 251 for i in range(S))  # no 0xFF anywhere


def _r(address, size, name="app"):
    return Region(name, address, size)


# ── edge sectors ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "address, size, edges",
    [
        (BASE, 1, [BASE]),
        (BASE + S - 1, 1, [BASE]),
        (BASE, S, []),
        (BASE, 3 * S, []),
        (BASE + 0x10, 0x20, [BASE]),  # inside one sector: head and tail edge at once
        (BASE + 0x10, S - 0x10, [BASE]),
        (BASE, S + 1, [BASE + S]),
        (BASE + S - 1, 2, [BASE, BASE + S]),
        (BASE + 8, 3 * S, [BASE, BASE + 3 * S]),  # the two sectors between are full
        (END - 0x100, 0x100, [END - S]),
        (END - S, S, []),
    ],
)
def test_only_partly_covered_sectors_are_edges(address, size, edges):
    assert edge_sectors([_r(address, size)], MRAM) == edges


def test_the_edges_of_several_images_are_sorted_and_adjacent_sectors_are_allowed():
    assert edge_sectors([_r(BASE + S, 5, "b"), _r(BASE, 5, "a")]) == [BASE, BASE + S]
    assert edge_sectors([]) == edge_sectors([], MRAM) == []


def test_images_in_one_sector_are_refused_with_the_existing_code():
    with pytest.raises(SectorOverlapError, match="the a write and the b write share") as err:
        edge_sectors([_r(BASE, 16, "a"), _r(BASE + 0x2000, 16, "b")])
    assert err.value.code == "flash.write-sector-overlap"


@pytest.mark.parametrize("address", [END - 1, END, BASE - 1])
def test_a_known_mram_size_is_an_extra_check(address):
    region = _r(address, 2)
    with pytest.raises(SectorPadError, match="outside MRAM"):
        edge_sectors([region], MRAM)
    assert edge_sectors([region])  # an unknown size does not refuse


@pytest.mark.parametrize("address, size", [(BASE, 0), (-1, 4), (0xFFFFFFFF, 2)])
def test_an_impossible_image_is_refused(address, size):
    with pytest.raises(SectorPadError):
        edge_sectors([_r(address, size)])


def test_the_last_bytes_of_the_address_space_are_allowed():
    assert edge_sectors([_r(0xFFFFFFFF, 1)]) == [0x100000000 - S]


# ── the whole-sector file ───────────────────────────────────────────────────


def test_one_byte_keeps_every_other_byte():
    built = build_sector_image(_r(BASE + 5, 1), b"\xaa", {BASE: OLD})
    assert built.address == BASE
    assert built.data == OLD[:5] + b"\xaa" + OLD[6:]


def test_an_exact_fit_needs_no_old_bytes():
    assert build_sector_image(_r(BASE, S), b"\x11" * S, {}).data == b"\x11" * S


def test_head_and_tail_come_from_their_own_sectors():
    data = b"\x11" * (2 * S)
    tail = bytes(reversed(OLD))
    built = build_sector_image(_r(BASE + 16, len(data)), data, {BASE: OLD, BASE + 2 * S: tail})
    assert built.data == OLD[:16] + data + tail[16:]


def test_the_last_sector_of_mram():
    built = build_sector_image(_r(END - 4, 4), b"\x01\x02\x03\x04", {END - S: OLD})
    assert whole_sectors(built.region) == (END - S, END)
    assert built.data == OLD[:-4] + b"\x01\x02\x03\x04"


@pytest.mark.parametrize("old, why", [
    ({}, "missing"),
    ({BASE: OLD[:-1]}, "wrong length: 16383 instead of 16384"),
    ({BASE: OLD + b"\0"}, "wrong length: 16385 instead of 16384"),
])
def test_old_bytes_are_never_guessed(old, why):
    with pytest.raises(SectorPadError, match=why):
        build_sector_image(_r(BASE, 1), b"\x00", old)


def test_an_image_of_another_length_than_planned_is_refused():
    with pytest.raises(SectorPadError, match="3 bytes, but 4 were planned"):
        build_sector_image(_r(BASE, 4), b"\x00" * 3, {BASE: OLD})


# ── after the write, and at a later run ─────────────────────────────────────
# The image covers 0x108..0x20C, so both ends lie inside a 16-byte block.

IMAGE = _r(BASE + 0x108, 0x104)
FF = b"\xff"


def _with(data, *changes):
    out = bytearray(data)
    for offset, new in changes:
        out[offset : offset + len(new)] = new
    return bytes(out)


#: (changes on the board, erased, other, rerun result)
PADDING_ROWS = {
    "nothing": ([], (0, None), (0, None), SAME),
    "one aligned block": ([(0x40, FF * 16)], (16, 0x40), (0, None), LOOKS_ERASED),
    "16 bytes across two blocks": ([(0x48, FF * 16)], (0, None), (16, 0x48), DIFFERENT),
    "15 bytes of a block": ([(0x40, FF * 15)], (0, None), (15, 0x40), DIFFERENT),
    "short piece before the image": ([(0x100, FF * 8)], (8, 0x100), (0, None), LOOKS_ERASED),
    "short piece after the image": ([(0x20C, FF * 4)], (4, 0x20C), (0, None), LOOKS_ERASED),
    "part of a short piece": ([(0x20C, FF * 3)], (0, None), (3, 0x20C), DIFFERENT),
    "zeros": ([(0x40, b"\0" * 16)], (0, None), (16, 0x40), DIFFERENT),
    "one other byte": ([(0x3000, b"\xfe")], (0, None), (1, 0x3000), DIFFERENT),
    "erased and other": (
        [(0x20, b"\xfe"), (0x40, FF * 32), (0x3FF0, FF * 16)], (48, 0x40), (1, 0x20), LOOKS_ERASED,
    ),
    "all of it": ([(0, FF * 0x108), (0x20C, FF * (S - 0x20C))], (S - 0x104, 0), (0, None),
                  LOOKS_ERASED),
}


def _diff(row):
    count, offset = row
    return Difference(count, None if offset is None else BASE + offset)


@pytest.mark.parametrize("row", PADDING_ROWS.values(), ids=PADDING_ROWS.keys())
def test_padding_after_a_write_and_at_a_later_run(row):
    changes, erased, other, later = row
    planned = build_sector_image(IMAGE, b"\x22" * IMAGE.size, {BASE: OLD})
    result = compare_sectors(planned, _with(planned.data, *changes))
    assert (result.image, result.erased, result.other) == (Difference(), _diff(erased), _diff(other))
    assert result.ok is (erased[0] == 0)
    assert judge_saved_sector(BASE, OLD, _with(OLD, *changes), IMAGE) == later


def test_a_changed_image_byte_fails_the_compare_even_when_it_is_0xff():
    planned = build_sector_image(IMAGE, b"\x22" * IMAGE.size, {BASE: OLD})
    result = compare_sectors(planned, _with(planned.data, (0x120, FF * 16), (0x20B, b"\0")))
    assert result.image == Difference(17, BASE + 0x120)
    assert result.erased == result.other == Difference()
    assert not result.ok


def test_image_and_padding_of_one_block_are_reported_apart():
    planned = build_sector_image(IMAGE, b"\x22" * IMAGE.size, {BASE: OLD})
    result = compare_sectors(planned, _with(planned.data, (0x100, FF * 16)))
    assert result.erased == Difference(8, BASE + 0x100)
    assert result.image == Difference(8, BASE + 0x108)


def test_padding_that_was_already_erased_is_not_newly_erased():
    old = _with(OLD, (0x40, FF * 16))
    assert judge_saved_sector(BASE, old, old, IMAGE) == SAME
    almost = _with(OLD, (0x40, FF * 15))  # one byte of real data was left in the block
    assert judge_saved_sector(BASE, almost, old, IMAGE) == LOOKS_ERASED


def test_the_changes_of_head_and_tail_sectors_are_added_up():
    region = _r(BASE + 0x20, 2 * S)
    planned = build_sector_image(region, b"\x22" * (2 * S), {BASE: OLD, BASE + 2 * S: OLD})
    board = _with(planned.data, (0, FF * 16), (2 * S + 0x20, FF * 16), (3 * S - 1, b"\xfe"))
    result = compare_sectors(planned, board)
    assert result.erased == Difference(32, BASE)
    assert result.other == Difference(1, BASE + 3 * S - 1)


def test_a_later_run_judges_only_padding():
    changed = _with(OLD, (0x108, FF * 0x104))
    assert judge_saved_sector(BASE, OLD, changed, IMAGE) == SAME


@pytest.mark.parametrize("sector", [0, 2])
def test_a_later_run_judges_each_edge_of_a_long_image(sector):
    region = _r(BASE + 0x20, 2 * S)
    address = BASE + sector * S
    # Offset 0 is padding only in the head sector, the last block only in the tail sector.
    head = judge_saved_sector(address, OLD, _with(OLD, (0, FF * 16)), region)
    tail = judge_saved_sector(address, OLD, _with(OLD, (S - 16, FF * 16)), region)
    assert (head, tail) == ((LOOKS_ERASED, SAME) if sector == 0 else (SAME, LOOKS_ERASED))


def test_a_short_read_is_refused():
    planned = build_sector_image(IMAGE, b"\x22" * IMAGE.size, {BASE: OLD})
    with pytest.raises(SectorPadError, match="16383 bytes instead of 16384"):
        compare_sectors(planned, planned.data[:-1])
    with pytest.raises(SectorPadError, match="16383 bytes instead of 16384"):
        judge_saved_sector(BASE, OLD, OLD[:-1], IMAGE)
