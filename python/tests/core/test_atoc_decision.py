# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: `nothing-lost` only when it is proven, `ask` for everything else."""
from __future__ import annotations

import random
from dataclasses import replace

import pytest

from core.atoc_bytes import (
    ALP_HE,
    ALP_HP,
    DEVICE,
    HP,
    REGION,
    Prog,
    memory,
    package,
    updated,
    writes_for,
)
from tan.core.atoc_decision import ASK, NOTHING_LOST, decide
from tan.core.atoc_table import AtocTable, parse_atoc, parse_package
from tan.core.setools_scratch import AtocReport

BASE = REGION.mram_start


def _table(*progs: Prog) -> AtocTable:
    return parse_atoc(memory(package(*progs)[0], *progs), BASE, REGION)


def _decide(resident, new, writes=None, report=None, before: AtocTable | None = None):
    data, own = package(*new)
    return decide(
        _table(*resident) if before is None else before,
        parse_package(data, REGION),
        writes_for(data, *new) if writes is None else writes,
        own if report is None else report,
    )


def test_a_new_version_in_the_same_slots_loses_nothing():
    result = _decide((DEVICE, ALP_HE, ALP_HP), (DEVICE, updated(ALP_HE), updated(ALP_HP)))
    assert (result.verdict, result.lost, result.overwritten) == (NOTHING_LOST, (), ())
    assert result.sentence == "Every program the board starts now is also in the new boot list."


def test_a_blank_board_loses_nothing():
    blank = parse_atoc(b"\xff" * (REGION.end - BASE), BASE, REGION)
    result = _decide((), (DEVICE, ALP_HE), before=blank)
    assert result.verdict == NOTHING_LOST and "no boot list" in result.sentence


def test_a_program_missing_from_the_new_list_is_lost_but_its_bytes_stay():
    result = _decide((DEVICE, ALP_HE, ALP_HP), (DEVICE, ALP_HE))
    assert (result.verdict, result.lost, result.overwritten) == (ASK, ("ALP-HP",), ())
    assert "ALP-HP (not in the new list)" in result.sentence


def test_a_lost_program_inside_a_written_sector_is_also_overwritten():
    near = replace(ALP_HP, address=ALP_HE.address + 0x3000)  # the same 16 KiB sector
    result = _decide((DEVICE, ALP_HE, near), (DEVICE, ALP_HE))
    assert (result.lost, result.overwritten) == (("ALP-HP",), ("ALP-HP",))


def test_a_kept_program_whose_image_this_write_erases_is_overwritten():
    near = replace(ALP_HP, address=ALP_HE.address + 0x3000)
    new = (DEVICE, ALP_HE, near)
    data, _ = package(*new)
    result = _decide(new, new, writes=writes_for(data, ALP_HE))
    assert (result.verdict, result.lost, result.overwritten) == (ASK, (), ("ALP-HP",))
    assert "erases the stored program of: ALP-HP" in result.sentence


def test_a_kept_program_may_stay_unwritten_only_when_it_is_the_same_program():
    new = (DEVICE, updated(ALP_HE), ALP_HP)
    data, _ = package(*new)
    writes = writes_for(data, updated(ALP_HE))
    assert _decide((DEVICE, ALP_HE, ALP_HP), new, writes=writes).verdict == NOTHING_LOST
    result = _decide((DEVICE, ALP_HE, updated(ALP_HP)), new, writes=writes)
    assert result.verdict == ASK and "does not contain the program ALP-HP" in result.sentence


@pytest.mark.parametrize(
    "now, then, why",
    [
        (ALP_HE, replace(ALP_HE, flags=0x42), "another core"),
        (ALP_HE, replace(ALP_HE, address=HP), "another address"),
        (ALP_HE, replace(ALP_HE, flags=0x03), "another way"),
        (DEVICE, replace(DEVICE, image=DEVICE.image[::-1]), "configuration is different"),
    ],
)
def test_the_same_name_with_other_properties_is_a_loss(now, then, why):
    result = _decide((now,), (then,))
    assert (result.verdict, result.lost) == (ASK, (now.name.decode(),))
    assert why in result.sentence


def test_adding_a_program_moves_the_device_data_which_is_asked_about_but_not_a_loss():
    result = _decide((DEVICE, ALP_HE), (DEVICE, ALP_HE, ALP_HP))
    assert (result.verdict, result.lost, result.overwritten) == (ASK, (), ())
    assert "DEVICE configuration at another address" in result.sentence


def test_a_device_entry_that_is_left_out_is_lost():
    assert _decide((DEVICE, ALP_HE), (ALP_HE,)).lost == ("DEVICE",)


@pytest.mark.parametrize(
    "name", [b"MCUBOOT-", b"BOOTLOAD", b"A32_APP", b"HP_APP", b"HE_APP", b"APP-SLOT", b"alp-he"]
)
def test_an_unknown_name_is_never_judged_even_when_nothing_changes(name):
    prog = replace(ALP_HE, name=name)
    result = _decide((DEVICE, prog), (DEVICE, prog))
    assert result.verdict == ASK and name.decode() in result.sentence


@pytest.mark.parametrize(
    "prog, why",
    [
        (replace(ALP_HE, address=None, flags=0x63, load=0x98000000), "copied to RAM"),
        (replace(ALP_HE, flags=0xC3, encrypted=1), "encrypted"),
        (replace(ALP_HE, address=None, flags=0x73, load=0x98000000, entry_size=50), "compressed"),
        (replace(ALP_HE, flags=0x143), "started later"),
        (replace(ALP_HE, flags=0x03), "start options"),
        (replace(ALP_HE, flags=0x243), "start options"),
        (replace(ALP_HE, flags=0x42), "not on the core"),
        (replace(ALP_HE, flags=0x4F), "not on the core"),
        (replace(ALP_HE, kind=5), "not on the core"),
        (replace(ALP_HE, key_certs=0), "not signed"),
        (replace(DEVICE, flags=0x4F), "DEVICE entry has values"),
        (replace(DEVICE, kind=4), "DEVICE entry has values"),
    ],
)
def test_an_entry_tan_cannot_judge_is_asked_about_even_when_nothing_changes(prog, why):
    result = _decide((prog,), (prog,))
    assert (result.verdict, result.lost) == (ASK, ())
    assert why in result.sentence


def test_duplicate_names_are_asked_about():
    twin = replace(ALP_HE, address=HP)
    result = _decide((ALP_HE, twin), (ALP_HE,))
    assert (result.verdict, result.lost) == (ASK, ("ALP-HE",))
    assert "(None)" not in result.sentence
    assert "same name twice" in _decide((ALP_HE,), (ALP_HE, twin)).sentence


def test_two_new_programs_on_one_core_are_asked_about():
    other = replace(ALP_HP, name=b"m55_he", flags=0x43)
    assert "one core" in _decide((ALP_HE,), (ALP_HE, other)).sentence


@pytest.mark.parametrize("state", ["damaged", "unknown-format", "unreadable", "ok", "surprise"])
def test_any_board_state_but_a_good_or_blank_list_is_asked_about(state):
    result = _decide((), (DEVICE, ALP_HE), before=AtocTable(state, "some reason"))
    assert result.verdict == ASK and "some reason" in result.sentence


@pytest.mark.parametrize("blank", [False, True])
def test_a_package_that_disagrees_with_its_own_map_is_not_judged(blank):
    new = (DEVICE, ALP_HE)
    _, own = package(*new)
    before = AtocTable("empty") if blank else None
    for report in (
        AtocReport(),
        replace(own, entries=own.entries[::-1]),
        replace(own, entries=(own.entries[0], ("ALP-HE", "0x80000000"))),
        replace(own, entries=(own.entries[0], ("ALP-HE", "junk"))),
        replace(own, package_size=None),
        replace(own, package_size=own.package_size + 16),
    ):
        result = _decide(new, new, report=report, before=before)
        assert result.verdict == ASK and "app-package-map.txt" in result.sentence


@pytest.mark.parametrize("blank", [False, True])
def test_the_new_package_must_be_readable_and_completely_written(blank):
    before = AtocTable("empty") if blank else _table(DEVICE, ALP_HE)
    data, own = package(DEVICE, ALP_HE)
    new = parse_package(data, REGION)
    good = writes_for(data, ALP_HE)
    assert decide(before, new, good, own).verdict == NOTHING_LOST
    for table in (AtocTable("damaged"), AtocTable("empty"), AtocTable("ok")):
        assert decide(before, table, good, own).verdict == ASK
    start = REGION.end - len(data)
    for writes in (
        [], [(start, 0)], [(-1, 5), *good], [good[0]], [good[0], (start + 1, len(data) - 1)],
        [good[0], (start, len(data) - 1)], [*good, (start - 1, 1)],
    ):
        assert decide(before, new, writes, own).verdict == ASK, writes


def test_a_new_package_with_a_wrong_stored_hash_is_not_judged():
    bad = replace(DEVICE, digest=b"\x11" * 32)
    assert "signed hash" in _decide((bad,), (bad,)).sentence


def test_ranges_already_rounded_to_sectors_give_the_same_answer():
    new = (DEVICE, ALP_HE)
    data, _ = package(*new)
    start = REGION.end - len(data)
    rounded = [(ALP_HE.address, 0x4000), (start - start % 0x4000, start % 0x4000 + len(data))]
    assert _decide(new, new, writes=rounded).verdict == NOTHING_LOST


def test_damaged_boards_never_lose_nothing():
    """Any changed byte in the board's package: never `nothing-lost` unless the parser still
    reads the very same programs (the change was in a signature or in padding)."""
    rng = random.Random(3)
    data, own = package(DEVICE, ALP_HE)
    new = parse_package(data, REGION)
    whole = memory(data, ALP_HE)
    good = parse_atoc(whole, BASE, REGION)
    facts = [replace(e, image_matches=None, signed_hash="") for e in good.entries]
    for _ in range(400):
        broken = bytearray(whole)
        for _ in range(rng.randrange(1, 5)):
            broken[rng.randrange(len(whole) - len(data), len(whole))] = rng.randrange(256)
        table = parse_atoc(bytes(broken), BASE, REGION)
        if decide(table, new, writes_for(data, ALP_HE), own).verdict == NOTHING_LOST:
            assert [replace(e, image_matches=None, signed_hash="") for e in table.entries] == facts
        noise = parse_atoc(rng.randbytes(len(whole)), BASE, REGION)
        assert decide(noise, new, writes_for(data, ALP_HE), own).verdict == ASK
