# SPDX-License-Identifier: Apache-2.0
"""Synthetic boot-list (ATOC) packages for the tests: made-up programs in the layout
`tan.core.atoc_table` decodes, signed with the invented keys of `atoc_signing`. No vendor
output is in here."""
from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass, replace

from tan.core.atoc_decision import AtocDecision, PlannedWrite, decide
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import parse_atoc, parse_package
from tan.core.setools_scratch import AtocReport
from tests.core.atoc_signing import public, sign

#: A small invented MRAM: 256 KiB, the last 32 KiB set aside for the list.
REGION = AtocRegion(0x80000000, 0x80038000, 0x80040000)
HE, HP = 0x80010000, 0x80020000
SLOTS = {"M55_HE": (HE, HP), "M55_HP": (HP, 0x80030000)}


def startable(address: int, rest: bytes) -> bytes:
    """`rest` with a vector table that the core can start from in place of its first 8 bytes: tan
    refuses to sign any other image (tan-cli#1696)."""
    return struct.pack("<II", 0x20004250, address + 8 | 1) + rest[8:]


@dataclass(frozen=True)
class Prog:
    """One entry. `address=None` stores the image inside the package."""

    name: bytes
    flags: int
    image: bytes = b"program one " * 40
    address: int | None = None
    kind: int = 4
    version: int = 0x01000000
    load: int = 0xFFFFFFFF
    encrypted: int = 0
    key_certs: int = 2
    entry_size: int | None = None
    stated_length: int | None = None
    record_count: int = 1
    content_magic: bytes = b"ccBS"
    digest: bytes | None = None
    size_digits: int | None = None
    pad: bytes = bytes(4)
    key: bytes = b""  # another value: signed with other keys
    broken_link: bool = False  # the key certificates name another next key, rightly signed


DEVICE = Prog(b"DEVICE", 0x0F, b"device configuration " * 9, kind=3, version=0x00050000)
ALP_HE = Prog(b"ALP-HE", 0x43, startable(HE, b"program one " * 40), address=HE)
ALP_HP = Prog(b"ALP-HP", 0x42, startable(HP, b"program two " * 50), address=HP)


def _certificates(p: Prog, flash: int) -> bytes:
    chain = b""
    for number in range(p.key_certs):
        key = struct.pack("<4s3I", b"ckBS", 0x10000, 0x72, 1) + public(p.key, number) + bytes(4)
        key += hashlib.sha256(public(p.key, number + 1) + bytes(p.broken_link)).digest()
        chain += key + sign(key, p.key, number)
    length = len(p.image) if p.stated_length is None else p.stated_length
    digits = int(str(length), 16) if p.size_digits is None else p.size_digits
    flags = p.record_count << 16 | (0x10F if p.load == 0xFFFFFFFF else 0x22F)
    body = struct.pack("<4s3I", p.content_magic, 0x10000, 0x77, flags) + public(p.key, p.key_certs)
    body = body.ljust(0x1B0, b"\0") + (p.digest or hashlib.sha256(p.image).digest())
    body += struct.pack("<3I", p.load, digits, p.encrypted)
    chain += body + sign(body, p.key, p.key_certs)
    return chain + struct.pack("<2I", flash + 0x10000000, length)


def package(
    *progs: Prog, count: int | None = None, signature: bytes = b"OEMTOC01",
    entry_length: int = 0x20, crc: int | None = None, same_object: bool = False,
    word_c: int = 0x00020020, text: bytes = b"PART", gap: int = 0,
) -> tuple[bytes, AtocReport]:
    """The package bytes (they end at `REGION.end`) and what its map file would say."""
    header = REGION.end - 0x10 - 0x20 * (len(progs) + 1)
    blobs, spots, at = [], [], gap
    for p in progs:
        size = len(_certificates(p, REGION.mram_start))
        blobs.append((at, p))
        at += size + (len(p.image) + -len(p.image) % 16 if p.address is None else 0) + 8
    start = header - at
    body = bytes(gap)
    for offset, p in blobs:
        obj = start + offset
        stored = p.address
        if stored is None:
            stored = obj + len(_certificates(p, REGION.mram_start))
        body += _certificates(p, stored)
        body += (p.image + bytes(-len(p.image) % 16) if p.address is None else b"") + bytes(8)
        spots.append(start if same_object else obj)
    n = len(progs) if count is None else count
    table = struct.pack("<8s2I16s", signature, n << 16 | entry_length, word_c, text)
    for p, obj in zip(progs, spots):
        size = len(p.image) if p.entry_size is None else p.entry_size
        table += struct.pack("<5I8s4s", obj, size, p.kind, p.flags, p.version, p.name, p.pad)
    crc = zlib.crc32(table) if crc is None else crc
    data = body + table + struct.pack("<4I", crc, header, start, at + len(table) + 0x10)
    report = AtocReport(
        tuple((p.name.decode("latin-1"), hex(o)) for p, o in zip(progs, spots)), len(data)
    )
    return data, report


def memory(data: bytes, *progs: Prog) -> bytes:
    """The whole MRAM, 0x00 where unused, holding `data` and every program outside it."""
    size = REGION.end - REGION.mram_start
    out = bytearray(bytes(size - len(data)) + data)
    for p in progs:
        if p.address is not None:
            offset = p.address - REGION.mram_start
            out[offset : offset + len(p.image)] = p.image
    return bytes(out)


def write(address: int, data: bytes) -> PlannedWrite:
    return PlannedWrite(address, len(data), hashlib.sha256(data).hexdigest())


def writes_for(data: bytes, *progs: Prog) -> list[PlannedWrite]:
    """What a run writes for this package and its programs."""
    apps = [write(p.address, p.image) for p in progs if p.address is not None]
    return [*apps, write(REGION.end - len(data), data)]


def judged(resident, new, writes=None, report=None, before=None, image=None, slots=SLOTS,
           region=REGION, old_options=None, measured=True, data=None) -> AtocDecision:
    """`decide` for the programs `resident` and `new`. `image` is the whole MRAM as bytes,
    `before` the board's decoded list, `data` the package bytes if they are not the normal ones.
    `measured` is `sector_size_measured`."""
    normal, own = package(*new)
    data = normal if data is None else data
    if image is None:
        image = memory(package(*resident, **(old_options or {}))[0], *resident)
    return decide(
        parse_atoc(image, REGION.mram_start, REGION) if before is None else before,
        parse_package(data, REGION),
        writes_for(data, *new) if writes is None else writes,
        own if report is None else report,
        region,
        slots,
        new_package=data,
        sector_size_measured=measured,
    )


def updated(p: Prog) -> Prog:
    """The same slot with a new version of the program."""
    return replace(p, image=p.image + b"newer", version=0x01010000)
