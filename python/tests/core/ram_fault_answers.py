# SPDX-License-Identifier: Apache-2.0
"""J-Link's answers to `ram_run.FAULT_LINES` (tan-cli#1721).

SYNTHETIC: no J-Link printed them for these addresses. The shapes are those of recorded sessions:
`mem32` of one and of several words, `Sleep(200 ms)`, and the echo of a command."""
from __future__ import annotations

#: `(ICSR, ICSR 100 ms later)`; `NO_ANSWER`: the core did not answer the first read.
THREAD, USAGE_FAULT, NO_ANSWER = (0, 0), (0x00000806, 0x00000806), None


def answers(core: tuple[int, int] | None, cfsr: int = 0x00100000, hfsr: int = 0) -> str:
    if core is None:
        return "J-Link>mem32 0xE000ED04, 0x1\nCould not read memory.\n"
    return (f"J-Link>mem32 0xE000ED04, 0x1\nE000ED04 = {core[0]:08X} \n"
            f"J-Link>mem32 0xE000ED28, 0x2\nE000ED28 = {cfsr:08X} {hfsr:08X} \n"
            "J-Link>Sleep 100\nSleep(100 ms)\n"
            f"J-Link>mem32 0xE000ED04, 0x1\nE000ED04 = {core[1]:08X} \n")
