# SPDX-License-Identifier: Apache-2.0
"""A small ELF32 with LOAD segments and named-by-flags sections, for the shared-memory tests
(tan-cli#1699)."""
from __future__ import annotations

import struct

PROGBITS, NOBITS = 1, 8
WRITE, ALLOC, TLS = 0x1, 0x2, 0x400
#: The TCM sizes and SRAM0 of the invented part, as `sram_banks_kb` rows.
BANKS = [("SRAM0", 4096.0), ("SRAM4_M55_HE_ITCM", 256.0), ("SRAM5_M55_HE_DTCM", 256.0)]
CODE = (0x0, 0x0, 64, 64)


def elf(*, segments=(CODE,), sections=(), entry=0x101) -> bytes:
    """`segments`: `(run address, load address, filesz, memsz)`; `sections`: `(address, size)`
    of a `.bss`-like section, or `(address, size, type, flags)`."""
    rows = [(0, 0, 0, 0)]
    rows += [s if len(s) == 4 else (*s, NOBITS, ALLOC | WRITE) for s in sections]
    shoff = 52 + 32 * len(segments)
    head = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9) + struct.pack(
        "<HHIIIIIHHHHHH", 2, 40, 1, entry, 52, shoff, 0, 52, 32, len(segments), 40, len(rows), 0)
    head += b"".join(struct.pack("<8I", 1, 0, v, p, f, m, 5, 4) for v, p, f, m in segments)
    return head + b"".join(
        struct.pack("<10I", 0, kind, flags, at, 0, size, 0, 0, 4, 0) for at, size, kind, flags in rows)


def binary(size=64, sp=0x20003000, reset=0x101) -> bytes:
    return struct.pack("<II", sp, reset) + bytes(size - 8)
