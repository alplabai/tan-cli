# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: the boot-list region comes from the SoM memory map, cross-checked."""
from __future__ import annotations

import pytest

from tan.core.atoc_region import AtocRegion, AtocRegionError, app_slots, atoc_region, check_package_end

ATOC = {"name": "atoc", "base": 0x20038000, "size_kib": 32}
MRAM = {"name": "mram_main", "base": 0x20000000, "size_kib": 256}


def test_the_region_is_read_from_the_two_rows():
    region = atoc_region([{"name": "storage", "base": 1, "size_kib": 1}, ATOC, MRAM])
    assert region == AtocRegion(0x20000000, 0x20038000, 0x20040000)


@pytest.mark.parametrize(
    "rows",
    [
        None,
        {},
        [],
        [ATOC],
        [MRAM],
        [ATOC, ATOC, MRAM],
        [{**ATOC, "size_kib": True}, MRAM],
        [{**ATOC, "size_kib": 0}, MRAM],
        [{**ATOC, "base": "0x20038000"}, MRAM],
        [{**ATOC, "size_kib": 16}, MRAM],
        [ATOC, {**MRAM, "size_kib": 512}],
        [{**ATOC, "base": 0x1FFF8000, "size_kib": 288}, MRAM],
    ],
)
def test_missing_malformed_or_disagreeing_rows_are_refused(rows):
    with pytest.raises(AtocRegionError):
        atoc_region(rows)


def test_a_new_package_must_end_where_the_region_ends():
    region = atoc_region([ATOC, MRAM])
    check_package_end(region, 0x2003F000, 0x1000)
    check_package_end(region, 0x20030000, 0x10000)  # may start below the atoc row
    for start, size in ((0x2003F000, 0xFF0), (0x2003F010, 0x1000), (0x20040000, 0), (0, 0x20040000)):
        with pytest.raises(AtocRegionError):
            check_package_end(region, start, size)


HE_SLOT = {"name": "he_slot0", "base": 0x20010000, "size_kib": 64, "accessible_from": ["m55_he"]}
HP_SLOT = {"name": "hp_slot0", "base": 0x20020000, "size_kib": 64, "accessible_from": ["m55_hp"]}
BOOT = {"name": "mcuboot", "base": 0x20000000, "size_kib": 64, "accessible_from": ["m55_he"]}


def test_each_core_has_its_own_slot_and_the_bootloader_row_is_never_one():
    assert app_slots([BOOT, HE_SLOT, HP_SLOT, ATOC, MRAM]) == {
        "M55_HE": (0x20010000, 0x20020000), "M55_HP": (0x20020000, 0x20030000)
    }
    assert app_slots([BOOT, ATOC, MRAM]) == {}


@pytest.mark.parametrize(
    "rows",
    [
        [HE_SLOT, HE_SLOT, ATOC, MRAM],
        [{**HE_SLOT, "accessible_from": ["m55_he", "m55_hp"]}, ATOC, MRAM],
        [{**HE_SLOT, "accessible_from": ["m55_hp"]}, ATOC, MRAM],
        [{**HE_SLOT, "size_kib": None}, ATOC, MRAM],
        [{**HE_SLOT, "size_kib": 128}, HP_SLOT, ATOC, MRAM],
        [BOOT, {**HE_SLOT, "base": 0x20000000}, ATOC, MRAM],
        [{**HE_SLOT, "base": 0x20030000}, ATOC, MRAM],
        [{**HE_SLOT, "base": 0x10000000}, ATOC, MRAM],
        [HE_SLOT, ATOC],
        [{**HE_SLOT, "base": 0x20040000}, ATOC, MRAM],
        [{**BOOT, "size_kib": "64"}, HE_SLOT, ATOC, MRAM],
        [{"name": "storage"}, HE_SLOT, ATOC, MRAM],
        ["storage", HE_SLOT, ATOC, MRAM],
    ],
)
def test_rows_that_do_not_prove_a_slot_of_its_own_are_refused(rows):
    with pytest.raises(AtocRegionError):
        app_slots(rows)
