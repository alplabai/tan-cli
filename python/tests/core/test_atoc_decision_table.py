# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: when another program would stop starting, case by case, and what tan says.
`test_atoc_decision.py` has the checks of the write and the package themselves."""
from __future__ import annotations

from dataclasses import replace

import pytest

from core.atoc_bytes import (
    ALP_HE,
    ALP_HP,
    DEVICE,
    HE,
    HP,
    REGION,
    Prog,
    judged,
    memory,
    package,
    updated,
    write,
    writes_for,
)
from tan.core.atoc_decision import (
    ASK,
    LOST,
    NOT_JUDGED,
    NOT_READABLE,
    NOTHING_LOST,
    PlannedWrite,
)
from tan.core.atoc_table import AtocTable, parse_atoc
from tan.core.boot_list_report import judge

BASE = REGION.mram_start
M55_HE = replace(ALP_HE, name=b"m55_he")
M55_HP = replace(ALP_HP, name=b"m55_hp")
#: Programs in the package that are copied to the ITCM of their core.
RAM_HE = replace(M55_HE, address=None, flags=0x63, load=0x98000000)
RAM_HP = replace(M55_HP, address=None, flags=0x62, load=0x94000000)
#: An invented Linux: three entries on one core, two of them without a start flag. The device
#: tree lies in the slot of the HE.
BOOT = Prog(b"BOOTLOAD", 0x40, b"loader " * 60, address=0x80002000)
DTB = Prog(b"A32_DTB", 0x00, b"device tree " * 60, address=HE + 0x2000)
KERNEL = Prog(b"A32_APP", 0x00, b"kernel " * 90, address=0x80030000)
LINUX = (BOOT, DTB, KERNEL)
#: Stored in the package, and on their own. The signed hash says nothing about these bytes.
PACKED = replace(RAM_HE, flags=0x73, entry_size=48, name=b"PACKED")
SECRET = replace(RAM_HP, flags=0xE2, encrypted=1, name=b"SECRET", digest=b"\x5a" * 32)
SECRET_OUT = replace(SECRET, address=HP)


def _package_only(*new):
    """The writes of a supplied package whose other programs are already on the board."""
    return writes_for(package(*new)[0])


def _kept(result):
    return (result.verdict, result.because, result.lost, result.overwritten,
            result.not_judged) == (NOTHING_LOST, None, (), (), ())


# ── kept ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("measured", [True, False])
@pytest.mark.parametrize(
    "now, then",
    [
        ((DEVICE, M55_HE), (DEVICE, M55_HE)),
        ((DEVICE, M55_HE), (DEVICE, updated(M55_HE))),
        ((DEVICE, ALP_HE, ALP_HP), (DEVICE, updated(M55_HE), updated(M55_HP))),
        ((DEVICE, M55_HE, M55_HP), (DEVICE, updated(M55_HE), updated(M55_HP))),
        ((DEVICE, RAM_HE), (DEVICE, updated(RAM_HE))),
        ((DEVICE, RAM_HE, RAM_HP), (DEVICE, updated(RAM_HE), RAM_HP)),
    ],
)
def test_a_normal_flash_is_no_question(now, then, measured):
    assert _kept(judged(now, then, measured=measured))


def test_a_program_that_is_copied_to_ram_may_move_inside_the_package():
    big = replace(RAM_HE, image=b"larger build " * 400)
    now, then = (DEVICE, RAM_HE, RAM_HP), (DEVICE, big, RAM_HP)
    places = [
        {e.name: e.image_address for e in _table(*progs).entries} for progs in (now, then)
    ]
    assert places[0]["m55_he"] != places[1]["m55_he"]
    assert _kept(judged(now, then)) and _kept(judged(then, now))
    # Any name, when the program itself is the same one.
    guest = replace(RAM_HP, name=b"HP_APP")
    assert _kept(judged((DEVICE, guest, RAM_HE), (DEVICE, guest, big)))
    result = judged((DEVICE, guest, RAM_HE), (DEVICE, updated(guest), big))
    assert (result.because, result.not_judged) == (NOT_JUDGED, ("HP_APP",))


@pytest.mark.parametrize("now, then", [
    # It runs in place, so it is linked to its address.
    ((replace(RAM_HE, flags=0x43, load=0xFFFFFFFF), RAM_HP),
     (replace(RAM_HE, flags=0x43, load=0xFFFFFFFF), replace(RAM_HP, image=b"larger" * 400))),
    ((replace(RAM_HE, address=HE),), (RAM_HE,)),
    ((RAM_HE,), (replace(RAM_HE, address=HE),)),
    ((replace(RAM_HE, address=HE),), (replace(RAM_HE, address=HE + 0x4000),)),
])
def test_any_other_program_may_not_move(now, then):
    result = judged(now, then)
    assert (result.verdict, result.because, result.lost) == (ASK, LOST, ("m55_he",))
    assert "another address" in result.sentence


def test_another_load_address_is_a_loss():
    result = judged((RAM_HE,), (replace(RAM_HE, load=0x98000100),))
    assert result.lost == ("m55_he",) and "in another way" in result.sentence


def test_a_new_program_may_not_be_copied_over_another_one():
    for load, verdict in ((0x98000000 + len(RAM_HE.image), NOTHING_LOST), (0x98000100, ASK)):
        result = judged((RAM_HE,), (RAM_HE, replace(RAM_HP, load=load)))
        assert result.verdict == verdict
    assert result.not_judged == ("m55_hp",) and "copies m55_hp over" in result.sentence


# ── identical entries ───────────────────────────────────────────────────────


@pytest.mark.parametrize("prog", [
    BOOT, DTB, replace(BOOT, name=b"MCUBOOT-", flags=0x43), PACKED, SECRET,
    replace(BOOT, key_certs=0), replace(BOOT, flags=0x4F), replace(BOOT, kind=9),
    replace(BOOT, flags=0x140), replace(BOOT, address=None),
], ids=lambda p: f"{p.name.decode()}-{p.flags:x}-{p.kind}-{p.key_certs}")
def test_an_identical_entry_is_kept_whatever_it_is(prog):
    assert _kept(judged((DEVICE, prog), (DEVICE, prog)))
    if prog.address is not None:  # already on the board, and not written again
        assert _kept(judged((DEVICE, prog), (DEVICE, prog), _package_only(DEVICE, prog)))


def test_a_supplied_package_with_the_same_linux_keeps_it():
    he = replace(M55_HE, address=HE + 0x4000)
    now, then = (DEVICE, *LINUX, he), (DEVICE, *LINUX, updated(he))
    writes = [write(he.address, updated(he).image), *_package_only(*then)]
    assert _kept(judged(now, then, writes))
    # Only the memory of the list was read: the hashes of the programs are not known then.
    image = memory(package(*now)[0], *now)
    listed = parse_atoc(image[REGION.atoc_start - BASE:], REGION.atoc_start, REGION)
    assert [e.image_matches for e in listed.entries] == [True, None, None, None, None]
    assert _kept(judged(now, then, writes, before=listed))


@pytest.mark.parametrize("prog, change", [
    (prog, change)
    for prog in (BOOT, PACKED, SECRET)
    for change in (
        {"version": 0x02000000}, {"key": b"other"}, {"image": prog.image[::-1]},
        {"digest": b"\x01" * 32},
    )
    if prog is not BOOT or "digest" not in change  # such a package is refused as a whole
], ids=lambda v: v.name.decode() if isinstance(v, Prog) else next(iter(v)))
def test_an_entry_tan_does_not_know_must_be_the_same_in_every_way(prog, change):
    result = judged((DEVICE, prog), (DEVICE, replace(prog, **change)))
    assert (result.verdict, result.because, result.lost) == (ASK, NOT_JUDGED, ())
    assert result.not_judged == (prog.name.decode(),)


@pytest.mark.parametrize("prog", [PACKED, SECRET], ids=lambda p: p.name.decode())
def test_a_package_that_moves_a_packed_or_encrypted_program_is_asked_about(prog):
    result = judged((DEVICE, prog), (DEVICE, prog, M55_HP if prog is PACKED else M55_HE))
    assert (result.verdict, result.because, result.not_judged) == (
        ASK, NOT_JUDGED, (prog.name.decode(),)
    )


@pytest.mark.parametrize("prog", [PACKED, SECRET], ids=lambda p: p.name.decode())
def test_other_stored_bytes_behind_the_same_entry_are_not_judged(prog):
    """The signed hash does not cover the bytes as stored, so tan compares those too."""
    stored = prog.image[:-8] + b"changed!" if prog is SECRET else b"X" + prog.image[1:]
    digest = package(prog)[0] and _table(prog).entries[0].signed_hash
    now = replace(prog, digest=bytes.fromhex(digest))
    result = judged((DEVICE, replace(now, image=stored)), (DEVICE, now))
    assert (result.verdict, result.because) == (ASK, NOT_JUDGED)
    assert result.not_judged == (prog.name.decode(),)


def test_an_encrypted_program_of_its_own_is_kept_only_with_the_same_file():
    new = (DEVICE, SECRET_OUT)
    pack = _package_only(*new)
    assert _kept(judged(new, new))
    # The hash that the list signs is not the hash of the encrypted bytes.
    signed = PlannedWrite(HP, len(SECRET_OUT.image), "5a" * 32)
    for file in (signed, write(HP, SECRET_OUT.image[::-1])):
        result = judged(new, new, [file, *pack])
        assert (result.because, result.not_judged) == (NOT_JUDGED, ("SECRET",))
    # Not read from the board: then tan cannot compare it, but it may stay unwritten.
    image = memory(package(*new)[0], *new)
    listed = parse_atoc(image[REGION.atoc_start - BASE:], REGION.atoc_start, REGION)
    for writes in (None, [signed, *pack]):
        assert judged(new, new, writes, before=listed).because == NOT_JUDGED
    assert _kept(judged(new, new, pack, before=listed))


def test_an_identical_entry_whose_bytes_are_wrong_now_is_not_called_kept():
    new = (DEVICE, BOOT)
    image = bytearray(memory(package(*new)[0], *new))
    image[BOOT.address - BASE] ^= 1
    result = judged((), new, _package_only(*new), image=bytes(image))
    assert (result.verdict, result.because, result.not_judged) == (ASK, NOT_JUDGED, ("BOOTLOAD",))
    assert judged((), new, image=bytes(image)).not_judged == ("BOOTLOAD",)


def test_two_identical_entries_with_one_name_are_kept():
    """`MCUBOOT-HE` and `MCUBOOT-HP` are both stored as `MCUBOOT-`."""
    both = tuple(replace(p, name=b"MCUBOOT-") for p in (ALP_HE, ALP_HP))
    assert _kept(judged(both, both))
    result = judged(both, (both[0], updated(both[1])))
    assert (result.verdict, result.not_judged) == (ASK, ("MCUBOOT-",))


def test_a_second_program_on_the_core_of_an_unchanged_one_is_asked_about():
    boot = replace(ALP_HE, name=b"MCUBOOT-")
    slot = replace(M55_HE, address=HE + 0x4000)
    for now in ((boot,), (boot, slot)):
        result = judged(now, (boot, updated(slot)))
        assert (result.verdict, result.not_judged) == (ASK, ("m55_he",))
        assert "two programs on one core" in result.sentence


# ── lost ────────────────────────────────────────────────────────────────────


def test_flashing_one_core_names_exactly_the_other_program():
    result = judged((DEVICE, M55_HE, M55_HP), (DEVICE, updated(M55_HE)))
    assert (result.verdict, result.because, result.lost, result.overwritten,
            result.not_judged) == (ASK, LOST, ("m55_hp",), (), ())


@pytest.mark.parametrize("measured", [True, False])
def test_a_list_without_linux_names_every_part_of_it_and_what_is_overwritten(measured):
    he = replace(M55_HE, image=b"n" * 0x2100)  # it ends inside the device tree
    result = judged((DEVICE, *LINUX), (DEVICE, he), measured=measured)
    assert (result.verdict, result.because) == (ASK, LOST)
    assert (result.lost, result.overwritten, result.not_judged) == (
        ("BOOTLOAD", "A32_DTB", "A32_APP"), ("A32_DTB",), ()
    )
    assert all(name in result.sentence for name in result.lost)
    assert "erases the stored program of: A32_DTB" in result.sentence


def test_the_write_counts_to_the_last_byte_only_where_the_sector_size_is_measured():
    for size, covered in ((0x2000, ()), (0x2001, ("A32_DTB",))):
        new = (replace(M55_HE, image=b"n" * size),)
        assert judged((DTB,), new).overwritten == covered
        assert judged((DTB,), new, measured=False).overwritten == ("A32_DTB",)
        assert judged((DTB,), new, measured="yes").overwritten == ("A32_DTB",)
    below = replace(M55_HP, address=DTB.address + len(DTB.image))
    assert judged((DTB,), (below,)).overwritten == ()
    assert judged((DTB,), (replace(below, address=below.address - 1),)).overwritten == ("A32_DTB",)


def test_a_linux_that_stays_in_the_list_but_is_partly_overwritten_is_named():
    """The list of a real package can never say this, only a write that does not fit it."""
    new = (DEVICE, *LINUX)
    writes = [write(DTB.address + 4, b"x"), *_package_only(*new)]
    result = judged(new, new, writes)
    assert (result.verdict, result.because, result.lost, result.overwritten) == (
        ASK, LOST, (), ("A32_DTB",)
    )


def test_a_lost_program_inside_the_old_package_is_overwritten():
    result = judged((DEVICE, M55_HE, RAM_HP), (DEVICE, M55_HE, replace(PACKED, flags=0x71)))
    assert (result.lost, result.overwritten) == (("m55_hp",), ("m55_hp",))
    assert result.not_judged == ("PACKED",) and "nothing else is lost" in result.sentence


@pytest.mark.parametrize("name", [b"MCUBOOT-", b"SOMEBODY"])
def test_the_bootloader_or_an_unknown_program_on_the_flashed_core_is_lost(name):
    now = replace(ALP_HE, name=name)
    result = judged((DEVICE, now), (DEVICE, M55_HE))
    assert (result.because, result.lost, result.overwritten) == (
        LOST, (name.decode(),), (name.decode(),)
    )


def test_a_program_the_new_list_signs_but_the_board_does_not_hold_is_lost():
    new = (DEVICE, updated(M55_HE), M55_HP)
    writes = writes_for(package(*new)[0], updated(M55_HE))
    result = judged((DEVICE, M55_HE, updated(M55_HP)), new, writes)
    assert (result.because, result.lost, result.overwritten) == (LOST, ("m55_hp",), ())


def test_the_device_configuration_missing_new_or_different():
    other = replace(DEVICE, image=DEVICE.image[::-1])
    assert judged((DEVICE, M55_HE), (M55_HE,)).lost == ("DEVICE",)
    assert judged((DEVICE, M55_HE), (other, M55_HE)).lost == ("DEVICE",)
    added = judged((M55_HE,), (DEVICE, M55_HE))
    assert (added.because, added.lost, added.not_judged) == (NOT_JUDGED, (), ("DEVICE",))


def test_other_keys_for_a_kept_program_cannot_be_judged():
    result = judged((DEVICE, M55_HE), (DEVICE, replace(M55_HE, key=b"other")))
    assert (result.verdict, result.because, result.lost, result.not_judged) == (
        ASK, NOT_JUDGED, (), ("m55_he",)
    )


def test_everything_that_is_lost_or_not_judged_is_named_in_one_answer():
    now = (DEVICE, BOOT, replace(ALP_HE, name=b"HE_APP"), M55_HP)
    result = judged(now, (DEVICE, updated(BOOT), M55_HP))
    assert (result.lost, result.not_judged) == (("HE_APP",), ("BOOTLOAD",))
    assert "HE_APP" in result.sentence and "BOOTLOAD" in result.sentence
    # What is lost is not named a second time as not judged.
    result = judged((DEVICE, BOOT), (DEVICE, replace(BOOT, address=HP)))
    assert (result.lost, result.not_judged) == (("BOOTLOAD",), ())


# ── not readable ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["empty", "damaged", "unknown-format", "unreadable", "ok"])
def test_a_list_that_cannot_be_read_says_so(state):
    result = judged((), (DEVICE, M55_HE), before=AtocTable(state, "some reason"))
    assert (result.verdict, result.because) == (ASK, NOT_READABLE)
    assert (result.lost, result.overwritten, result.not_judged) == ((), (), ())


def test_a_package_that_cannot_be_read_is_not_a_problem_of_the_board():
    data, own = package(DEVICE, M55_HE)
    result = judged((DEVICE, M55_HE), (DEVICE, M55_HE), report=replace(own, package_size=1))
    assert (result.verdict, result.because, result.not_judged) == (ASK, NOT_JUDGED, ())


# ── a zero word in the read (never a wrong `nothing-lost`) ──────────────────


def _table(*progs):
    return parse_atoc(memory(package(*progs)[0], *progs), BASE, REGION)


def test_one_zero_word_never_gives_a_wrong_nothing_lost():
    """Each word of the package once, and some below it. A good answer is allowed only when the
    decoded entries are the right ones, and for a checked list only outside the package."""
    progs = (replace(BOOT, key_certs=1), replace(RAM_HE, key_certs=1))
    data = package(*progs)[0]
    image = memory(data, *progs)
    area, start = image[REGION.atoc_start - BASE:], REGION.end - len(data)
    first = len(area) - len(data) - 256
    area = bytes(first) + b"\x01" * 256 + area[-len(data):]
    right = parse_atoc(area, REGION.atoc_start, REGION)
    assert right.state == "ok"

    def facts(table):
        # m55_he is written again as it is signed, so its old hash does not matter.
        boot, he = table.entries
        return boot, replace(he, signed_hash="", stored_sha256="", image_matches=None)

    good = inside = 0
    for at in range(first, len(area), 4):
        if not any(area[at : at + 4]):
            continue
        bad = area[:at] + bytes(4) + area[at + 4:]
        table = parse_atoc(bad, REGION.atoc_start, REGION)
        if table.state == "ok" and judged((), progs, before=table).verdict == NOTHING_LOST:
            assert facts(table) == facts(right), at
        in_package = REGION.atoc_start + at >= start
        inside += in_package
        checked = judge(table, bad, REGION.atoc_start)
        verdict = judged((), progs, before=checked).verdict
        assert verdict == (ASK if in_package else NOTHING_LOST), at
        good += verdict == NOTHING_LOST
    assert good == 64 and inside > 900
