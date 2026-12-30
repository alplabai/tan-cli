# SPDX-License-Identifier: Apache-2.0
"""The J-Link commands that a session may send when it only reads, or only halts the core (tan-cli#1693).
Pure.

This is a list of what is allowed, so a command that nobody thought of is refused: every way to load,
erase, reset, or write the memory or a register is left out. Halting the core (`h`) and letting it go on
(`g`) are in it, because the halt check and the halted read-back need them."""
from __future__ import annotations

import re
from enum import StrEnum
from functools import cache

from tan.core import other_core
from tan.core.ap_access import FIRST
from tan.core.ram_run import E8_SILICON, PROVEN_PORTS


class Only(StrEnum):
    """What a session does that tan may run again. There is no value for a write, a RAM load or a reset."""

    #: it reads, and may halt the core for that
    READS = "only reads"
    #: the same, and the core may stay halted
    HALTS = "only halts the core and reads"


class NotAllowed(ValueError):
    """The script has a line that such a session does not need."""


_NUMBER = r"(?:0x[0-9A-Fa-f]+|\d+)"
_PATH = r'(?:"[^"\r\n]+"|\S+)'
_ALLOWED = re.compile(
    r"ShowEmuList|SelectEmuBySN [A-Za-z0-9_/-]+|si SWD|speed \w+|device \S+|connect|h|g|exit"
    rf"|SWDSelect|SWDReadDP 0|sleep \d+|mem32 {_NUMBER}(?:, ?| ){_NUMBER}"
    rf"|savebin {_PATH} {_NUMBER} {_NUMBER}", re.I)
#: They tell J-Link how to connect, for example to which core. They change nothing on the board.
_CONNECT = re.compile(
    r"exec InhibitConnectRetries = 1|exec CORESIGHT_SetIndexAHBAPToUse = \d+"
    rf"|exec CORESIGHT_AddAP = Index=\d+ Type=AHB-AP Addr={_NUMBER}")
_HALTS = re.compile(r"halt|go|exec SetRestartOnClose = 0")


@cache
def _whole() -> dict[tuple[str, ...], frozenset[Only]]:
    """The scripts of `other_core`, from their first line to `exit` (tan-cli#1825). They write registers of
    the debug port, and HOLD and RELEASE write one of the core. So none of their lines is allowed alone, in
    another order, or beside other lines."""
    found = {}
    for core, address in PROVEN_PORTS[E8_SILICON].items():
        port = other_core.Port(core, address, 0)
        for steps, who in ((other_core.read_steps, Only), (other_core.hold_steps, (Only.HALTS,)),
                           (other_core.release_steps, (Only.HALTS,))):
            found[tuple(step.line for step in steps(port))] = frozenset(who)
    return found


def _head(script: str, only: Only) -> list[str]:
    """The lines to check one by one: all, or those before a script of `_whole`."""
    lines = script.rstrip("\n").split("\n")
    at = lines.index(FIRST) if FIRST in lines else len(lines)
    before = [line for line in lines[:at] if not line.startswith("SelectEmuBySN ")]
    good = before == list(other_core.HEAD) and only in _whole().get(tuple(lines[at:]), ())
    return lines[:at] if good else lines


def refuse_others(script: str, session: str = "session", only: Only = Only.READS) -> None:
    """`NotAllowed` with the first line of `script` that is not on the list of `only`."""
    for line in _head(script, only):
        if line and not (_ALLOWED.fullmatch(line) or _CONNECT.fullmatch(line)
                         or only is Only.HALTS and _HALTS.fullmatch(line)):
            raise NotAllowed(f"the {session} {only}, so tan does not send J-Link the line {line!r}")
