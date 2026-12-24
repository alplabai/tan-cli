# SPDX-License-Identifier: Apache-2.0
"""The cache lines of the `--ram` load script (tan-cli#1698), for transcripts that were recorded
before the script had them.

SYNTHETIC: tan's authors wrote the answers. `test_ram_cache` checks that `WRITES` and the CCR reads
are what the recorded `ram-start-caches` sessions of J-Link V9.74 and V10.16 have. `GEOMETRY` is
recorded, the same in both. `CCR_ON` is what the program in MRAM left on a board."""
from __future__ import annotations

GEOMETRY = "D-Cache L1: 32 KB, 256 Sets, 32 Bytes/Line, 4-Way\n"
CCR_ON, CCR_OFF = 0x000B0201, 0x00000201


def ccr(value: int | None) -> str:
    said = "Could not read memory.\n" if value is None else f"E000ED14 = {value:08X} \n"
    return f"J-Link>mem32 0xE000ED14, 0x1\n{said}"


def _w4(address: int, value: int) -> str:
    return f"J-Link>w4 0x{address:X} 0x{value:X}\nWriting {value:08X} -> {address:08X}\n"


#: Written out here and not taken from `tan.core.ram_cache`, so that the tests check it.
WRITES = (
    _w4(0xE000ED14, 0x201)
    + "".join(_w4(0xE000EF74, way * 0x40000000 + index * 32) for way in range(4) for index in range(256))
    + _w4(0xE000EF50, 0)
)


def with_caches(
    transcript: str, *, before: int | None = CCR_ON, load: int | None = CCR_OFF,
    start: int | None = CCR_OFF,
) -> str:
    """`transcript` as a session with the cache lines would have printed it."""
    out, done = transcript, ""
    for marker, text in (
            ("J-Link>WReg MSPLIM_S ", ccr(before)), ("J-Link>loadbin ", WRITES + ccr(load)),
            ("J-Link>mem32 0xE000EDF0, 0x1\n", ccr(start))):
        head, found, out = out.partition(marker)
        assert found, f"the transcript has no `{marker}`"
        done += f"{head}{text}{found}"
    return done + out
