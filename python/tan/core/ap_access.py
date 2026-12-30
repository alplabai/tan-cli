# SPDX-License-Identifier: Apache-2.0
"""J-Link Commander's direct access to a debug port, without `connect` (tan-cli#1825): the lines, and the
one parser of their answers. Pure.

`ReadDP`, `WriteDP`, `ReadAP` and `WriteAP` can fail and J-Link goes on: the command returns 0, so
`-ExitOnError 1` does not end the script (measured with V10.16). So:

* every answer is checked, by its number and not by its words. An unknown line is ignored; a line that is
  missing is no proof;
* a script that writes must write no other register when any one of its lines has no effect
  (`other_core._at_dhcsr`).

The registers of the port are those of Arm's ADIv6 (DP version 3): SELECT takes the address of a block of
four registers, and `ReadAP`/`WriteAP` the number of the register in it."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tan.core.jlink_output import PROMPT

#: What an access without an answer can read as.
SILENT = (None, 0x00000000, 0xFFFFFFFF)
#: The first line of `open_port`. A script has it once, so a second start of J-Link shows.
FIRST = "SWDSelect"
#: 32 bit, no address step.
CSW = 0x03000002
#: Bits 2:0 size, 5:4 address step, 6 the port is usable, 7 a transfer is stuck.
_CSW_CHECKED, _CSW_GOOD = 0xF7, 0x42
#: CTRL/STAT: 31 to 28 debug and system power, asked for and there; 7, 5, 1 errors.
_POWER, _ERRORS = 0xF0000000, 0x000000A2

_VALUE = re.compile(r"\b(AP|DP) register (\d+)\s*=\s*0x([0-9A-Fa-f]{8})\b", re.I)
_ACCESS = re.compile(r"(?:SWD)?(?:Read|Write)(AP|DP) (\d)(?: 0x([0-9A-F]{8}))?")
_TROUBLE = re.compile(r"\b(?:error|failed)\b", re.I)


@dataclass(frozen=True)
class Step:
    """One line of a script. `name`: what its answer is called in `Answers.values`."""

    line: str
    name: str | None = None


def read_ap(register: int, name: str) -> tuple[Step, ...]:
    """The second line gives the same value again, from the debug port's buffer. After a failed read that
    buffer holds an older value, so `answers` drops it."""
    return Step(f"ReadAP {register}", name), Step("ReadDP 3", name)


def write_ap(register: int, value: int) -> Step:
    return Step(f"WriteAP {register} 0x{value:08X}")


def select(address: int) -> Step:
    return Step(f"WriteDP 2 0x{address:08X}")


def open_port() -> tuple[Step, ...]:
    """The chip ID, then debug power. SELECT is 0 first: an access that goes wrong then meets the ROM table,
    which cannot be written, and not the port of the session before."""
    return (
        Step(FIRST), Step("SWDReadDP 0", "dpidr"), Step("ReadDP 1", "power-before"),
        Step("WriteDP 0 0x0000001E"), select(0), Step("WriteDP 1 0x50000000"),
        Step("Sleep 50"), Step("ReadDP 1", "power"))


def close_port() -> tuple[Step, ...]:
    return Step("ReadDP 1", "power-after"), Step("exit")


def script(head: Sequence[str], steps: Sequence[Step]) -> str:
    """`head`: the lines that choose the probe, the interface and the speed."""
    return "\n".join([*head, *(step.line for step in steps)]) + "\n"


@dataclass(frozen=True)
class Answers:
    #: J-Link echoed every line, in order and once.
    whole: bool
    #: Every number that J-Link gave under that name; `None` for an access without one.
    values: Mapping[str, tuple[int | None, ...]]
    #: The lines whose access J-Link did not confirm, and the reads whose two answers differ.
    unconfirmed: tuple[str, ...]

    def value(self, name: str) -> int | None:
        """`None` also when the answers under this name differ."""
        found = set(self.values.get(name, ()))
        return found.pop() if len(found) == 1 else None

    def silent(self, name: str) -> bool:
        """Nothing answered there."""
        found = self.values.get(name, ())
        return bool(found) and all(value in SILENT for value in found)


def powered(status: int | None) -> bool:
    return status is not None and status & _POWER == _POWER and not status & _ERRORS


def word_access(csw: int | None) -> bool:
    return csw is not None and csw & _CSW_CHECKED == _CSW_GOOD


def _number(step: Step, said: Sequence[str]) -> tuple[bool, int | None]:
    """`(is an access, the number that J-Link gave)`. For a write it must be the number that was sent."""
    access = _ACCESS.fullmatch(step.line)
    if access is None:
        return False, None
    port, register, sent = access.groups()
    found = {int(word, 16) for line in said for which, at, word in _VALUE.findall(line)
             if (which.upper(), at) == (port, register)}
    if len(found) != 1 or any(_TROUBLE.search(line) for line in said):
        return True, None
    value = found.pop()
    return True, value if sent is None or value == int(sent, 16) else None


def answers(steps: Sequence[Step], stdout: str) -> Answers:
    """What J-Link answered to `steps`, the last lines of the script."""
    blocks: list[tuple[str, list[str]]] = []
    for line in stdout.splitlines():
        if line.startswith(PROMPT):
            blocks.append((line[len(PROMPT):].strip(), []))
        elif blocks:
            blocks[-1][1].append(line)
    sent = [command for command, _said in blocks]
    if sent[-len(steps):] != [step.line for step in steps] or sent.count(FIRST) != 1:
        return Answers(False, {}, ())
    values: dict[str, tuple[int | None, ...]] = {}
    unconfirmed = []
    for step, (_command, said) in zip(steps, blocks[-len(steps):]):
        access, value = _number(step, said)
        if step.name is not None and None in values.get(step.name, ()):
            value = None  # the buffer after a failed read
        if access and value is None:
            unconfirmed.append(step.line)
        if step.name is not None:
            values[step.name] = (*values.get(step.name, ()), value)
            if len(set(values[step.name])) > 1:
                unconfirmed.append(f"{step.line} ({step.name})")
    return Answers(True, values, tuple(unconfirmed))
