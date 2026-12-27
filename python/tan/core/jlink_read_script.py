# SPDX-License-Identifier: Apache-2.0
"""The J-Link commands that a session may send when it only reads, or only halts the core (tan-cli#1693).
Pure.

This is a list of what is allowed, so a command that nobody thought of is refused: every way to load,
erase, reset, or write the memory or a register is left out. Halting the core (`h`) and letting it go on
(`g`) are in it, because the halt check and the halted read-back need them."""
from __future__ import annotations

import re
from enum import StrEnum


class Only(StrEnum):
    """What a session does that tan may run again. There is no value for a write, a RAM load or a reset."""

    #: it reads, and may halt the core for that
    READS = "only reads"
    #: the same, and the core may stay halted. Also with the lines that choose the access port.
    HALTS = "only halts the core and reads"


class NotAllowed(ValueError):
    """The script has a line that such a session does not need."""


_NUMBER = r"(?:0x[0-9A-Fa-f]+|\d+)"
_PATH = r'(?:"[^"\r\n]+"|\S+)'
_ALLOWED = re.compile(
    r"ShowEmuList|SelectEmuBySN [A-Za-z0-9_/-]+|si SWD|speed \w+|device \S+|connect|h|g|exit"
    rf"|SWDSelect|SWDReadDP 0|sleep \d+|mem32 {_NUMBER}(?:, ?| ){_NUMBER}"
    rf"|savebin {_PATH} {_NUMBER} {_NUMBER}", re.I)
_HALTS = re.compile(
    r"halt|go|exec SetRestartOnClose = 0|exec InhibitConnectRetries = 1"
    rf"|exec CORESIGHT_SetIndexAHBAPToUse = \d+|exec CORESIGHT_AddAP = Index=\d+ Type=AHB-AP Addr={_NUMBER}")


def refuse_others(script: str, session: str = "session", only: Only = Only.READS) -> None:
    """`NotAllowed` with the first line of `script` that is not on the list of `only`."""
    for line in script.split("\n"):
        if line and _ALLOWED.fullmatch(line) is None and not (
                only is Only.HALTS and _HALTS.fullmatch(line)):
            raise NotAllowed(f"the {session} {only}, so tan does not send J-Link the line {line!r}")
