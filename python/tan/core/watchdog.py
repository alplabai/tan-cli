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

#: The peripherals of Arm's memory map, without the Secure alias above them: an access there from the
#: M55-HE can leave the debug port stuck (`probe_plan`, tan-cli#1749). J-Link may program a `w4` to an
#: MRAM address into the flash, so no wrong address may come through.
_PERIPHERALS, _ALIGNED = (0x40000000, 0x50000000), 0x1000
TYPE = "arm-cmsdk-apb"
_LOAD, _CTRL, _INTCLR, _LOCK = 0x0, 0x8, 0xC, 0xC00
_UNLOCK = 0x1ACCE551
#: Any value that no reset and no program puts into LOAD: it shows that the write arrived.
MARKER = 0xF15A3C2D
#: PENDNMICLR: an interrupt of the watchdog may be waiting.
_ICSR, _CLEAR_NMI = 0xE000ED04, 0x40000000
#: An earlier watchdog interrupt can have asked for a restart of the chip, which nothing takes back. It
#: came 160 to 205 ms after the interrupt in 62 runs. In one more run, 686 ms passed between the last
#: line of the program and the boot text. The wait lets it come before the first `loadbin`.
WAIT_LINE = "Sleep 1000"
#: LOAD after a restart of the chip (measured on both M55 of an E1M-AEN803).
_LOAD_AT_RESET = 0xFFFFFFFF
#: NMIPENDSET in ICSR: an interrupt of the watchdog still waits.
_NMI_PENDS = 1 << 31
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
    def ctrl_line(self) -> str:
        """Before the write. Another line than `read_line`, so lost output cannot mix up the two."""
        return f"mem32 0x{self.base + _CTRL:08X}, 0x1"

    @property
    def read_line(self) -> str:
        """After the write: LOAD, VALUE and CTRL."""
        return f"mem32 0x{self.base:08X}, 0x3"

    @property
    def first_lines(self) -> tuple[str, ...]:
        """Behind the proof of the halt. The read shows whether the watchdog was running."""
        return self.ctrl_line, *self.stop_lines

    @property
    def stop_lines(self) -> tuple[str, ...]:
        """LOCK first: the registers can be locked. LOAD last: with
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
        """After the write: the registers again, and the state of the core."""
        return self.read_line, dhcsr.HALT_LINES[1]

    @property
    def ram_after_lines(self) -> tuple[str, ...]:
        """After the load of `--ram`, where no reset follows: the read, and then LOAD as the new program
        would find it after a restart. CTRL stays 0."""
        return self.read_line, f"w4 0x{self.base + _LOAD:08X} 0x{_LOAD_AT_RESET:08X}"

    def _verify(self, name: str, register: int) -> str:
        path = os.path.join(self.folder, name)
        validate_commander_path(path, "the path of a watchdog file")
        return f"verifybin {commander_path(path)} 0x{self.base + register:08X}"


def from_cores(cores: Any, core: str | None) -> Watchdog | None:
    """The block of `core` in the SoC metadata. `None`: not known."""
    block = _block(cores, core)
    if block is None or block_problem(cores, core) is not None:
        return None
    return Watchdog(core or "", int(block["base"], 16))


def _block(cores: Any, core: str | None) -> Any:
    rows = cores if core and isinstance(cores, list) else ()
    return next((row["watchdog"] for row in rows if isinstance(row, Mapping) and row.get("id") == core
                 and row.get("watchdog") is not None), None)


def block_problem(cores: Any, core: str | None) -> str | None:
    """Why tan does not use the block of `core`. `None`: it does, or there is no block. One without
    `type`, or with another one, belongs to a chip whose registers tan does not know."""
    block = _block(cores, core)
    if block is None:
        return None
    if not isinstance(block, Mapping) or block.get("type") != TYPE:
        return f"tan does not know this type of watchdog, only {TYPE}"
    try:
        base, size = int(block["base"], 16), int(block["size"], 16)
    except (KeyError, TypeError, ValueError):
        return "the alp-sdk has no address or no size that tan can read"
    low, high = _PERIPHERALS
    if base % _ALIGNED or size < _LOCK + 4 or base < low or base + size > high:
        return (f"the block of the alp-sdk (base {block['base']}, size {block['size']}) cannot be a "
                f"watchdog: it must start at a multiple of 0x{_ALIGNED:X}, lie in 0x{low:08X} to "
                f"0x{high - 1:08X} and cover the register at 0x{_LOCK:X}")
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
        *lines[:proven], *watchdog.first_lines, *lines[proven:first], *watchdog.gate_lines,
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
    after it. `switched_off`: 0 was sent to CTRL. `after`: LOAD, VALUE and CTRL after the write.
    `nmi_pending`: an NMI still waited before the write; only a read, so the write went on.
    `was_running`: bit 0 of CTRL before the first `w4`."""

    gates: int
    stopped: str | None
    switched_off: bool
    after: tuple[int, int, int] | None
    base: int
    nmi_pending: bool | None = None
    was_running: bool | None = None
    #: The first `w4` was sent.
    switching: bool = True

    @property
    def why(self) -> str:
        """For a session that has `stopped`: what did not work, with J-Link's words."""
        what = UNREAD_AFTER if self.state == OFF else CANNOT if self.switching else UNREAD_BEFORE
        return f"{what} (J-Link: {(self.stopped or '').rstrip('.')})"

    @property
    def state(self) -> str:
        if self.gates == len(FILES):
            return OFF
        return REFUSED if self.stopped is not None else (
            NOT_PROVEN if self.switched_off else NOT_REACHED)

    @property
    def reset(self) -> str | None:
        """The registers show that the core was reset during the write, or that the watchdog ran.
        Missing values show nothing."""
        if self.after is None or self.after == (MARKER, MARKER, 0):
            return None
        load, value, ctrl = self.after
        what = "the watchdog ran" if (load, ctrl) == (MARKER, 0) else "the core was reset"
        return (f"{what} while J-Link wrote: after the write, LOAD = 0x{load:08X}, VALUE = "
                f"0x{value:08X} and CTRL = 0x{ctrl:08X} in the registers of the watchdog")

    @property
    def problem(self) -> str | None:
        """For a session that wrote."""
        if self.gates < len(FILES):
            return "J-Link did not show before the write that the watchdog was off"
        return self.reset

    def data(self) -> dict[str, Any]:
        after = self.after and {
            name: f"0x{word:08X}" for name, word in zip(("load", "value", "ctrl"), self.after)}
        return {"state": self.state, "wasRunning": self.was_running, "switchedOff": self.switched_off,
                "nmiPending": self.nmi_pending, "afterWrite": after,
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
    begun = any(cmd.startswith("w4 ") for cmd, _said in before)
    first = _words(before, known.ctrl_line, base + _CTRL, 1)
    last = _same(before[-1][0]) if before else ""
    if load is None and (last in ours if begun else last == known.ctrl_line):
        said = _END.split(before[-1][1])[0].splitlines()
        stopped = next((ln.strip() for ln in reversed(said) if _ERROR.search(ln)), None)
    values = _words(after, known.read_line, base, 3)
    icsr = _words(before, known.gate_lines[2], _ICSR, 1)
    return Found(
        len(good), stopped, any(cmd == known.stop_lines[1] for cmd, _said in before),
        (values[0], values[1], values[2]) if values else None, base,
        bool(icsr[0] & _NMI_PENDS) if icsr else None, bool(first[0] & 1) if first else None, begun)


def _words(steps: list[tuple[str, str]], read: str, address: int, count: int) -> list[int] | None:
    """What the last `read` line gave."""
    found = [words for cmd, said in steps if cmd == read
             for at, words in mem32_reads(said) if at == address and len(words) == count]
    return list(found[-1]) if found else None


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
UNREAD_BEFORE = "tan could not read the watchdog of the old program before the write"
UNREAD_AFTER = ("tan switched off the watchdog of the old program, but could not read the core after that "
                "and before the write")
#: Not for a board with an incomplete program (`flow_d_board_messages.watchdog_refused`).
SWITCH_OFF = "Switch the power of the board off and on, then run the same command again."
#: After a session that wrote nothing.
_IS_OFF = " The watchdog of the old program is off until the next restart"
LEFT_OFF = f"{_IS_OFF}; if the program needs it, run `tan reset`."
#: The same when another write of the run may be incomplete (`flow_d_power_advice`).
LEFT_OFF_ONLY = f"{_IS_OFF}."
#: When it is not proven that nothing was written: no advice to restart.
MAY_BE_OFF = " The watchdog of the old program may be off until the next restart."
#: After a write without a reset.
STAYS_OFF = "The watchdog of the program on the board stays off until the next restart."
#: Only when tan compared the new data with the chip.
RESTART = " To restart the board, run `tan reset`."