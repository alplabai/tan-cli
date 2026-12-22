# SPDX-License-Identifier: Apache-2.0
"""Synthetic boot-list (ATOC) packages for the tests: made-up programs and zeroed keys and
signatures in the layout `tan.core.atoc_table` decodes. No vendor output is in here."""
from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass, replace

from tan.core.atoc_region import AtocRegion
from tan.core.setools_scratch import AtocReport

#: A small invented MRAM: 256 KiB, the last 32 KiB set aside for the list.
REGION = AtocRegion(0x80000000, 0x80038000, 0x80040000)
HE, HP = 0x80010000, 0x80020000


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


DEVICE = Prog(b"DEVICE", 0x0F, b"device configuration " * 9, kind=3, version=0x00050000)
ALP_HE = Prog(b"ALP-HE", 0x43, address=HE)
ALP_HP = Prog(b"ALP-HP", 0x42, b"program two " * 50, address=HP)


def _certificates(p: Prog, flash: int) -> bytes:
    key = struct.pack("<4s3I", b"ckBS", 0x10000, 0x20, 0).ljust(0x80, b"\0") + bytes(384)
    length = len(p.image) if p.stated_length is None else p.stated_length
    body = struct.pack("<4s3I", p.content_magic, 0x10000, 0x77, p.record_count << 16)
    body = body.ljust(0x1B0, b"\0") + (p.digest or hashlib.sha256(p.image).digest())
    body += struct.pack("<3I", p.load, int(str(length), 16), p.encrypted)
    return key * p.key_certs + body + bytes(384) + struct.pack("<2I", flash + 0x10000000, length)


def package(
    *progs: Prog, count: int | None = None, signature: bytes = b"OEMTOC01",
    entry_length: int = 0x20, crc: int | None = None, same_object: bool = False,
) -> tuple[bytes, AtocReport]:
    """The package bytes (they end at `REGION.end`) and what its map file would say."""
    header = REGION.end - 0x10 - 0x20 * (len(progs) + 1)
    blobs, spots, at = [], [], 0
    for p in progs:
        size = len(_certificates(p, REGION.mram_start))
        blobs.append((at, p))
        at += size + (len(p.image) + -len(p.image) % 16 if p.address is None else 0) + 8
    start = header - at
    body = b""
    for offset, p in blobs:
        obj = start + offset
        stored = p.address
        if stored is None:
            stored = obj + len(_certificates(p, REGION.mram_start))
        body += _certificates(p, stored)
        body += (p.image + bytes(-len(p.image) % 16) if p.address is None else b"") + bytes(8)
        spots.append(start if same_object else obj)
    n = len(progs) if count is None else count
    table = struct.pack("<8s2I16s", signature, n << 16 | entry_length, 0x00020020, b"PART")
    for p, obj in zip(progs, spots):
        size = len(p.image) if p.entry_size is None else p.entry_size
        table += struct.pack("<5I8s4x", obj, size, p.kind, p.flags, p.version, p.name)
    crc = zlib.crc32(table) if crc is None else crc
    data = body + table + struct.pack("<4I", crc, header, start, at + len(table) + 0x10)
    report = AtocReport(
        tuple((p.name.decode("latin-1"), hex(o)) for p, o in zip(progs, spots)), len(data)
    )
    return data, report


def memory(data: bytes, *progs: Prog) -> bytes:
    """The whole MRAM holding `data` and every program that is stored outside it."""
    size = REGION.end - REGION.mram_start
    out = bytearray(b"\xff" * (size - len(data)) + data)
    for p in progs:
        if p.address is not None:
            offset = p.address - REGION.mram_start
            out[offset : offset + len(p.image)] = p.image
    return bytes(out)


def writes_for(data: bytes, *progs: Prog) -> list[tuple[int, int]]:
    """The ranges a run writes for this package and its programs."""
    apps = [(p.address, len(p.image)) for p in progs if p.address is not None]
    return [*apps, (REGION.end - len(data), len(data))]


def updated(p: Prog) -> Prog:
    """The same slot with a new version of the program."""
    return replace(p, image=p.image + b"newer", version=0x01010000)
