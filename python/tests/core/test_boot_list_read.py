# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: where `tan probe boot-list` may read, and which region it takes."""
from __future__ import annotations

import struct

import pytest

from tan.core import boot_list_read as br
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tests.core.atoc_bytes import ALP_HE, REGION, package

ROW = REGION.end - REGION.atoc_start


def rows(atoc=0x80038000, atoc_kib=32, mram=0x80000000, kib=256):
    return [{"name": "atoc", "base": atoc, "size_kib": atoc_kib},
            {"name": "mram_main", "base": mram, "size_kib": kib}]


def trailer(start, size):
    return struct.pack("<4I", 0, 0, start, size)


def test_equal_modules_share_one_region():
    assert br.board_region({"A": rows(), "B": rows()}) == REGION


@pytest.mark.parametrize("maps,text", [
    ({}, "no E1M AEN module"),
    ({"A": rows(), "B": rows(atoc=0x8003C000, atoc_kib=16)}, "A, B keep the boot list"),
    ({"A": None}, "memory_map"),
    ({"A": rows(atoc=0x50038000, mram=0x50000000)}, "0x50000000"),
    ({"A": rows(atoc=0x50038000, mram=0x4FFFF000, kib=260)}, "0x50000000"),  # only partly inside
])
def test_a_region_tan_must_not_choose_or_read(maps, text):
    with pytest.raises(AtocRegionError, match=text):
        br.board_region(maps)


def test_the_range_of_a_real_package():
    data, _report = package(ALP_HE)
    start = REGION.end - len(data)
    assert start > REGION.atoc_start
    assert br.read_range(data[-16:], REGION) == (REGION.atoc_start, ROW)  # never less than the row
    assert br.read_range(trailer(0x80010000, 0x30000), REGION) == (0x80010000, 0x30000)
    assert br.read_range(trailer(0x80010002, 0x2FFFE), REGION) == (0x80010000, 0x30000)


@pytest.mark.parametrize("start,size", [
    (0, 0), (0xFFFFFFFF, 0xFFFFFFFF), (0x7FFFFFFC, 0x40004), (0x50000000, 0x30040000),
    (0x80010000, 0x10000), (REGION.end, 0)])
def test_a_range_that_does_not_fit_is_not_read(start, size):
    assert br.read_range(trailer(start, size), REGION) == (REGION.atoc_start, ROW)


def test_the_trailer_must_be_the_same_three_times():
    a, b = trailer(1, 2), trailer(1, 3)
    assert br.same_list(a, b"x" * 40 + a, a)
    assert not br.same_list(b, b"x" * 40 + a, a)
    assert not br.same_list(a, b"x" * 40 + b, a)
    assert not br.same_list(a, b"x" * 40 + a, b)


def test_the_address_of_the_trailer():
    assert br.trailer_address(AtocRegion(0x80000000, 0x80578000, 0x80580000)) == 0x8057FFF0
