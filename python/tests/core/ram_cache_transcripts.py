# SPDX-License-Identifier: Apache-2.0
"""The cache lines of the `--ram` load script (tan-cli#1698, tan-cli#1750), for transcripts that were
recorded before the script had them.

SYNTHETIC: tan's authors wrote the answers. The forms are recorded ones: `w4`, `verifybin` and `mem32`
from several sessions of J-Link V10.16, and the core that halts itself behind a `BKPT` from
`ram-start-halted`. Nobody has recorded a session with the routine yet. `GEOMETRY` is
recorded, the same in V9.74 and V10.16. `CCR_ON` is what the program in MRAM left on a board."""
from __future__ import annotations

GEOMETRY = "D-Cache L1: 32 KB, 256 Sets, 32 Bytes/Line, 4-Way\n"
#: Recorded in `halt-check` (V10.16). The answer to `= 1` is not recorded.
KEEP = "J-Link>exec SetRestartOnClose = 0\nOK (returned: 1)\n"
LET_RUN = "J-Link>exec SetRestartOnClose = 1\nOK (returned: 0)\n"
CCR_ON, CCR_OFF = 0x000B0201, 0x00000201


def ccr(value: int | None) -> str:
    said = "Could not read memory.\n" if value is None else f"E000ED14 = {value:08X} \n"
    return f"J-Link>mem32 0xE000ED14, 0x1\n{said}"


def _w4(address: int, value: int) -> str:
    return f"J-Link>w4 0x{address:X} 0x{value:X}\nWriting {value:08X} -> {address:08X}\n"


#: The routine as the assembler gave it. Written out here and not taken from `tan.core`, so that the
#: tests check it.
ROUTINE = """
    00000000 00000041 000000A7 000000A7 000000A7 000000A7 000000A7 000000A7 000000A7
    000000A7 000000A7 000000A7 000000A7 000000A7 000000A7 000000A7 4E224F21 F8C72000
    F3BF0084 F3BF8F4F F0008F6F 4613F829 71E0F641 1274F8C7 4180F111 3920D3FA F3BFD5F8
    F8C78F4F F3BF0250 F3BF8F4F F0008F6F 6834F815 5080F8D7 B95A4812 310CF404 5F40F5B1
    F025D106 4F0F4170 D10142B9 6038A70E 8F4FF3BF E7FEBE00 F6412200 F8C671E0 F8D61210
    F3C44200 44225480 4180F111 3920D3F5 4770D5F3 E000ED00 E001E000 7A17501C 001FE019
    00000000
""".split()
WRITES = (
    _w4(0xE000ED14, 0x201)
    + "".join(f"J-Link>w4 0x{4 * n:08X} 0x{word}\nWriting {word} -> {4 * n:08X}\n"
              for n, word in enumerate(ROUTINE))
    + _w4(0xE000ED08, 0)
)


def _verified(name: str, address: int, size: int, folder: str) -> str:
    return (f"J-Link>verifybin {folder}{name} 0x{address:X}\nLoading binary file {folder}{name}\n"
            f"Reading {size} bytes data from target memory @ 0x{address:08X}.\nVerify successful.\n")


def ran(*, dhcsr: int = 0x04130003, pc: int = 0xA4, r0: int = 0x7A17501C, valid: int = 0,
        mscr: int = 0x00003002, ccsidr: int = 0xF01FE019, ipsr: str = "000 (NoException)", folder: str = "") -> str:
    """The gates, the run and the registers behind it."""
    regs = (f"PC = {pc:08X}, CycleCnt = 0010C2E8\n"
            f"R0 = {r0:08X}, R1 = FFFFFFE0, R2 = {valid:08X}, R3 = 00000400\n"
            f"R4 = {mscr:08X}, R5 = {ccsidr:08X}, R6 = E001E000, R7 = E000ED00\n"
            f"XPSR = 81000000: APSR = Nzcvq, EPSR = 01000000, IPSR = {ipsr}\n")
    return (_verified("cache-routine.bin", 0, 220, folder) + _verified("cache-vtor.bin", 0xE000ED08, 4, folder)
            + "J-Link>SetPC 0x40\nJ-Link>WReg XPSR 0x41000000\nXPSR = 0x41000000\n"
            "J-Link>WReg R0 0x0\nR0 = 0x00000000\nJ-Link>g\nMemory map 'after startup completion point' is active\nOK\n"
            f"J-Link>Sleep 100\nSleep(100 ms)\nJ-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = {dhcsr:08X} \n"
            f"J-Link>halt\nOK\n{regs}J-Link>Regs\n{regs}"
            + _verified("cache-result.bin", 0xD8, 4, folder))


def with_caches(
    transcript: str, *, before: int | None = CCR_ON, load: int | None = CCR_OFF,
    start: int | None = CCR_OFF, run: str | None = None,
) -> str:
    """`transcript` as a session with the cache lines would have printed it."""
    out, done = transcript, ""
    for marker, text in (
            ("J-Link>WReg MSPLIM_S ", ccr(before) + KEEP),
            ("J-Link>loadbin ", WRITES + (ran() if run is None else run) + ccr(load)),
            ("J-Link>mem32 0xE000EDF0, 0x1\n", ccr(start) + LET_RUN)):
        head, found, out = out.partition(marker)
        assert found, f"the transcript has no `{marker}`"
        done += f"{head}{text}{found}"
    return done + out
