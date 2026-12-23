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
    HE,
    HP,
    REGION,
    SLOTS,
    Prog,
    memory,
    package,
    updated,
    write,
    writes_for,
)
from tan.core import atoc_decision
from tan.core.atoc_decision import ASK, NOTHING_LOST, PlannedWrite, decide
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import AtocTable, parse_atoc, parse_package
from tan.core.setools_scratch import AtocReport

BASE = REGION.mram_start
SIZE = REGION.end - BASE
BLANK_LIST = (
    "The boot list area reads as blank, and tan cannot tell an empty board from a failed read."
)
TAN_HE = replace(updated(ALP_HE), name=b"m55_he")
TAN_HP = replace(updated(ALP_HP), name=b"m55_hp")


def _decide(resident, new, writes=None, report=None, before=None, image=None, read=None,
            slots=SLOTS, region=REGION, old_options=None, **options):
    """`resident` and `new` are programs; `image` is the whole MRAM as bytes, `read` the
    parts of it that were read (all of it by default)."""
    data, own = package(*new, **options)
    if image is None:
        image = memory(package(*resident, **(old_options or {}))[0], *resident)
    return decide(
        parse_atoc(image, BASE, REGION) if before is None else before,
        parse_package(data, REGION),
        writes_for(data, *new) if writes is None else writes,
        own if report is None else report,
        region,
        slots,
        [(BASE, image)] if read is None else read,
    )


def _with_bytes(image: bytes, address: int, data: bytes) -> bytes:
    offset = address - BASE
    return image[:offset] + data + image[offset + len(data):]


# ── normal re-flashes ───────────────────────────────────────────────────────


def test_a_new_version_in_the_same_slots_loses_nothing():
    result = _decide((DEVICE, ALP_HE, ALP_HP), (DEVICE, updated(ALP_HE), updated(ALP_HP)))
    assert (result.verdict, result.lost, result.overwritten) == (NOTHING_LOST, (), ())
    assert result.sentence == "Every program the board starts now is also in the new boot list."


def test_the_device_data_may_move_inside_the_package():
    result = _decide((DEVICE, ALP_HE), (DEVICE, updated(ALP_HE), ALP_HP))
    assert (result.verdict, result.lost) == (NOTHING_LOST, ())


def test_the_bench_name_and_the_tan_name_of_one_slot_are_a_normal_reflash():
    result = _decide((DEVICE, ALP_HE), (DEVICE, TAN_HE))
    assert (result.verdict, result.lost, result.replaced) == (
        NOTHING_LOST, (), (("ALP-HE", "m55_he"),)
    )
    assert "m55_he replaces ALP-HE" in result.sentence
    result = _decide((DEVICE, ALP_HE, ALP_HP), (DEVICE, updated(ALP_HE), TAN_HP))
    assert (result.verdict, result.replaced) == (NOTHING_LOST, (("ALP-HP", "m55_hp"),))


@pytest.mark.parametrize(
    "resident, new, options",
    [
        ((replace(ALP_HP, name=b"HP-APP"),), (TAN_HP,), {}),
        ((TAN_HE,), (ALP_HE,), {}),
        ((ALP_HE,), (replace(TAN_HE, flags=0x42),), {}),
        ((ALP_HE,), (replace(TAN_HE, address=HE + 0x4000),), {}),
        ((replace(ALP_HE, flags=0x143),), (replace(TAN_HE, flags=0x143),), {}),
        ((replace(ALP_HE, flags=0x03),), (replace(TAN_HE, flags=0x03),), {}),
        ((ALP_HE,), (TAN_HE,), {"slots": {}}),
        ((ALP_HE,), (TAN_HE,), {"slots": {"M55_HE": (HE - 0x4000, HP)}}),
        ((ALP_HE, ALP_HP), (TAN_HE,), {}),
        ((ALP_HE, replace(ALP_HP, name=b"m55_hp", flags=0x43)), (TAN_HE,), {}),
        ((ALP_HE,), (TAN_HE, replace(ALP_HP, flags=0x43)), {}),
    ],
)
def test_any_other_change_of_name_is_not_a_reflash(resident, new, options):
    result = _decide(resident, new, **options)
    assert result.verdict == ASK and result.lost and result.replaced == ()


def test_a_new_name_counts_as_a_loss_when_another_program_goes_too():
    assert _decide((ALP_HE, ALP_HP), (TAN_HE,)).lost == ("ALP-HE", "ALP-HP")


def test_an_entry_only_the_board_cannot_prove_is_named_as_such():
    result = _decide((replace(ALP_HE, key_certs=0),), (ALP_HE,))
    assert result.verdict == ASK and "ALP-HE is not signed with keys" in result.sentence


def test_a_replacing_program_must_be_written_completely():
    data, _ = package(TAN_HE)
    result = _decide((ALP_HE,), (TAN_HE,), writes=writes_for(data))
    assert (result.verdict, result.lost) == (ASK, ("ALP-HE",))


# ── a blank boot list (review point 1) ──────────────────────────────────────


@pytest.mark.parametrize("fill", [b"\x00", b"\xff"])
def test_a_blank_list_is_always_asked_about(fill):
    for new in ((DEVICE, ALP_HE), (ALP_HE,)):
        result = _decide((), new, image=fill * SIZE)
        assert (result.verdict, result.sentence) == (ASK, BLANK_LIST)


# ── what stops starting ─────────────────────────────────────────────────────


def test_a_program_missing_from_the_new_list_is_lost_but_its_bytes_stay():
    result = _decide((DEVICE, ALP_HE, ALP_HP), (DEVICE, ALP_HE))
    assert (result.verdict, result.lost, result.overwritten) == (ASK, ("ALP-HP",), ())
    assert "ALP-HP (not in the new list)" in result.sentence


def test_a_lost_program_inside_a_written_sector_is_also_overwritten():
    near = replace(ALP_HP, address=HE + 0x3000)  # the same 16 KiB sector
    result = _decide((DEVICE, ALP_HE, near), (DEVICE, ALP_HE))
    assert (result.lost, result.overwritten) == (("ALP-HP",), ("ALP-HP",))


def test_a_program_below_the_start_of_a_write_in_the_same_sector_is_overwritten():
    """The loader erases from the start of the sector, not from the start of the write."""
    high = replace(ALP_HE, address=HE + 0x2000)
    low = replace(ALP_HP, address=HE)
    result = _decide((high, low), (high,))
    assert (result.lost, result.overwritten) == (("ALP-HP",), ("ALP-HP",))


def test_a_kept_program_whose_image_this_write_erases_is_overwritten():
    near = replace(ALP_HP, address=HE + 0x3000)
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
    same_size = replace(ALP_HP, image=ALP_HP.image[::-1])
    for other in (updated(ALP_HP), same_size):
        result = _decide((DEVICE, ALP_HE, other), new, writes=writes)
        assert result.verdict == ASK and "does not contain the program ALP-HP" in result.sentence
    # The board's list names it, but the stored bytes are not that program.
    broken = memory(package(DEVICE, ALP_HE, ALP_HP)[0], ALP_HE)
    assert _decide((), new, writes=writes, image=broken).verdict == ASK


@pytest.mark.parametrize(
    "now, then, why",
    [
        (ALP_HE, replace(ALP_HE, flags=0x42), "another core"),
        (ALP_HE, replace(ALP_HE, address=HP), "another address"),
        (ALP_HE, replace(ALP_HE, flags=0x03), "another way"),
        (
            replace(ALP_HE, address=None, flags=0x63, load=0x98000000),
            replace(ALP_HE, address=None, flags=0x63, load=0x98000100),
            "another way",
        ),
        (DEVICE, replace(DEVICE, image=DEVICE.image[::-1]), "configuration is different"),
    ],
)
def test_the_same_name_with_other_properties_is_a_loss(now, then, why):
    result = _decide((now,), (then,))
    assert (result.verdict, result.lost) == (ASK, (now.name.decode(),))
    assert why in result.sentence


# ── DEVICE ──────────────────────────────────────────────────────────────────


def test_a_device_entry_that_is_left_out_is_lost():
    assert _decide((DEVICE, ALP_HE), (ALP_HE,)).lost == ("DEVICE",)


def test_a_device_entry_the_board_does_not_have_is_asked_about():
    result = _decide((ALP_HE,), (DEVICE, ALP_HE))
    assert result.verdict == ASK and "has no DEVICE configuration" in result.sentence


def test_the_device_content_must_match_its_hash_on_the_board_too():
    data, _ = package(DEVICE, ALP_HE)
    image = memory(data, ALP_HE)
    entry = parse_atoc(image, BASE, REGION).entries[0]
    broken = _with_bytes(image, entry.image_address, b"D")
    result = _decide((), (DEVICE, ALP_HE), image=broken)
    assert result.verdict == ASK and "DEVICE" in result.sentence


def test_device_data_outside_the_package_is_asked_about():
    away = replace(DEVICE, address=0x80034000)
    result = _decide((away, ALP_HE), (away, ALP_HE))
    assert result.verdict == ASK and "not inside the package" in result.sentence


# ── entries tan does not judge ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "name", [b"MCUBOOT-", b"BOOTLOAD", b"A32_APP", b"HP_APP", b"HE_APP", b"APP-SLOT", b"alp-he"]
)
def test_an_unknown_name_is_never_judged(name):
    prog = replace(ALP_HP, name=name)
    result = _decide((DEVICE, prog), (DEVICE, prog))
    assert result.verdict == ASK and name.decode() in result.sentence
    only_new = _decide((DEVICE, ALP_HE), (DEVICE, ALP_HE, prog))
    assert (only_new.verdict, only_new.lost) == (ASK, ()) and name.decode() in only_new.sentence
    only_board = _decide((DEVICE, ALP_HE, prog), (DEVICE, ALP_HE))
    assert (only_board.verdict, only_board.lost) == (ASK, (name.decode(),))


def test_the_known_names_are_exactly_these():
    assert atoc_decision._KNOWN_APPS == {
        "m55_he": "M55_HE", "m55_hp": "M55_HP",
        "ALP-HE": "M55_HE", "ALP-HP": "M55_HP", "HP-APP": "M55_HP",
    }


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


def test_other_keys_or_another_part_are_asked_about():
    new = (DEVICE, updated(ALP_HE))
    result = _decide((DEVICE, ALP_HE), (DEVICE, replace(updated(ALP_HE), key=b"other")))
    assert result.verdict == ASK and "ALP-HE is signed with other keys" in result.sentence
    result = _decide((replace(DEVICE, key=b"other"), ALP_HE), new)
    assert result.verdict == ASK and "DEVICE is signed with other keys" in result.sentence
    result = _decide((ALP_HE,), (replace(TAN_HE, key=b"other"),))
    assert result.verdict == ASK
    result = _decide((DEVICE, ALP_HE), new, old_options={"text": b"OTHER PART"})
    assert result.verdict == ASK and "another part" in result.sentence


# ── what the write touches (review points 3, 4 and 9) ───────────────────────


def test_left_over_bytes_inside_the_programs_own_slot_are_fine():
    image = memory(package(ALP_HE)[0], ALP_HE)
    image = _with_bytes(image, HE + 0x1000, b"the end of an older and larger build")
    assert _decide((), (updated(ALP_HE),), image=image).verdict == NOTHING_LOST


def test_a_program_may_grow_over_unlisted_bytes_in_its_own_slot_without_a_question():
    """Accepted on purpose: tan does not look at the rest of the slot, so nothing needs to
    be read there either, and no sentence may claim that it was checked."""
    image = _with_bytes(memory(package(ALP_HE)[0], ALP_HE), HE + 0x5000, b"left over")
    grown = replace(ALP_HE, image=b"n" * 0x6000)
    result = _decide((), (grown,), image=image, read=[])
    assert result.verdict == NOTHING_LOST and "slot" not in result.sentence


def test_a_slot_that_holds_another_program_than_the_list_names_is_asked_about():
    """Written later without a new boot list, or a flash that stopped half way: tan does not
    know what it would erase."""
    image = _with_bytes(memory(package(ALP_HE)[0], ALP_HE), HE + 0x20, b"another program")
    result = _decide((), (updated(ALP_HE),), image=image)
    assert result.verdict == ASK and "already in use" in result.sentence


def test_the_slot_of_a_core_the_board_does_not_start_must_be_read_and_blank():
    """A program in it may be started by the other core, or be waiting for its list entry."""
    new = (DEVICE, updated(ALP_HE), TAN_HP)
    image = memory(package(DEVICE, ALP_HE)[0], ALP_HE)
    assert _decide((), new, image=image).verdict == NOTHING_LOST
    for changes in (
        {"image": _with_bytes(image, HP + 0x40, b"unlisted program")},
        {"image": _with_bytes(image, HP + 0x3FFF, b"\xff")},
        {"image": image, "read": []},
        {"image": image, "read": [(BASE, image[: HP - BASE])]},
    ):
        result = _decide((), new, **changes)
        assert result.verdict == ASK and "already in use or was not read" in result.sentence


@pytest.mark.parametrize("address, used", [(HP - 0x100, HP - 0x200), (HE - 0x100, HE + 0x3000)])
def test_a_program_only_partly_in_the_slot_does_not_make_the_slot_its_own(address, used):
    now = replace(ALP_HE, address=address)
    image = memory(package(now)[0], now)
    assert _decide((), (now,), image=image).verdict == ASK  # its own old bytes are used
    data, _ = package(now)
    clean = memory(data)
    listed = parse_atoc(clean, BASE, REGION)
    assert _decide((), (now,), before=listed, image=clean).verdict == NOTHING_LOST
    result = _decide((), (now,), before=listed, image=_with_bytes(clean, used, b"unlisted"))
    assert result.verdict == ASK and "already in use" in result.sentence


def test_a_program_of_the_other_core_does_not_make_the_slot_its_cores_own():
    guest = replace(ALP_HE, address=HP + 0x8000)  # an HE program stored in the HP slot
    image = memory(package(guest)[0], guest)
    new = (guest, TAN_HP)
    data, _ = package(*new)
    writes = writes_for(data, TAN_HP)  # the HE program stays as it is
    assert _decide((), new, image=image, writes=writes).verdict == NOTHING_LOST
    used = _with_bytes(image, HP + 0x40, b"unlisted")
    result = _decide((), new, image=used, writes=writes)
    assert result.verdict == ASK and "already in use" in result.sentence


def test_only_the_program_itself_may_erase_used_bytes_in_its_slot():
    image = _with_bytes(memory(package(ALP_HE)[0], ALP_HE), HE + 0x4000, b"unlisted")
    writes = writes_for(package(ALP_HE)[0], ALP_HE)
    assert _decide((), (ALP_HE,), image=image, writes=writes).verdict == NOTHING_LOST
    result = _decide((), (ALP_HE,), image=image, writes=[*writes, write(HE + 0x4000, b"x")])
    assert result.verdict == ASK and "already in use" in result.sentence


def test_only_the_package_may_erase_used_bytes_in_the_boot_list_area():
    image = memory(package(ALP_HE)[0], ALP_HE)
    image = _with_bytes(image, REGION.atoc_start, b"something else")
    writes = writes_for(package(ALP_HE)[0], ALP_HE)
    assert _decide((), (ALP_HE,), image=image, writes=writes).verdict == NOTHING_LOST
    result = _decide((), (ALP_HE,), image=image, writes=[*writes, write(REGION.atoc_start, b"x")])
    assert result.verdict == ASK and "already in use" in result.sentence


@pytest.mark.parametrize(
    "slots",
    [
        {"M55_HE": (BASE - 0x4000, HP)},
        {"M55_HE": (HE, REGION.atoc_start + 1)},
        {"M55_HE": (HE, HP + 1), "M55_HP": (HP, 0x80030000)},
        {"M55_HE": (HE, HP), "M55_HP": (HE, HP)},
        {"M55_HE": (HE, HE)},
        {"M55_HE": (HP, HE)},
        {**SLOTS, "A32_0": (0x90000000, 0x90010000)},
    ],
)
def test_slots_that_cannot_be_right_are_asked_about(slots):
    new = (DEVICE, ALP_HE)
    result = _decide(new, new, slots=slots)
    assert result.verdict == ASK and "slots" in result.sentence


def test_bytes_in_the_boot_list_area_below_the_package_are_fine():
    image = memory(package(ALP_HE)[0], ALP_HE)
    image = _with_bytes(image, REGION.end - 0x4000, b"the start of an older boot list")
    assert _decide((), (updated(ALP_HE),), image=image).verdict == NOTHING_LOST


def test_a_write_over_used_or_unread_memory_outside_the_slot_is_asked_about():
    small = {"M55_HE": (HE, HE + 0x200)}
    image = memory(package(ALP_HE)[0], ALP_HE)
    ok = dict(resident=(), new=(replace(ALP_HE, image=b"n" * 0x100),), image=image)
    assert _decide(**ok, slots=small).verdict == NOTHING_LOST
    # One used byte in the last corner of the sector, past the slot.
    for value in (b"\x01", b"\xff"):
        used = _with_bytes(image, HE + 0x3FFF, value)
        result = _decide(**{**ok, "image": used}, slots=small)
        assert result.verdict == ASK and "already in use" in result.sentence
    for read in ([], [(BASE, image[:0x13FFF])], [(HE + 0x1000, image[0x11000:])], None):
        result = _decide(**ok, slots=small, read=read)
        assert result.verdict == (NOTHING_LOST if read is None else ASK)
    parts = [(HE + 0x2000, image[0x12000:]), (BASE, image[:0x12000])]
    assert _decide(**ok, slots=small, read=parts).verdict == NOTHING_LOST
    # Two reads that disagree: the used byte counts.
    parts = [(BASE, image), (HE + 0x3FFF, b"\x01")]
    assert _decide(**ok, slots=small, read=parts).verdict == ASK


def test_the_slot_of_the_other_core_is_not_the_programs_own():
    moved = replace(ALP_HE, address=HP)
    image = memory(package(moved)[0], moved)
    assert _decide((), (updated(moved),), image=image).verdict == ASK


def test_a_package_that_grows_over_used_memory_is_asked_about():
    big = replace(DEVICE, image=b"d" * 0x9000)
    image = memory(package(big, ALP_HE)[0], ALP_HE)
    start = REGION.end - len(package(big, ALP_HE)[0])
    same = (big, updated(ALP_HE))
    assert _decide((), same, image=image).verdict == NOTHING_LOST
    used = _with_bytes(image, start - 1, b"\x01")  # below the atoc row, in the same sector
    result = _decide((), same, image=used)
    assert result.verdict == ASK and "already in use" in result.sentence


@pytest.mark.parametrize(
    "extra",
    [
        (BASE - 0x4000, b"x"),
        (REGION.end, b"x"),
        (0x90020000, b"x"),
        (0x20, b"x"),
        (REGION.end - 1, b"xx"),
    ],
)
def test_a_range_outside_this_mram_is_asked_about(extra):
    data, _ = package(ALP_HE)
    result = _decide((ALP_HE,), (ALP_HE,), writes=[*writes_for(data, ALP_HE), write(*extra)])
    assert result.verdict == ASK and "outside this MRAM" in result.sentence


def test_both_lists_must_come_from_the_given_region():
    other = AtocRegion(BASE, REGION.atoc_start + 0x1000, REGION.end)
    assert _decide((ALP_HE,), (ALP_HE,), region=other).verdict == ASK
    image = memory(package(ALP_HE)[0], ALP_HE)
    before = parse_atoc(image, BASE, other)
    assert before.state == "ok"
    result = _decide((ALP_HE,), (ALP_HE,), before=before)
    assert result.verdict == ASK and "same memory region" in result.sentence
    data, own = package(ALP_HE)
    new = parse_package(data, other)
    writes = writes_for(data, ALP_HE)
    rest = (own, REGION, SLOTS, [(BASE, image)])
    assert decide(parse_atoc(image, BASE, REGION), new, writes, *rest).verdict == ASK


def test_each_written_program_must_have_the_hash_the_list_signs():
    new = (DEVICE, updated(ALP_HE))
    data, _ = package(*new)
    app, pack = writes_for(data, *new)
    for writes in (
        [replace(app, sha256=None), pack],
        [replace(app, sha256="0" * 64), pack],
        [replace(app, size=app.size + 1), pack],
        [app, replace(pack, sha256=None)],
        [app, replace(pack, sha256="0" * 64)],
    ):
        assert _decide((DEVICE, ALP_HE), new, writes=writes).verdict == ASK
    assert _decide((DEVICE, ALP_HE), new, writes=[app, pack]).verdict == NOTHING_LOST


def test_a_new_program_that_is_not_written_is_asked_about():
    new = (ALP_HE, ALP_HP)
    data, _ = package(*new)
    result = _decide((ALP_HE,), new, writes=writes_for(data, ALP_HE))
    assert result.verdict == ASK and "does not contain the program ALP-HP" in result.sentence


# ── the new package ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["damaged", "unknown-format", "unreadable", "ok", "surprise"])
def test_any_board_state_but_a_good_or_blank_list_is_asked_about(state):
    result = _decide((), (DEVICE, ALP_HE), before=AtocTable(state, "some reason"), image=bytes(SIZE))
    assert result.verdict == ASK and "some reason" in result.sentence


def test_a_package_that_disagrees_with_its_own_map_is_not_judged():
    new = (DEVICE, ALP_HE)
    _, own = package(*new)
    for report in (
        AtocReport(),
        replace(own, entries=own.entries[::-1]),
        replace(own, entries=(own.entries[0], ("ALP-HE", "0x80000000"))),
        replace(own, entries=(own.entries[0], ("ALP-HE", "junk"))),
        replace(own, package_size=None),
        replace(own, package_size=own.package_size + 16),
    ):
        result = _decide(new, new, report=report)
        assert result.verdict == ASK and "app-package-map.txt" in result.sentence
        assert "Run `tan flash` again" in result.sentence


def test_the_new_package_must_be_readable_and_completely_written():
    resident = (DEVICE, ALP_HE)
    image = memory(package(*resident)[0], ALP_HE)
    before = parse_atoc(image, BASE, REGION)
    data, own = package(*resident)
    new = parse_package(data, REGION)
    good = writes_for(data, ALP_HE)
    start = REGION.end - len(data)

    def verdict(table, writes):
        rest = (own, REGION, SLOTS, [(BASE, image)])
        return decide(before, table, writes, *rest).verdict

    assert verdict(new, good) == NOTHING_LOST
    for table in (AtocTable("damaged"), AtocTable("empty"), AtocTable("ok")):
        assert verdict(table, good) == ASK
    for writes in (
        [], [write(start, b"")], [PlannedWrite(-1, 5, "0" * 64), *good], [good[0]],
        [good[0], write(start + 1, data[1:])], [good[0], write(start, data[:-1])],
        [*good, write(start - 1, b"x")],
    ):
        assert verdict(new, writes) == ASK, writes
    # The package alone is enough only when the board already holds that very program.
    assert verdict(new, [good[1]]) == NOTHING_LOST


def test_a_new_package_with_a_wrong_stored_hash_is_not_judged():
    bad = replace(DEVICE, digest=b"\x11" * 32)
    assert "signed hash" in _decide((bad,), (bad,)).sentence


# ── never raises (review point 8) ───────────────────────────────────────────


def test_wrong_argument_types_give_ask_and_never_raise():
    new = (DEVICE, ALP_HE)
    data, own = package(*new)
    image = memory(data, ALP_HE)
    good = [
        parse_atoc(image, BASE, REGION), parse_package(data, REGION), writes_for(data, ALP_HE),
        own, REGION, SLOTS, [(BASE, image)],
    ]
    assert decide(*good).verdict == NOTHING_LOST
    app, pack = good[2]
    junk = [None, 1, "x", b"x", object(), [None], [(1, 2)], {"M55_HE": None}, {1: 2}, float("nan")]
    for position in range(len(good)):
        for value in junk:
            # Slots only ever allow more, so junk there is harmful only when a slot is needed.
            args = [*good[:position], value, *good[position + 1:]]
            if position == 5 and value is not None:
                args[2] = [app, pack]
            assert decide(*args).verdict == ASK, (position, value)
    for bad in (
        replace(app, address=float(app.address)), replace(app, size=str(app.size)),
        replace(app, sha256=b"x"), replace(app, size=True), (app.address, app.size),
    ):
        assert decide(good[0], good[1], [bad, pack], *good[3:]).verdict == ASK
    assert decide(*good[:3], AtocReport(entries=5), *good[4:]).verdict == ASK


def test_changed_board_bytes_are_never_nothing_lost_unless_the_list_is_the_same():
    """A changed byte in a signature, in padding or in the version is invisible to the
    comparison; anything else that changed must lead to `ask`."""
    rng = random.Random(3)
    data, _ = package(DEVICE, ALP_HE)
    whole = memory(data, ALP_HE)

    def facts(table):
        return [replace(e, image_matches=None, signed_hash="") for e in table.entries]

    expected = facts(parse_atoc(whole, BASE, REGION))
    for _ in range(300):
        broken = bytearray(whole)
        for _ in range(rng.randrange(1, 5)):
            broken[rng.randrange(len(whole) - len(data), len(whole))] = rng.randrange(256)
        if _decide((), (DEVICE, ALP_HE), image=bytes(broken)).verdict == NOTHING_LOST:
            assert facts(parse_atoc(bytes(broken), BASE, REGION)) == expected
        noise = rng.randbytes(len(whole))
        assert _decide((), (DEVICE, ALP_HE), image=noise).verdict == ASK
