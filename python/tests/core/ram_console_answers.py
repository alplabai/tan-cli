# SPDX-License-Identifier: Apache-2.0
"""The answers to the lines of the `--ram` load script that clear the RAM console.

SYNTHETIC: tan's authors wrote these lines. The shapes are recorded: `loadbin` as in the
`ram-start` sessions, a `mem8` dump as in the console reads."""
from __future__ import annotations

import re


def dump(address: int, data: bytes) -> str:
    return "".join(f"{address + i:08X} = {' '.join(f'{b:02X}' for b in data[i:i + 16])} \n"
                   for i in range(0, len(data), 16))


def with_console(transcript: str, address: int, data: bytes) -> str:
    """`transcript` of a console read with another text, also a longer one."""
    at = transcript.index(f"{address:08X} = ")
    return transcript[:at] + dump(address, data) + transcript[transcript.index("J-Link>", at):]


def with_clears(transcript: str, script: str, left: bytes = b"") -> str:
    """`transcript` of a load as `script` would have printed it. `left`: what the RAM console still
    has after the zeros were written."""
    said, at = "", 0
    for line in script.partition("\nsetpc ")[0].splitlines():
        if line.startswith("loadbin ") and "zeros-" in line:
            said += (f"J-Link>{line}\n'loadbin': Skipping reset & halt of MCU before download.\n"
                     "Downloading file...\nO.K.\n")
        elif found := re.fullmatch(r"mem8 0x([0-9A-F]+), 0x([0-9A-F]+)", line):
            address, size = (int(n, 16) for n in found.groups())
            said += f"J-Link>{line}\n{dump(address, left[at:at + size].ljust(size, bytes(1)))}"
            at += size
    return transcript.replace("J-Link>setpc ", f"{said}J-Link>setpc ", 1)
