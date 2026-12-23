# SPDX-License-Identifier: Apache-2.0
"""The reset at the end of a Flow D write session. Only this module knows its lines. Pure."""
from __future__ import annotations

#: PIN reset (`RSetType 2`), then run: the Secure Enclave boot ROM re-reads and boots the ATOC,
#: exactly as it does after an SE-UART burn. A core reset would leave the SE out of the loop.
RESET_TAIL = ("RSetType 2", "r", "g")
#: The line of `RESET_TAIL` that resets. J-Link's echo of it shows that the reset was sent.
RESET_COMMAND = "r"


def split_tail(script: str) -> tuple[list[str], list[str]]:
    """The lines of a write session before the reset, and the reset lines (none when the script
    has no reset). Neither has the final `exit`."""
    lines = [line for line in script.splitlines() if line.strip()]
    if lines and lines[-1].strip().lower() == "exit":
        lines.pop()
    first = RESET_TAIL[0].lower()
    at = next((i for i, line in enumerate(lines) if line.strip().lower() == first), len(lines))
    return lines[:at], lines[at:]
