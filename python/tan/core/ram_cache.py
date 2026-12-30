# SPDX-License-Identifier: Apache-2.0
"""The caches of the M55-HE before a `tan flash --ram` load (tan-cli#1698, tan-cli#1750). Pure: no IO.

A RAM run resets nothing, so the image would start with the caches as the previous program left
them. An image built with `CONFIG_DCACHE=n` then runs with the data cache on and reads old data
after DMA. So the load session brings them to the reset state while the old program is halted:

1. CCR = its reset value, which switches both caches off (DC is bit 16, IC is bit 17).
2. A small routine (`ram_cache_routine`) goes into the ITCM, and VTOR points to its own vector table.
   Two `verifybin` are the gates: with another value J-Link ends the script before the core runs.
3. The core runs it: every data cache line is cleaned and invalidated by set and way, then the whole
   instruction cache is invalidated. Lookups still hit old lines while the cache is off (Arm Cortex-M55
   TRM 101051), and a debugger write that hits a line changes the line and not the memory. So this comes
   before `loadbin`. Clean first: only an invalidate would lose data that the previous program wrote.
4. The routine checks its own work and then writes one word. A third `verifybin` compares it, so J-Link
   loads nothing after a routine that failed or never ended. The registers say why (`run_problem`).

The set and way format depends on the size of the cache, which J-Link prints when it connects. For
another size, or without that line, nothing is sent. The addresses are those of the Arm v8-M System
Control Block, the same in every such core."""
from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence

from tan.core import dhcsr
from tan.core import ram_cache_routine as routine
from tan.core.flash_plan import commander_path, validate_commander_path
from tan.core.jlink_output import parse_dump, parse_mem32, printed_version

#: SCB->CCR and SCB->VTOR.
_CCR, _VTOR = 0xE000ED14, 0xE000ED08
#: CCR after a reset of a Cortex-M55: STKALIGN and bit 0, which always reads as 1.
CCR_RESET = 0x201
CCR_LINE = f"mem32 0x{_CCR:X}, 0x1"
_CCR_WRITE = f"w4 0x{_CCR:X} 0x{CCR_RESET:X}"

_SETS, _WAYS, _LINE_BYTES = 256, 4, 32
#: CCSIDR of that cache without the bits [31:28], which only say what it supports.
_CCSIDR = (_SETS - 1) << 13 | (_WAYS - 1) << 3 | 1
#: MSCR: DCACTIVE and ICACTIVE must be set and CPWRDN clear. Otherwise the core ignores cache
#: maintenance, and the tags read as 0 (Arm Cortex-M55 TRM).
_MSCR_ACTIVE, _MSCR_BITS = 0x3000, 0x23000
#: J-Link's own line, the same in V9.74 and V10.16:
#: `D-Cache L1: 32 KB, 256 Sets, 32 Bytes/Line, 4-Way`
_GEOMETRY = re.compile(
    r"^D-Cache L1: \d+ KB, (\d+) Sets, (\d+) Bytes/Line, (\d+)-Way[ \t]*\r?$", re.M)

#: The line with any size, also one in a form tan does not know.
_ANY_CACHE = re.compile(r"^D-Cache L1:[ \t]*(\S.*?)[ \t]*\r?$", re.M)
#: The oldest J-Link on record that prints the line.
_PRINTS_CACHE = (9, 74)

#: Sent after the other takeover lines. The caches are off before the routine is written.
RESET_LINES = (
    _CCR_WRITE,
    *(f"w4 0x{routine.BASE + 4 * n:08X} 0x{word:08X}" for n, word in enumerate(routine.WORDS)),
    f"w4 0x{_VTOR:X} 0x{routine.BASE:X}",
)
#: The files of the gates: two before the run, and the word that the routine writes.
FILES = {"cache-routine.bin": routine.IMAGE, "cache-vtor.bin": routine.BASE.to_bytes(4, "little"),
         "cache-result.bin": routine.DONE.to_bytes(4, "little")}
_BEFORE, _RESULT = tuple(FILES)[:2], tuple(FILES)[2]
#: Far more than the routine needs. When it is too short, the run fails and says so.
WAIT_MS = 100
#: `SetPC` and `g` are SEGGER's names for `setpc` and `go`. In this form no check of the start takes
#: them for the lines that start the image. XPSR has another value than there for the same reason (the
#: Z flag; only the Thumb bit counts).
_SETPC, _GO = f"SetPC 0x{routine.ENTRY:X}", "g"
WREG_LINES = ("WReg XPSR 0x41000000", "WReg R0 0x0")
#: `ram_load_check` looks for a refusal of these.
START_LINES = (_SETPC, _GO)
_REGS, _DHCSR_LINE = "Regs", dhcsr.HALT_LINES[1]


def run_lines(folder: str) -> tuple[str, ...]:
    """Directly behind `RESET_LINES`: the gates, the run, the values, and the gate before the load.
    `folder` has `FILES`. The `halt` stops a routine that did not end; the DHCSR before it shows whether it
    had to."""
    gates = []
    for name, address in zip(FILES, (routine.BASE, _VTOR, routine.BASE + routine.RESULT)):
        path = os.path.join(folder, name)
        validate_commander_path(path, "the path of a cache file")
        gates.append(f"verifybin {commander_path(path)} 0x{address:X}")
    return (*gates[:2], _SETPC, *WREG_LINES, _GO, f"Sleep {WAIT_MS}", _DHCSR_LINE, "halt", _REGS, gates[2])


#: `ram.caches`: the CCR after the halt, directly before `loadbin` and directly before `go`.
FIELDS = ("ccrBefore", "ccrBeforeLoad", "ccrBeforeStart")


def known(transcript: str) -> bool:
    """J-Link reported the data cache that `RESET_LINES` is written for, and no other one."""
    found = {tuple(map(int, m)) for m in _GEOMETRY.findall(transcript)}
    return found == {(_SETS, _LINE_BYTES, _WAYS)}


def not_reset(transcript: str) -> str:
    """The text of `flash.ram-caches-not-reset` for a core check that is not `known`. New J-Link
    software helps only when the line about the cache is missing and J-Link is old: a new one can
    leave it out when the program crashes all the time (tan-cli#1749)."""
    sizes = " and ".join(f"`{size}`" for size in dict.fromkeys(_ANY_CACHE.findall(transcript)))
    why = (f"J-Link reported the data cache {sizes}, and tan supports only {_SETS} sets, {_WAYS} ways "
           f"and {_LINE_BYTES} bytes per line" if sizes
           else "J-Link did not report the size of the data cache")
    version = printed_version(transcript)
    new = version is not None and version[:2] >= _PRINTS_CACHE
    todo = ("Do not trust data that the image receives by DMA, and report this cache size to Alp Lab."
            if sizes else f"{'Run the command' if new else 'Update the J-Link software and try'} "
            "again, and until then do not trust data that the image receives by DMA.")
    return (f"tan did not reset the caches before the load, because {why}, so the image starts with "
            f"the caches as the previous program left them. {todo}")


def readings(answers: Iterable[tuple[str, Sequence[str]]]) -> dict[str, str | None]:
    """The CCR values of a load session, `None` for one that is not there. `answers`: each command
    that J-Link echoed, with its output."""
    found: dict[str, str | None] = dict.fromkeys(FIELDS)
    phase = FIELDS[0]
    for command, lines in answers:
        if command == _CCR_WRITE:
            phase = FIELDS[1]
        elif command.startswith("loadbin "):
            phase = FIELDS[2]
        elif command == "go":
            break
        elif command == CCR_LINE:
            words = parse_mem32("\n".join(lines), _CCR, 1)
            found[phase] = f"0x{words[0]:08X}" if words else None
    return found


def run_problem(answers: Sequence[tuple[str, Sequence[str]]], *,
                missing_is_problem: bool = True) -> str | None:
    """Why the routine did not prove that it emptied the caches, or `None`. `answers`: as for
    `readings`; only those before the first `loadbin` count."""
    end = next((n for n, (cmd, _) in enumerate(answers) if cmd.startswith("loadbin ")), len(answers))
    before = [(cmd, "\n".join(lines)) for cmd, lines in answers[:end]]
    for name in _BEFORE:
        if why := _gate_problem(before, name, missing_is_problem):
            return why
    at = next((n for n, (cmd, _) in enumerate(before) if cmd == _GO), None)
    after = dict(reversed(before[at + 1:])) if at is not None else {}
    if missing_is_problem or _REGS in after:
        regs = parse_dump(f"J-Link>halt\n{after.get(_REGS, '')}").core
        if why := _state_problem(after.get(_DHCSR_LINE, ""), regs) or _result_problem(regs):
            return why
    return _gate_problem(before, _RESULT, missing_is_problem)


def _gate_problem(before: list[tuple[str, str]], name: str, missing_is_problem: bool) -> str | None:
    said = next((text for cmd, text in before if cmd.startswith("verifybin ") and name in cmd), None)
    if said is None:
        return _failed(f"J-Link did not compare `{name}`") if missing_is_problem else None
    if "Verify successful." in said.splitlines():
        return None
    return _failed(f"J-Link did not confirm `{name}`: {' | '.join(said.splitlines()) or 'no output'}")


def _state_problem(dhcsr_text: str, regs: dict[str, int]) -> str | None:
    words = dhcsr.samples(dhcsr_text)
    state = words[0] if words else None
    if regs.get("IPSR") and regs.get("PC", 0) & ~1 != routine.END:
        return _failed(f"an exception (IPSR = {regs['IPSR']:03X}) stopped the routine")
    if not dhcsr.proves_halt(state):
        return _failed(f"the routine did not end in {WAIT_MS} ms ({dhcsr.describe(state)})")
    if state & (dhcsr.S_RESET_ST | dhcsr.S_LOCKUP):
        return _failed(f"the core was reset or locked up (DHCSR = 0x{state:08X})")
    return None


def _result_problem(regs: dict[str, int]) -> str | None:
    missing = [name for name in ("PC", "R0", "R2", "R4", "R5") if name not in regs]
    if missing:
        return _failed(f"J-Link did not show {', '.join(missing)}")
    if (regs["PC"] & ~1, regs["R0"]) != (routine.END, routine.DONE):
        return _failed(f"the routine stopped at 0x{regs['PC']:08X} and not at its end")
    if regs["R4"] & _MSCR_BITS != _MSCR_ACTIVE:
        # No `tan reset`: the same program would start and switch them off again.
        return (f"{_NOT_RESET}: they are not active (MSCR = 0x{regs['R4']:08X}). The program on the board can "
                "cause that when it sleeps. Write a program that does not sleep to the board with `tan "
                "flash` and try again, or build this image for the flash memory and write it with `tan flash`")
    if regs["R5"] & 0x0FFFFFFF != _CCSIDR:
        return _failed(f"the core has another data cache (CCSIDR = 0x{regs['R5']:08X})")
    if regs["R2"]:
        return _failed(f"{regs['R2']} lines of the data cache still have data")
    return None


_NOT_RESET = "the caches were not reset"
#: `flash_ram_halt` takes it out when an earlier flash may be incomplete.
RESET_ADVICE = "Run `tan reset`, then try again"


def _failed(why: str) -> str:
    return f"{_NOT_RESET}: {why}. {RESET_ADVICE}"


def problem(values: dict[str, str | None], *, missing_is_problem: bool = True) -> str | None:
    """Why the caches do not count as reset, or `None`. `missing_is_problem=False` is for a session
    that stopped early."""
    for field, when in ((FIELDS[1], "before the load"), (FIELDS[2], "before the start")):
        value = values[field]
        if value is None and not missing_is_problem:
            continue
        if value is None or int(value, 16) != CCR_RESET:
            said = "could not be read" if value is None else f"is {value} and not 0x{CCR_RESET:08X}"
            return _failed(f"CCR (0x{_CCR:X}) {said} {when}")
    return None
