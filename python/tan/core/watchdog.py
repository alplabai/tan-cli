# SPDX-License-Identifier: Apache-2.0
"""The watchdog of the core that J-Link halts, and how a write session switches it off (tan-cli#1754).
Pure.

It stands still while the core is halted, but counts while J-Link programs the MRAM: 464.5 to 471.3 ms
for 96 KiB (E1M-AEN803, J-Link V10.16, 6 of 6). So the watchdog of the old program can restart the chip
in the middle of a write. The lines stand right behind the proof of the halt. Two `verifybin` before the
first `loadbin` are the gates: with another value J-Link ends the script there (measured 10 of 10, also
with the registers locked). J-Link prints `Script processing completed.` after such a stop too.

The address comes from alp-sdk (`cores[].watchdog`). The registers below belong to the type
`arm-cmsdk-apb` (Arm CMSDK APB watchdog)."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tan.core import dhcsr
from tan.core.flash_plan import FlashPlanError, commander_path, validate_commander_path
from tan.core.jlink_output import mem32_reads

#: An access here from the M55-HE can leave the debug port stuck (`probe_plan`, tan-cli#1749).
_NEVER = (0x50000000, 0x60000000)
TYPE = "arm-cmsdk-apb"
_LOAD, _CTRL, _INTCLR, _LOCK = 0x0, 0x8, 0xC, 0xC00
_UNLOCK = 0x1ACCE551
#: Any value that no reset and no program puts into LOAD: it shows that the write arrived.
MARKER = 0xF15A3C2D
#: PENDNMICLR: an interrupt of the watchdog may be waiting.
_ICSR, _CLEAR_NMI = 0xE000ED04, 0x40000000
WAIT_LINE = "Sleep 500"
#: The files of the gates. `is_gate` knows them by these names.
FILES = {"watchdog-ctrl.bin": bytes(4), "watchdog-load.bin": MARKER.to_bytes(4, "little")}
_CTRL_FILE, _LOAD_FILE = FILES

#: `state` in the JSON output. `PLANNED` stays when the write session was not started.
NOT_KNOWN, PLANNED, OFF, REFUSED, NOT_REACHED, NOT_PROVEN = (
    "not-known", "planned", "off", "refused", "not-reached", "not-proven")

_PROMPT = re.compile(r"J-Link>[ \t]*")
_LOADED = re.compile(r"J-Link>[ \t]*loadbin\b|'loadbin':|Downloading file", re.I)
_END = re.compile(r"Script processing completed", re.I)
_ERROR = re.compile(r"\b(?:error|failed|could not|cannot)\b", re.I)


@dataclass(frozen=True)
class Watchdog:
    """`base`: as `core` sees it. `folder`: where the two files of `FILES` are."""

    core: str
    base: int
    folder: str = ""

    @property
    def stop_lines(self) -> tuple[str, ...]:
        """Behind the proof of the halt. LOCK first: the registers can be locked. LOAD last: with
        CTRL = 0 it starts nothing."""
        return (
            f"w4 0x{self.base + _LOCK:08X} 0x{_UNLOCK:08X}", f"w4 0x{self.base + _CTRL:08X} 0x0",
            f"w4 0x{self.base + _INTCLR:08X} 0x1", f"w4 0x{_ICSR:08X} 0x{_CLEAR_NMI:08X}",
            f"w4 0x{self.base + _LOAD:08X} 0x{MARKER:08X}", WAIT_LINE)

    @property
    def gate_lines(self) -> tuple[str, ...]:
        """Directly before the first `loadbin`."""
        return (
            self._verify(_CTRL_FILE, _CTRL), self._verify(_LOAD_FILE, _LOAD),
            f"mem32 0x{_ICSR:08X}, 0x1", dhcsr.HALT_LINES[1])

    @property
    def after_lines(self) -> tuple[str, ...]:
        """After the write: LOAD, VALUE and CTRL, and the state of the core."""
        return f"mem32 0x{self.base:08X}, 0x3", dhcsr.HALT_LINES[1]

    def _verify(self, name: str, register: int) -> str:
        path = os.path.join(self.folder, name)
        validate_commander_path(path, "the path of a watchdog file")
        return f"verifybin {commander_path(path)} 0x{self.base + register:08X}"


def from_cores(cores: Any, core: str | None) -> Watchdog | None:
    """The block of `core` in the SoC metadata. `None`: not known. A block without `type`, or with
    another one, belongs to a chip whose registers tan does not know."""
    for row in cores if isinstance(cores, list) else ():
        block = row.get("watchdog") if isinstance(row, Mapping) and row.get("id") == core else None
        if not core or not isinstance(block, Mapping) or block.get("type") != TYPE:
            continue
        try:
            base, size = int(block["base"], 16), int(block["size"], 16)
        except (KeyError, TypeError, ValueError):
            return None
        if base % 4 or base <= 0 or size <= _LOCK or base + size > 1 << 32 or (
                base < _NEVER[1] and _NEVER[0] < base + size):
            return None
        return Watchdog(core, base)
    return None


def add_to(script: str, watchdog: Watchdog) -> str:
    """A write session with the lines of `watchdog`. The checks of the old data stay between the two
    parts. `FlashPlanError` for a script without the halt or the write."""
    lines = script.splitlines()
    halt, read = dhcsr.HALT_LINES
    loads = [n for n, line in enumerate(lines) if line.lower().startswith("loadbin ")]
    halts = [n for n, line in enumerate(lines[:-1]) if line == halt and lines[n + 1] == read]
    if not loads or not halts or halts[0] > loads[0]:
        raise FlashPlanError("the write script does not halt the core before its first `loadbin`")
    first, proven, done = loads[0], halts[0] + 2, loads[-1] + 1
    while done < len(lines) and lines[done].lower().startswith("verifybin "):
        done += 1
    return "\n".join([
        *lines[:proven], *watchdog.stop_lines, *lines[proven:first], *watchdog.gate_lines,
        *lines[first:done], *watchdog.after_lines, *lines[done:]]) + "\n"


def is_gate(command: str) -> bool:
    """`command`: a line of the script, or as J-Link echoed it. By the name of the file: J-Link prints
    a folder in the code page of Windows."""
    return command.lower().startswith("verifybin ") and any(
        re.search(rf"[\\/\s\"]{re.escape(name)}\"? ", command) for name in FILES)


@dataclass(frozen=True)
class Found:
    """What a write session with the lines of a watchdog shows. `gates`: how many of the two were
    good. `stopped`: J-Link's words when one of the lines before the write failed and nothing came
    after it. `switched_off`: 0 was sent to CTRL. `after`: LOAD and CTRL after the write."""

    gates: int
    stopped: str | None
    switched_off: bool
    after: tuple[int, int] | None
    base: int

    @property
    def state(self) -> str:
        if self.gates == len(FILES):
            return OFF
        return REFUSED if self.stopped is not None else (
            NOT_PROVEN if self.switched_off else NOT_REACHED)

    @property
    def problem(self) -> str | None:
        """For a session that wrote."""
        if self.gates < len(FILES):
            return "J-Link did not show before the write that the watchdog was off"
        if self.after is not None and self.after != (MARKER, 0):
            load, ctrl = self.after
            return ("the core was reset while J-Link wrote: its watchdog has LOAD = "
                    f"0x{load:08X} and CTRL = 0x{ctrl:08X} after the write")
        return None

    def data(self) -> dict[str, Any]:
        after = self.after and {"load": f"0x{self.after[0]:08X}", "ctrl": f"0x{self.after[1]:08X}"}
        return {"state": self.state, "switchedOff": self.switched_off, "afterWrite": after,
                **({"reason": self.stopped} if self.stopped is not None else {})}


def judge(script: str, transcript: str) -> Found | None:
    """`None` for a script without these lines. `transcript`: what J-Link printed."""
    gate = next((line for line in script.splitlines() if is_gate(line)), None)
    return gate and found_in(transcript, int(gate.split()[-1], 16) - _CTRL)


def found_in(transcript: str, base: int) -> Found:
    """The same for a session that has the lines for `base`."""
    known = Watchdog("", base)
    ours = {_same(line) for line in (*known.stop_lines, *known.gate_lines)}
    load = _LOADED.search(transcript)
    before = _steps(transcript[: load.start()] if load else transcript)
    after = _steps(transcript[load.start():]) if load else []
    good = {_same(cmd) for cmd, said in before
            if is_gate(cmd) and "Verify successful." in said and not _ERROR.search(said)}
    stopped = None
    begun = any(cmd in known.stop_lines for cmd, _said in before)  # not the DHCSR of the halt
    if begun and load is None and _same(before[-1][0]) in ours:
        said = _END.split(before[-1][1])[0].splitlines()
        stopped = next((ln.strip() for ln in reversed(said) if _ERROR.search(ln)), None)
    read = known.after_lines[0]
    values = [words for cmd, said in after if cmd == read
              for at, words in mem32_reads(said) if at == base and len(words) == 3]
    return Found(
        len(good), stopped, any(cmd == known.stop_lines[1] for cmd, _said in before),
        (values[-1][0], values[-1][2]) if values else None, base)


def _same(command: str) -> str:
    """Without the folder of a gate."""
    if not is_gate(command):
        return command
    name = next(n for n in FILES if n in command)
    return f"verifybin {name} {command.split()[-1].upper()}"


def _steps(transcript: str) -> list[tuple[str, str]]:
    """Every command that J-Link echoed, with everything up to the next one."""
    at = [(m.start(), m.end()) for m in _PROMPT.finditer(transcript)]
    ends = [start for start, _end in at[1:]] + [len(transcript)]
    out = []
    for (_start, begin), end in zip(at, ends):
        command, _, said = transcript[begin:end].partition("\n")
        out.append((command.strip(), said))
    return out


# ── texts ───────────────────────────────────────────────────────────────────

CANNOT = ("tan could not switch off the watchdog of the old program, which can restart the chip during the "
          "write")
#: Not for a board with an incomplete program (`flow_d_board_messages.watchdog_refused`).
SWITCH_OFF = "Switch the power of the board off and on, then run the same command again."
#: After a session that wrote nothing.
LEFT_OFF = (" The watchdog of the old program is off until the next restart; if the program needs it, run "
            "`tan reset`.")


def cannot(said: str) -> str:
    """`said`: J-Link's words."""
    return f"{CANNOT} (J-Link: {said.rstrip('.')})"
