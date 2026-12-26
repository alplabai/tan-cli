# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: the signatures in the certificates of a boot-list entry."""
from __future__ import annotations

import random
import struct
from dataclasses import replace

import pytest

from tan.core.atoc_signature import INVALID, NOT_CHECKED, VALID, check_certificates
from tan.core.atoc_table import parse_atoc
from tests.core.atoc_bytes import ALP_HE, REGION, Prog, memory, package

KEY_CERT = 0x72 * 4 + 384
CONTENT_CERT = 0x77 * 4 + 384
LOADED = Prog(b"RAMAPP", 0x62, load=0x50000000)


def chain(prog):
    """The certificates of the only entry of a package."""
    whole = memory(package(prog)[0])
    entry = parse_atoc(whole, REGION.mram_start, REGION).entries[0]
    start = entry.object_address - REGION.mram_start
    return whole[start : start + KEY_CERT * prog.key_certs + CONTENT_CERT]


def flipped(data, offset, bit=0):
    out = bytearray(data)
    out[offset] ^= 1 << bit
    return bytes(out)


@pytest.mark.parametrize("prog", [
    ALP_HE, LOADED, replace(ALP_HE, key=b"other"), replace(ALP_HE, key_certs=0),
    replace(ALP_HE, key_certs=1), replace(LOADED, key_certs=3)])
def test_a_good_chain(prog):
    assert check_certificates(chain(prog), prog.key_certs) == (VALID, "")


#: Offsets in each certificate: first and last byte of the modulus, the 20 bytes after it, then
#: a field of its own, the last signed byte, and the first and last byte of the signature.
@pytest.mark.parametrize("cert,offset", [
    (c, o) for c in (0, 1) for o in (16, 399, 400, 419, 420, 424, 455, 456, 839)
] + [(2, o) for o in (16, 399, 400, 419, 420, 0x1B0, 0x1D0, 475, 476, 859)])
@pytest.mark.parametrize("bit", [0, 7])
def test_one_wrong_bit_in_any_certificate(cert, offset, bit):
    broken = flipped(chain(ALP_HE), cert * KEY_CERT + offset, bit)
    status, why = check_certificates(broken, 2)
    assert status == INVALID and why == "the signature of a certificate is not valid"


@pytest.mark.parametrize("key_certs", [1, 2])
def test_certificates_with_right_signatures_that_do_not_belong_together(key_certs):
    broken = chain(replace(ALP_HE, broken_link=True, key_certs=key_certs))
    assert check_certificates(broken, key_certs) == (
        INVALID, "the certificates do not belong together")


def test_the_last_link_is_checked_too():
    """The key certificates of one signing run with the content certificate of another."""
    ours, theirs = chain(ALP_HE), chain(replace(ALP_HE, key=b"other"))
    mixed = ours[: 2 * KEY_CERT] + theirs[2 * KEY_CERT :]
    assert check_certificates(mixed, 2) == (INVALID, "the certificates do not belong together")


@pytest.mark.parametrize("cert,offset", [
    (c, o) for c in (0, 1, 2) for o in (0, 4, 8, 10, 12, 15)])
def test_an_unknown_certificate_header_is_not_judged(cert, offset):
    broken = flipped(chain(ALP_HE), cert * KEY_CERT + offset, 2)
    status, why = check_certificates(broken, 2)
    assert status == NOT_CHECKED and why == "a certificate has a header tan has not seen before"


@pytest.mark.parametrize("modulus", [
    bytes(384), bytes(383) + b"\1", b"\xff" * 383 + b"\xfe", b"\xff" * 384])
def test_a_modulus_that_is_none(modulus):
    data = chain(replace(ALP_HE, key_certs=0))
    for signature in (bytes(384), b"\xff" * 384, b"\1" + bytes(383)):
        broken = data[:16] + modulus + data[400:476] + signature
        assert check_certificates(broken, 0)[0] == INVALID


def test_a_signature_as_large_as_the_modulus():
    """`signature + modulus` gives the same power; only the smaller number is a signature."""
    for number in range(1000):  # about one in 40 fits in the field
        data = chain(replace(ALP_HE, key_certs=0, image=b"%d" % number))
        larger = int.from_bytes(data[476:], "little") + int.from_bytes(data[16:400], "big")
        if not larger >> 3072:
            break
    assert check_certificates(data, 0)[0] == VALID
    assert check_certificates(data[:476] + larger.to_bytes(384, "little"), 0)[0] == INVALID


def test_any_bytes_never_raise():
    rng = random.Random(1696)
    good = chain(ALP_HE)
    for length in (0, 1, 15, 16, 300, KEY_CERT, len(good) - 1):
        assert check_certificates(good[:length], 2)[0] != VALID
    for _ in range(50):
        assert check_certificates(rng.randbytes(len(good)), 2)[0] == NOT_CHECKED
        header = struct.pack("<4s3I", b"ccBS", 0x10000, 0x77, 0x1010F)
        assert check_certificates(header + rng.randbytes(CONTENT_CERT - 16), 0)[0] == INVALID
