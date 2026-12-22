# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: decoding the boot list from memory bytes."""
from __future__ import annotations

import hashlib
import random
from dataclasses import replace

import pytest

from core.atoc_bytes import ALP_HE, ALP_HP, DEVICE, HE, REGION, Prog, memory, package
from tan.core import atoc_table
from tan.core.atoc_table import (
    DAMAGED,
    EMPTY,
    OK,
    UNKNOWN_FORMAT,
    UNREADABLE,
    parse_atoc,
    parse_package,
)

BASE = REGION.mram_start
SIZE = REGION.end - BASE


def _parse(*progs: Prog, **options):
    data, _ = package(*progs, **options)
    return parse_atoc(memory(data, *progs), BASE, REGION)


def test_every_field_of_a_two_program_list_is_decoded():
    data, _ = package(DEVICE, ALP_HE, ALP_HP)
    table = parse_atoc(memory(data, ALP_HE, ALP_HP), BASE, REGION)
    assert (table.state, table.package_start, table.package_size) == (
        OK, REGION.end - len(data), len(data)
    )
    device, he, hp = table.entries
    assert (device.name, device.type, device.core, device.version) == ("DEVICE", 3, None, "0.5.0")
    assert device.image_matches is True and device.image_address > table.package_start
    assert (he.name, he.core, he.flags, he.version) == ("ALP-HE", "M55_HE", 0x43, "1.0.0")
    assert (he.image_address, he.size, he.load_address_raw) == (HE, len(ALP_HE.image), None)
    assert he.signed_hash == hashlib.sha256(ALP_HE.image).hexdigest()
    assert (he.key_certificates, he.image_matches) == (2, True)
    assert (hp.name, hp.core) == ("ALP-HP", "M55_HP")


@pytest.mark.parametrize(
    "bits, core",
    [(0, "A32_0"), (1, "A32_1"), (2, "M55_HP"), (3, "M55_HE"), (4, None), (0xF, None)],
)
def test_the_core_is_named_only_for_proven_values(bits, core):
    table = _parse(replace(ALP_HE, flags=0x40 | bits))
    assert table.state == OK and table.entries[0].core == core


def test_a_program_that_is_loaded_encrypted_or_compressed_keeps_those_facts():
    loaded, secret, packed = _parse(
        replace(ALP_HE, address=None, flags=0x63, load=0x98000000),
        Prog(b"SECRET", 0xE2, load=0x94000000, encrypted=1),
        Prog(b"PACKED", 0x71, load=0x62000000, entry_size=100),
    ).entries
    assert loaded.load_address_raw == 0x98000000 and loaded.image_matches is True
    assert secret.image_matches is None and packed.image_matches is None
    assert packed.size == 100


def test_the_header_text_and_the_key_certificates_are_exposed():
    table = _parse(DEVICE, ALP_HE, replace(ALP_HP, key=b"other"), text=b"PART-1")
    assert table.header_text == "PART-1" and table.region == REGION
    device, he, hp = (e.key_chain_hash for e in table.entries)
    assert len(he) == 64 and device == he != hp


def test_a_program_that_runs_from_below_into_the_package_is_damaged():
    """The first 0x100 bytes of the package hold no certificate, so only the package limit
    itself finds this."""
    data, _ = package(ALP_HE, gap=0x100)
    crossing = replace(ALP_HE, address=REGION.end - len(data) - len(ALP_HE.image) + 0x10)
    data, _ = package(crossing, gap=0x100)
    table = parse_atoc(memory(data), BASE, REGION)
    assert table.state == DAMAGED and "overlaps the boot list" in table.reason


def test_overlaps_are_found_before_anything_is_hashed(monkeypatch):
    big = replace(ALP_HE, image=b"x" * 0x8000)
    whole = memory(package(big, replace(ALP_HP, address=HE))[0], big)

    def hashed(*_args):
        raise AssertionError("hashed a program of an overlapping list")

    monkeypatch.setattr(atoc_table.hashlib, "sha256", hashed)
    assert parse_atoc(whole, BASE, REGION).state == DAMAGED


def test_the_number_of_entries_is_limited():
    many = [Prog(b"P%d" % i, 0x43, image=b"%032d" % i) for i in range(33)]
    assert _parse(*many[:32]).state == OK
    assert _parse(*many).state == UNKNOWN_FORMAT


def test_an_unsigned_entry_has_no_key_certificates():
    entry = _parse(replace(ALP_HE, key_certs=0)).entries[0]
    assert (entry.key_certificates, entry.key_chain_hash) == (0, "")


def test_a_stored_program_that_changed_does_not_match_its_signed_hash():
    data, _ = package(DEVICE, ALP_HE)
    table = parse_atoc(memory(data), BASE, REGION)  # the program itself is not there
    assert [e.image_matches for e in table.entries] == [True, False]


def test_the_package_alone_is_enough_and_leaves_the_program_unchecked():
    data, _ = package(DEVICE, ALP_HE)
    window = memory(data)[REGION.atoc_start - BASE :]
    table = parse_atoc(window, REGION.atoc_start, REGION)
    assert table.state == OK and table.entries[1].image_matches is None


def test_a_package_file_is_exactly_one_package():
    data, _ = package(DEVICE, ALP_HE)
    table = parse_package(data, REGION)
    assert table.state == OK and len(data) < REGION.end - REGION.atoc_start
    assert table.entries[1].image_matches is None
    for wrong in (b"\xff" * 16 + data, data[16:], data[:-1], b"\xff" * 64, b"x", bytes(SIZE + 1)):
        assert parse_package(wrong, REGION).state in (DAMAGED, UNREADABLE)
    assert parse_package(b"", REGION).state == parse_package(None, REGION).state == UNREADABLE


def test_a_package_that_starts_below_the_window_says_where_to_read_from():
    big = replace(DEVICE, image=b"x" * 40000)
    data, _ = package(big)
    window = memory(data)[REGION.atoc_start - BASE :]
    table = parse_atoc(window, REGION.atoc_start, REGION)
    assert (table.state, table.needed_from) == (UNREADABLE, REGION.end - len(data))
    assert parse_atoc(memory(data)[table.needed_from - BASE :], table.needed_from, REGION).state == OK


@pytest.mark.parametrize("fill", [b"\x00", b"\xff"])
def test_empty_needs_a_blank_region_and_no_signature_anywhere(fill):
    blank = fill * SIZE
    assert parse_atoc(blank, BASE, REGION).state == EMPTY
    # Programs below the region do not matter, a stray signature does.
    assert parse_atoc(b"code" + blank[4:], BASE, REGION).state == EMPTY
    assert parse_atoc(b"OEMTOC01" + blank[8:], BASE, REGION).state == DAMAGED
    assert parse_atoc(b"OEMTOC02" + blank[8:], BASE, REGION).state == DAMAGED
    one_byte = bytearray(blank)
    one_byte[REGION.atoc_start - BASE] ^= 1
    assert parse_atoc(bytes(one_byte), BASE, REGION).state == DAMAGED


def test_a_region_blank_in_two_different_ways_is_not_empty():
    assert parse_atoc(b"\xff" * (SIZE - 16) + bytes(16), BASE, REGION).state == DAMAGED


@pytest.mark.parametrize(
    "window, base",
    [
        (None, BASE),
        (b"", BASE),
        (b"\xff" * (SIZE - 1), BASE),
        (b"\xff" * 0x7000, REGION.atoc_start + 0x1000),
        (b"\xff" * 16, REGION.end - 16),
        (b"\xff" * SIZE, REGION.end),
    ],
)
def test_a_window_that_does_not_cover_the_region_is_unreadable(window, base):
    assert parse_atoc(window, base, REGION).state == UNREADABLE


@pytest.mark.parametrize(
    "state, progs, options",
    [
        (DAMAGED, (ALP_HE,), {"crc": 1}),
        (DAMAGED, (ALP_HE,), {"count": 0}),
        (DAMAGED, (), {}),
        (DAMAGED, (ALP_HE,), {"count": 2}),
        (DAMAGED, (ALP_HE, ALP_HP), {"count": 1}),
        (DAMAGED, (ALP_HE,), {"count": 0xFFFF}),
        (DAMAGED, (ALP_HE, ALP_HP), {"same_object": True}),
        (DAMAGED, (ALP_HE,), {"signature": b"NOTATOC1"}),
        (UNKNOWN_FORMAT, (ALP_HE,), {"word_c": 0x00030020}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, size_digits=0x481),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, size_digits=480),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, pad=b"\0\0\0\1"),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, version=0x01000001),), {}),
        (UNKNOWN_FORMAT, (ALP_HE,), {"signature": b"OEMTOC02"}),
        (UNKNOWN_FORMAT, (ALP_HE,), {"entry_length": 0x30}),
        (DAMAGED, (ALP_HE, replace(ALP_HP, address=HE + 16)), {}),
        (DAMAGED, (replace(ALP_HE, content_magic=b"xxxx"),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, record_count=2),), {}),
        (DAMAGED, (replace(ALP_HE, key_certs=5),), {}),
        (DAMAGED, (replace(ALP_HE, entry_size=7),), {}),
        (DAMAGED, (replace(ALP_HE, image=b""),), {}),
        (DAMAGED, (replace(ALP_HE, load=0x98000000),), {}),
        (DAMAGED, (replace(ALP_HE, flags=0x63),), {}),
        (DAMAGED, (replace(ALP_HE, encrypted=1),), {}),
        (DAMAGED, (replace(ALP_HE, flags=0xC3),), {}),
        (DAMAGED, (replace(ALP_HE, name=b""),), {}),
        (DAMAGED, (replace(ALP_HE, name=b"A\0B"),), {}),
        (DAMAGED, (replace(ALP_HE, name=b"\xff\xfe"),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, address=0x70000000),), {}),
        (UNKNOWN_FORMAT, (replace(ALP_HE, address=REGION.end),), {}),
        (DAMAGED, (replace(ALP_HE, address=REGION.end - 0x300),), {}),
    ],
)
def test_what_does_not_fit_the_layout_is_named_and_has_no_entries(state, progs, options):
    data, _ = package(*progs, **options)
    table = parse_atoc(memory(data), BASE, REGION)
    assert (table.state, table.entries) == (state, ())
    assert table.reason


def test_a_checksum_error_is_found_for_every_byte_of_the_list():
    data, _ = package(DEVICE, ALP_HE)
    whole = memory(data, ALP_HE)
    for offset in range(SIZE - 0x70, SIZE):
        broken = bytearray(whole)
        broken[offset] ^= 0x01
        assert parse_atoc(bytes(broken), BASE, REGION).state != OK, hex(offset)


def test_random_and_mutated_bytes_never_raise():
    rng = random.Random(1696)
    data, _ = package(DEVICE, ALP_HE, ALP_HP)
    low = REGION.atoc_start
    whole = memory(data)[low - BASE :]
    for _ in range(300):
        assert parse_atoc(rng.randbytes(len(whole)), low, REGION).state == DAMAGED
        broken = bytearray(whole)
        for _ in range(rng.randrange(1, 6)):
            broken[rng.randrange(len(broken) - len(data), len(broken))] = rng.randrange(256)
        parse_atoc(bytes(broken), low, REGION)


def test_random_bytes_behind_a_valid_checksum_never_raise():
    """The checksum stops most damage early, so go past it: random entry words, right sum."""
    rng = random.Random(7)
    for _ in range(500):
        prog = replace(
            ALP_HE,
            flags=rng.getrandbits(32), kind=rng.getrandbits(32), version=rng.getrandbits(32),
            name=rng.randbytes(8), load=rng.getrandbits(32), encrypted=rng.getrandbits(32),
            address=rng.randrange(0, 0xE0000000), entry_size=rng.getrandbits(32),
            pad=rng.choice([bytes(4), rng.randbytes(4)]),
        )
        assert _parse_only(prog).state in (DAMAGED, UNKNOWN_FORMAT)


def _parse_only(prog: Prog):
    return parse_atoc(memory(package(prog)[0]), BASE, REGION)
