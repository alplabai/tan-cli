# SPDX-License-Identifier: Apache-2.0
"""Did the program of `tan flash --ram` crash (tan-cli#1721)? Pure logic, no IO.

The console read, the one session after the start, reads the core without a halt
(`ram_run.FAULT_LINES`, parsed by `jlink_output.core_state`): ICSR twice, `FAULT_GAP_MS` apart,
with CFSR and HFSR in between. ICSR.VECTACTIVE is the exception that the core is in, whatever
an earlier program did.

* A crash is a fault exception in both reads: NMI 2, HardFault 3, MemManage 4, BusFault 5,
  UsageFault 6, SecureFault 7 (CMSIS-Core: `SCB_ICSR_VECTACTIVE_Msk`, and the IRQn list of the
  device header). One read could meet an NMI handler, or a fault that Zephyr answers by ending
  one thread. Zephyr itself stays in the handler of a fatal fault.
* From 11 on it is a normal handler. `k_panic()` and a failed assert stay in SVCall (11), so
  they are not seen as a crash.
* CFSR and HFSR keep the bits of older faults and only help the message.
* The console text only helps too: tan does not clear or compare the buffer before the load, so
  a program that crashed before its own start code cleared it leaves the text of the last one."""
from __future__ import annotations

import re
from typing import Any

from tan.core.jlink_output import core_state
from tan.core.probe_regs import exception_name

#: The program was loaded and started, and then the core stayed in a fault.
CODE_PROGRAM_CRASHED = "flash.ram-program-crashed"
#: VECTACTIVE of NMI and the five faults.
FAULTS = range(2, 8)
_FATAL = re.compile(r">>> ZEPHYR FATAL ERROR \d+:[^\n]*")
#: What is left of a colour code (`ESC [0m`) when only printable text is kept.
_COLOUR_END = re.compile(r"(?:\[[0-9;]*m\s*)+$")


def fatal_line(text: str) -> str | None:
    """The first Zephyr fatal error in a console text."""
    found = _FATAL.search(text)
    return _COLOUR_END.sub("", found[0]).rstrip() if found else None


def read_fault(transcript: str) -> dict[str, Any] | None:
    """`ram.coreAtConsoleRead`, or `None` when the core could not be read."""
    state = core_state(transcript)
    if state is None:
        return None
    first, last = (value & 0x1FF for value in state.icsr)
    return {
        "exception": last, "exceptionName": exception_name(last),
        "crashed": first in FAULTS and last in FAULTS,
        "icsr": [f"0x{value:08X}" for value in state.icsr],
        "cfsr": None if state.cfsr is None else f"0x{state.cfsr:08X}",
        "hfsr": None if state.hfsr is None else f"0x{state.hfsr:08X}",
    }


def has_crashed(ram: dict[str, Any]) -> bool:
    return (ram.get("coreAtConsoleRead") or {}).get("crashed") is True


def crash_words(core: dict[str, Any], text: str) -> str:
    """The cause, then the next step."""
    line, decode = fatal_line(text), ""
    said = f", and the RAM console has `{line}`, which can be from an earlier program" if line else ""
    if core["cfsr"] is not None:
        decode = (f" (`tan faultdecode --cfsr {core['cfsr']} --hfsr {core['hfsr']}` explains the "
                  "fault registers, which can also hold an older fault)")
    return (f"The program was loaded and started, but then it crashed: the core stays in the "
            f"exception {core['exceptionName']}{said}. Correct the program{decode}, then run "
            "`tan reset` and load it again.")


def hint(core: dict[str, Any] | None, text: str) -> str:
    """What a run that did not crash says about a fatal error in the console text."""
    line = fatal_line(text)
    if core is None or core["crashed"] or line is None:
        return ""
    where = "" if core["exception"] == 0 else f" (it is in {core['exceptionName']})"
    return (f"; the RAM console has `{line}`, but the core is not in a fault{where}, so the line "
            "can be from an earlier program; check the console text")
