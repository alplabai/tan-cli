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
    SLOTS,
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
    _outside,
    decide,
)
from tan.core.atoc_table import AtocTable, parse_atoc, parse_package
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


# ── the program that is flashed itself ──────────────────────────────────────

FAR_HE = replace(updated(M55_HE), address=HE + 0x8000)


@pytest.mark.parametrize("measured", [True, False])
@pytest.mark.parametrize("now, then", [
    ((DEVICE, M55_HE, M55_HP), (DEVICE, FAR_HE, M55_HP)),
    ((DEVICE, M55_HE), (DEVICE, updated(RAM_HE))),  # from MRAM to RAM, inside the package
    ((DEVICE, RAM_HE), (DEVICE, updated(M55_HE))),
    ((RAM_HE,), (replace(updated(RAM_HE), load=0x98000100),)),
    # The same build at the same address in RAM: only the place where it is stored moves.
    ((DEVICE, RAM_HE, RAM_HP), (DEVICE, replace(RAM_HE, version=0x02000000),
                                replace(RAM_HP, image=b"larger" * 400))),
    ((DEVICE, RAM_HE), (DEVICE, replace(RAM_HE, address=HE))),
    ((DEVICE, replace(RAM_HE, address=HE)), (DEVICE, RAM_HE)),
    # Its old place gets the other program, which this run writes too.
    ((DEVICE, M55_HE, M55_HP), (DEVICE, FAR_HE, replace(updated(M55_HP), address=HE))),
])
def test_a_program_that_is_flashed_itself_may_move_and_start_in_another_way(now, then, measured):
    assert _kept(judged(now, then, measured=measured))


IN_PLACE = replace(RAM_HE, flags=0x43, load=0xFFFFFFFF)  # inside the package


@pytest.mark.parametrize("now, then", [
    ((DEVICE, M55_HE), (DEVICE, replace(M55_HE, address=HE + 0x8000))),
    ((DEVICE, RAM_HE), (DEVICE, M55_HE)),
    ((DEVICE, M55_HE), (DEVICE, RAM_HE)),
    ((RAM_HE,), (replace(RAM_HE, load=0x98000100),)),
    ((IN_PLACE, RAM_HP), (IN_PLACE, replace(RAM_HP, image=b"larger" * 400))),
])
def test_the_same_build_that_is_to_run_at_another_address_is_not_judged(now, then):
    """It was linked for the old address."""
    result = judged(now, then)
    assert (result.verdict, result.because, result.lost, result.not_judged) == (
        ASK, NOT_JUDGED, (), ("m55_he",))
    assert "was not built again for it" in result.sentence
    built = tuple(updated(p) if p.name == b"m55_he" else p for p in then)
    assert _kept(judged(now, built))


def test_a_program_that_moves_but_is_not_written_is_lost():
    result = judged((DEVICE, M55_HE), (DEVICE, FAR_HE), _package_only(DEVICE, FAR_HE))
    assert (result.because, result.lost) == (LOST, ("m55_he",))
    assert "another address" in result.sentence


@pytest.mark.parametrize("change, why", [
    ({"key": b"other"}, "signed with other keys"),
    ({"key_certs": 0}, "another address"),
    ({"flags": 0x03}, "another address"),  # the new one is not started at boot
    ({"flags": 0x143}, "another address"),
])
def test_a_program_that_moves_and_cannot_be_judged_is_asked_about(change, why):
    result = judged((DEVICE, M55_HE), (DEVICE, replace(FAR_HE, **change)))
    assert result.verdict == ASK and why in result.sentence


@pytest.mark.parametrize("other", [
    replace(M55_HE, address=HP), replace(M55_HP, name=b"m55_he"),  # the same name
    replace(M55_HE, name=b"MCUBOOT-", address=0x80008000),  # the same core
    replace(ALP_HE, address=0x80008000),
], ids=["name and core", "name", "boot loader", "core"])
def test_a_second_entry_with_the_name_or_the_core_is_asked_about(other):
    for now in ((M55_HE, other), (other, M55_HE)):
        for then in ((FAR_HE,), (FAR_HE, other), (other, FAR_HE)):
            result = judged((DEVICE, *now), (DEVICE, *then))
            assert result.verdict == ASK and "m55_he" in result.lost


def test_a_program_that_moves_over_another_one_names_that_one():
    over = replace(FAR_HE, address=DTB.address)
    result = judged((DEVICE, M55_HE, DTB), (DEVICE, over))
    assert (result.because, result.lost, result.overwritten) == (LOST, ("A32_DTB",), ("A32_DTB",))
    # And one that a boot loader could start there, when no entry names it.
    result = judged((DEVICE, BOOT, M55_HE), (DEVICE, BOOT, FAR_HE))
    assert result.unnamed == ((FAR_HE.address, FAR_HE.address + 0x4000),)


def test_an_unknown_program_may_not_move():
    guest = replace(M55_HP, name=b"HP_APP")
    result = judged((DEVICE, guest), (DEVICE, replace(guest, address=HP + 0x4000)))
    assert (result.because, result.lost) == (LOST, ("HP_APP",))
    assert "another address" in result.sentence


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


# ── what a kept boot loader could start ─────────────────────────────────────

LOADER = replace(ALP_HE, name=b"MCUBOOT-", address=0x80008000)
LOADER_A32 = replace(BOOT, address=0x80004000)  # at the start of a sector


@pytest.mark.parametrize("now, then, unnamed", [
    ((LOADER,), (LOADER, M55_HP), (HP, HP + 0x4000)),
    ((LOADER,), (LOADER, replace(M55_HP, address=HE)), (HE, HE + 0x4000)),
    ((BOOT,), (BOOT, replace(M55_HP, address=KERNEL.address)),
     (KERNEL.address, KERNEL.address + 0x4000)),
    # The listed program grows past its last sector, here into the next slot.
    ((LOADER, replace(M55_HP, address=HE)),
     (LOADER, replace(M55_HP, address=HE, image=b"n" * 0x10010)), (HE + 0x4000, HP + 0x4000)),
    # The write starts inside a sector.
    ((LOADER,), (LOADER, replace(M55_HP, address=HP + 0x100)), (HP, HP + 0x4000)),
])
def test_a_kept_boot_loader_could_start_what_no_entry_names(now, then, unnamed):
    result = judged((DEVICE, *now), (DEVICE, *then))
    assert (result.verdict, result.because, result.lost, result.not_judged) == (
        ASK, NOT_JUDGED, (), ()
    )
    assert result.unnamed == (unnamed,) and hex(unnamed[0])[2:].upper() in result.sentence.upper()
    # Without an entry that tan does not know, nothing in the list starts it.
    assert _kept(judged((DEVICE, *now[1:]), (DEVICE, *then[1:])))
    # With another reason, blank memory would not be enough, so the ranges are not given.
    result = judged((DEVICE, *now, RAM_HE), (DEVICE, *then))
    assert result.because == LOST and result.unnamed == ()
    assert "does not name" in result.sentence
    result = judged(now, (DEVICE, *then))
    assert result.not_judged == ("DEVICE",) and result.unnamed == ()


def test_a_named_program_in_the_same_sector_is_not_part_of_the_range():
    guest = replace(M55_HE, address=HP + 0x3000)
    now, then = (LOADER, guest), (LOADER, guest, M55_HP)
    writes = [write(HP, M55_HP.image), *_package_only(*then)]
    assert judged(now, then, writes).unnamed == ((HP, HP + 0x3000),)


def test_a_program_that_fills_its_last_sector_may_not_grow_next_to_a_boot_loader():
    full = replace(M55_HP, image=b"n" * 0x4000)
    result = judged((LOADER, full), (LOADER, replace(full, image=b"n" * 0x4001)))
    # One new byte, but a program there can start with 0x00: the whole sector must be blank.
    assert result.unnamed == ((HP + 0x4000, HP + 0x8000),)


def test_the_parts_of_a_range_that_nothing_names():
    named = [(8, 9), (2, 4), (3, 5)]
    assert _outside((0, 12), named) == [(0, 2), (5, 8), (9, 12)]
    assert _outside((2, 5), named) == [] and _outside((4, 6), named) == [(5, 6)]


def test_a_program_may_grow_inside_its_last_sector_next_to_linux():
    linux = (BOOT, replace(DTB, address=0x80028000), KERNEL)
    for size, unnamed in ((0x4000, ()), (0x4001, ((HE + 0x4000, HE + 0x8000),))):
        grown = replace(M55_HE, image=b"n" * size)
        result = judged((DEVICE, *linux, M55_HE), (DEVICE, *linux, grown))
        assert (result.verdict == ASK) is bool(unnamed) and result.unnamed == unnamed


def test_the_package_may_grow_inside_the_list_area_but_not_below_it():
    for size, unnamed in ((0x1000, False), (0x9000, True)):
        big = replace(RAM_HE, image=b"n" * size)
        result = judged((DEVICE, BOOT, RAM_HE), (DEVICE, BOOT, big))
        start = REGION.end - len(package(DEVICE, BOOT, big)[0])
        low = start - start % 0x4000
        assert result.unnamed == (((low, REGION.atoc_start),) if unnamed else ())
        assert (result.verdict == ASK) is unnamed
    # The board's package already reaches below the area, and this one a little further.
    for more in (0, 16, 32):
        then = (DEVICE, BOOT, replace(big, image=b"m" * (size + more)))
        assert _kept(judged((DEVICE, BOOT, big), then))
    # The first byte of the next sector is not named any more.
    result = judged((DEVICE, BOOT, big), (DEVICE, BOOT, replace(big, image=b"m" * 0xD000)))
    assert result.unnamed == ((low - 0x4000, low),)


# ── a chip whose sector size is not measured ────────────────────────────────


def test_without_a_measured_sector_size_every_kept_program_must_be_written():
    now, then = (DEVICE, M55_HP, M55_HE), (DEVICE, M55_HP, updated(M55_HE))
    some = [write(HE, updated(M55_HE).image), *_package_only(*then)]
    assert _kept(judged(now, then, some)) and _kept(judged(now, then, measured=False))
    result = judged(now, then, some, measured=False)
    assert (result.because, result.not_judged) == (NOT_JUDGED, ("m55_hp",))
    assert "was not measured" in result.sentence


@pytest.mark.parametrize("loader", [LOADER, BOOT, LOADER_A32, replace(BOOT, address=None)])
def test_without_a_measured_sector_size_an_unknown_name_is_always_asked_about(loader):
    """It can start a program in the next sectors, also when it is written again itself."""
    progs, name = (DEVICE, loader), loader.name.decode()
    assert _kept(judged(progs, progs))
    for writes in (None, _package_only(*progs)):  # written again, or left as it is
        result = judged(progs, progs, writes, measured=False)
        assert (result.because, result.not_judged, result.unnamed) == (NOT_JUDGED, (name,), ())
        assert "was not measured" in result.sentence and name in result.sentence
    # Also with a new program: the ranges would promise too much.
    result = judged(progs, (*progs, M55_HP), measured=False)
    assert (result.verdict, result.unnamed) == (ASK, ())
    assert "does not name (" not in result.sentence


def test_what_the_package_holds_is_written_again_also_when_its_old_place_is_not():
    large = replace(RAM_HP, image=b"n" * 0x6000)
    assert _kept(judged((RAM_HE, large), (RAM_HE, RAM_HP), measured=False))


def test_the_sector_size_also_matters_for_a_program_with_only_a_new_version():
    new = replace(M55_HP, version=0x02000000)
    assert _kept(judged((M55_HP,), (new,), _package_only(new)))
    result = judged((M55_HP,), (new,), _package_only(new), measured=False)
    assert result.not_judged == ("m55_hp",)
    # Not read from the board: then nothing proves that it holds the signed program.
    image = memory(package(M55_HP)[0], M55_HP)
    listed = parse_atoc(image[REGION.atoc_start - BASE:], REGION.atoc_start, REGION)
    result = judged((), (new,), _package_only(new), before=listed)
    assert (result.because, result.not_judged) == (NOT_JUDGED, ("m55_hp",))


# ── the new package, and the list as a whole ────────────────────────────────


@pytest.mark.parametrize("which", [0, 1, 2], ids=["DEVICE", "kept", "new"])
@pytest.mark.parametrize("offset", [4, 0x40, 0x1B0 - 4, 0x1B0 + 44 + 100], ids=[
    "header", "key", "signed part", "signature"])
def test_a_damaged_certificate_in_the_new_package_is_asked_about(which, offset):
    progs = (DEVICE, BOOT, updated(M55_HE))
    data = bytearray(package(*progs)[0])
    entry = parse_atoc(memory(bytes(data), *progs), BASE, REGION).entries[which]
    at = data.index(b"ccBS", entry.object_address - (REGION.end - len(data)))
    data[at + offset] ^= 1
    result = judged((DEVICE, BOOT, M55_HE), progs, writes_for(bytes(data), *progs),
                    data=bytes(data))
    assert (result.verdict, result.because) == (ASK, NOT_JUDGED)
    assert f"certificates of {entry.name}" in result.sentence


def test_the_checked_bytes_are_those_of_the_decoded_package():
    data, own = package(DEVICE, M55_HE)
    table = _table(DEVICE, M55_HE)
    other = package(DEVICE, updated(M55_HE))[0]
    for checked, verdict in ((data, NOTHING_LOST), (other, ASK)):
        result = decide(table, parse_package(data, REGION), writes_for(data, M55_HE), own,
                        REGION, SLOTS, new_package=checked)
        assert result.verdict == verdict


def test_a_program_in_the_package_with_other_bytes_than_signed_is_asked_about():
    bad = replace(RAM_HE, digest=b"\x11" * 32)
    result = judged((DEVICE, RAM_HE), (DEVICE, bad))
    assert result.verdict == ASK and "signed hash" in result.sentence


def test_kept_programs_must_stay_in_their_order():
    for now, then in (
        ((DEVICE, BOOT, KERNEL), (DEVICE, KERNEL, BOOT)),
        ((M55_HE, M55_HP), (updated(M55_HP), updated(M55_HE))),
        ((ALP_HE, BOOT), (BOOT, M55_HE)),
    ):
        result = judged(now, then)
        assert (result.because, result.lost, result.not_judged) == (NOT_JUDGED, (), ())
        assert "another order" in result.sentence
    # A lost or a new program is no change of the order.
    assert _kept(judged((M55_HP,), (M55_HE, M55_HP)))
    assert "order" not in judged((BOOT, M55_HE, M55_HP), (M55_HE, M55_HP)).sentence


def test_nothing_new_is_copied_to_ram_beside_a_compressed_program():
    """The list has only its stored size, and it needs more memory than that."""
    packed = replace(PACKED, flags=0x72, load=0x94000000)
    assert _kept(judged((packed, RAM_HE), (packed, RAM_HE)))
    result = judged((packed, RAM_HE), (packed, replace(RAM_HE, image=RAM_HE.image[::-1])))
    assert (result.because, result.not_judged) == (NOT_JUDGED, ("m55_he",))
    assert "PACKED is compressed" in result.sentence
    assert _kept(judged((packed, M55_HE), (packed, updated(M55_HE))))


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
