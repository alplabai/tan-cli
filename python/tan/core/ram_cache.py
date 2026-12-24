# SPDX-License-Identifier: Apache-2.0
"""The caches of the M55-HE before a `tan flash --ram` load (tan-cli#1698). Pure: no IO.

A RAM run resets nothing, so the image would start with the caches as the previous program left
them. An image built with `CONFIG_DCACHE=n` then runs with the data cache on and reads old data
after DMA. So the load session brings them to the reset state while the core is halted:

1. CCR = its reset value, which switches both caches off (DC is bit 16, IC is bit 17).
2. Every data cache line is cleaned and invalidated by set and way. Lookups still hit old lines
   while the cache is off (Arm Cortex-M55 TRM 101051), and a debugger write that hits a line
   changes the line and not the memory. So this comes before `loadbin`. Clean first: only an
   invalidate would lose data that the previous program wrote.
3. The whole instruction cache is invalidated.

The set and way format depends on the size of the cache, which J-Link prints when it connects. For
another size, or without that line, nothing is sent. The addresses are those of the Arm v8-M System
Control Block, the same in every such core. A debugger cannot send the DSB that the architecture
asks for afterwards. On an E1M-AEN803 all 1024 lines were empty anyway, and dirty lines had reached
the memory (J-Link V9.74 and V10.16; `docs/setools.md`)."""
from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from tan.core.jlink_output import parse_mem32, printed_version

#: SCB->CCR, DCCISW (clean and invalidate one data cache line) and ICIALLU.
_CCR, _DCCISW, _ICIALLU = 0xE000ED14, 0xE000EF74, 0xE000EF50
#: CCR after a reset of a Cortex-M55: STKALIGN and bit 0, which always reads as 1.
CCR_RESET = 0x201
CCR_LINE = f"mem32 0x{_CCR:X}, 0x1"
_CCR_WRITE = f"w4 0x{_CCR:X} 0x{CCR_RESET:X}"

_SETS, _WAYS, _LINE_BYTES = 256, 4, 32
_SET_SHIFT, _WAY_SHIFT = 5, 30  # log2 of the line size, and 32 - log2 of the ways
#: J-Link's own line, the same in V9.74 and V10.16:
#: `D-Cache L1: 32 KB, 256 Sets, 32 Bytes/Line, 4-Way`
_GEOMETRY = re.compile(
    r"^D-Cache L1: \d+ KB, (\d+) Sets, (\d+) Bytes/Line, (\d+)-Way[ \t]*\r?$", re.M)

#: The line with any size, also one in a form tan does not know.
_ANY_CACHE = re.compile(r"^D-Cache L1:[ \t]*(\S.*?)[ \t]*\r?$", re.M)
#: The oldest J-Link on record that prints the line.
_PRINTS_CACHE = (9, 74)

#: Sent after the other takeover lines and directly before `loadbin`, with `CCR_LINE` behind them.
RESET_LINES = (
    _CCR_WRITE,
    *(f"w4 0x{_DCCISW:X} 0x{way << _WAY_SHIFT | index << _SET_SHIFT:X}"
      for way in range(_WAYS) for index in range(_SETS)),
    f"w4 0x{_ICIALLU:X} 0x0",
)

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


def problem(values: dict[str, str | None], *, missing_is_problem: bool = True) -> str | None:
    """Why the caches do not count as reset, or `None`. `missing_is_problem=False` is for a session
    that stopped early."""
    for field, when in ((FIELDS[1], "before the load"), (FIELDS[2], "before the start")):
        value = values[field]
        if value is None and not missing_is_problem:
            continue
        if value is None or int(value, 16) != CCR_RESET:
            said = "could not be read" if value is None else f"is {value} and not 0x{CCR_RESET:08X}"
            return (f"the caches were not reset: CCR (0x{_CCR:X}) {said} {when}. Run `tan reset`, "
                    "then try again")
    return None
