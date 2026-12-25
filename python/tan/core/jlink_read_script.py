# SPDX-License-Identifier: Apache-2.0
"""The J-Link commands that a session of `tan flash` may send when it only reads (tan-cli#1693). Pure.

This is a list of what is allowed, so a command that nobody thought of is refused: every way to load,
erase, reset, or write the memory or a register is left out. Halting the core (`h`) and letting it go on
(`g`) are in it, because the halt check and the halted read-back need them."""
from __future__ import annotations

import re

_NUMBER = r"(?:0x[0-9A-Fa-f]+|\d+)"
_PATH = r'(?:"[^"\r\n]+"|\S+)'
_ALLOWED = re.compile(
    r"ShowEmuList|SelectEmuBySN [A-Za-z0-9_/-]+|si SWD|speed \w+|device \S+|connect|h|g|exit"
    rf"|SWDSelect|SWDReadDP 0|sleep \d+|mem32 {_NUMBER}(?:, ?| ){_NUMBER}|savebin {_PATH} {_NUMBER} {_NUMBER}", re.I)


def refuse_others(script: str, session: str = "session") -> None:
    """`ValueError` with the first line of `script` that is not on the list."""
    for line in script.split("\n"):
        if line and _ALLOWED.fullmatch(line) is None:
            raise ValueError(f"the {session} only reads, so tan does not send J-Link the line {line!r}")
