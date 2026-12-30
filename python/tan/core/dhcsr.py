# SPDX-License-Identifier: Apache-2.0
"""DHCSR (0xE000EDF0), the core's debug status word: its bits, the one parser of J-Link's
output for it, and the lines that halt the core and read it back (tan-cli#1712). Pure.

This module imports nothing from tan: `flash_plan` sends the lines, and the modules that read
transcripts import `flash_plan`."""
from __future__ import annotations

import re

ADDRESS = "0xE000EDF0"
C_DEBUGEN = 1 << 0
C_HALT = 1 << 1
S_HALT = 1 << 17
S_SLEEP = 1 << 18
S_LOCKUP = 1 << 19
S_RETIRE_ST = 1 << 24
S_RESET_ST = 1 << 25
#: The bits that exist: 26 to 16, 6, 5 and 3 to 0 (`DCB_DHCSR_*` in Arm's CMSIS 6, `core_cm55.h`).
DEFINED = 0x07FF006F
#: What a debug access port returns when nothing answers. Every bit is set, S_HALT too.
NO_ANSWER = 0xFFFFFFFF

#: Halt the core, then read the proof.
HALT_LINES = ("h", f"mem32 {ADDRESS}, 0x1")
#: Sent after `connect` and before the first `loadbin`. `SetSkipProgOnCRCMatch = 0`: J-Link
#: must not skip a sector because a debug read says that it already matches.
PRE_WRITE_LINES = ("exec SetSkipProgOnCRCMatch = 0", *HALT_LINES)

#: `E000EDF0 = 00130003`. The echo of the command has no `=`.
WORD = r"\b(?:0x)?E000EDF0\s*=\s*(?:0x)?(?P<word>[0-9A-Fa-f]{8})\b"
_WORD = re.compile(WORD, re.I)


def samples(transcript: str) -> list[int]:
    """Every DHCSR word in the transcript, in order."""
    return [int(word, 16) for word in _WORD.findall(transcript)]


def proves_halt(value: int | None) -> bool:
    """`value` is a real DHCSR word of a core that the debugger holds halted."""
    wanted = C_DEBUGEN | C_HALT | S_HALT
    return value is not None and value != NO_ANSWER and value & wanted == wanted


def is_real(value: int | None) -> bool:
    """A word that the core can have given: not 0, and no bit that DHCSR does not have. So the word that
    tan writes to it (key 0xA05F) is none."""
    return bool(value) and not value & ~DEFINED


def describe(value: int | None) -> str:
    """Why `value` is no proof of a halt, for a message."""
    if value is None:
        return "its DHCSR could not be read"
    if value == NO_ANSWER:
        return "DHCSR reads 0xFFFFFFFF, so debug access did not answer"
    missing = [
        name for name, bit in (("C_DEBUGEN", C_DEBUGEN), ("C_HALT", C_HALT), ("S_HALT", S_HALT))
        if not value & bit
    ]
    return f"DHCSR reads 0x{value:08X}: {', '.join(missing)} clear"
