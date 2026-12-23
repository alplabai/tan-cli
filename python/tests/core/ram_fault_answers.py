# SPDX-License-Identifier: Apache-2.0
"""J-Link's answers to `ram_run.FAULT_LINES` (tan-cli#1721).

The register values were read on an E1M-AEN803, the same with J-Link V9.74 and V10.16; the comment
beside each names the program. The layout copies recorded output, but the text here is no recording.
Not from a board: `NO_ANSWER`, and values that a test makes up itself."""
from __future__ import annotations

#: `(ICSR, ICSR 100 ms later)`
THREAD = (0x00400000, 0x00400000)  # busy, asleep for ever, returned from `main`, or printing
SYSTICK = (0x0440F80F, 0x0440F80F)  # a timer handler that is busy 9 of 10 ms
USAGE_FAULT = (0x0440F806, 0x0440F806)  # stack overflow
SVCALL = (0x0440F80B, 0x0440F80B)  # `k_panic()` or a failed `__ASSERT` in `main`
HARD_FAULT = (0x0440F003, 0x0440F003)  # `k_panic()` in a timer handler; HFSR is `FORCED`
#: CFSR and HFSR were 0 in every program but that one.
FORCED = 0x40000000
#: The core did not answer the first read.
NO_ANSWER = None


def answers(core: tuple[int, int] | None, cfsr: int = 0, hfsr: int | None = None,
            slept: str = "Sleep(100 ms)") -> str:
    """`slept`: V10.16 prints `Sleep(100 ms)` and V9.74 `Sleep(100)`."""
    if core is None:
        return "J-Link>mem32 0xE000ED04, 0x1\nCould not read memory.\n"
    if hfsr is None:
        hfsr = FORCED if core == HARD_FAULT else 0
    return (f"J-Link>mem32 0xE000ED04, 0x1\nE000ED04 = {core[0]:08X} \n"
            f"J-Link>mem32 0xE000ED28, 0x2\nE000ED28 = {cfsr:08X} {hfsr:08X} \n"
            f"J-Link>Sleep 100\n{slept}\n"
            f"J-Link>mem32 0xE000ED04, 0x1\nE000ED04 = {core[1]:08X} \n")
