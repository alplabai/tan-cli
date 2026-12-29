# SPDX-License-Identifier: Apache-2.0
"""Did the program of `tan flash --ram` crash (tan-cli#1721)? Pure logic, no IO.

The console read, the one session after the start, reads the core without a halt
(`ram_run.FAULT_LINES`, parsed by `jlink_output.core_state`): ICSR twice, `FAULT_GAP_MS` apart,
with CFSR and HFSR in between. ICSR.VECTACTIVE is the exception that the core is in, whatever
an earlier program did.

* A crash is a fault exception in both reads: HardFault 3, MemManage 4, BusFault 5, UsageFault 6,
  SecureFault 7 (CMSIS-Core: `SCB_ICSR_VECTACTIVE_Msk`, and the IRQn list of the device header).
  One read could meet a fault that Zephyr answers by ending one thread. Zephyr itself stays in
  the handler of a fatal fault.
* `k_panic()` and a failed `__ASSERT` in a thread stay in SVCall (11). No running program was
  seen there in 200 reads on a board. So SVCall in both reads and a Zephyr error in the console
  text is a crash too. SVCall without such a line says nothing.
* An NMI (2) can be a handler at work, so it is only a hint. Every other handler is no crash.
* CFSR and HFSR keep the bits of older faults and only help the message.
* The console text alone proves no crash. It is certainly from this program only when the load
  session cleared the buffer (`new` below, `ram_console_clear`)."""
from __future__ import annotations

import re
from typing import Any

from tan.core.jlink_output import core_state
from tan.core.probe_regs import exception_name

#: The program was loaded and started, and then the core stayed in a fault or a panic.
CODE_PROGRAM_CRASHED = "flash.ram-program-crashed"
#: VECTACTIVE of the five faults, and of two other exceptions.
FAULTS, NMI, SVCALL = range(3, 8), 2, 11
#: `ASSERTION FAIL [k != NULL] @ src/main.c:12` names the place, so it is the better one to quote.
_ERRORS = (re.compile(r"ASSERTION FAIL\b[^\n]*"), re.compile(r">>> ZEPHYR FATAL ERROR \d+:[^\n]*"))
#: What is left of a colour code (`ESC [0m`) when only printable text is kept.
_COLOUR_END = re.compile(r"(?:\[[0-9;]*m\s*)+$")


def error_line(text: str) -> str | None:
    """The last failed assert in a console text, else the last Zephyr fatal error."""
    found = next((lines for lines in (p.findall(text) for p in _ERRORS) if lines), None)
    return _COLOUR_END.sub("", found[-1]).rstrip() if found else None


def read_fault(transcript: str, text: str) -> dict[str, Any] | None:
    """`ram.coreAtConsoleRead`, or `None` when the core could not be read. `text`: the console."""
    state = core_state(transcript)
    if state is None:
        return None
    first, last = (value & 0x1FF for value in state.icsr)
    panic = first == last == SVCALL and error_line(text) is not None
    return {
        "exception": last, "exceptionName": exception_name(last),
        "crashed": panic or (first in FAULTS and last in FAULTS),
        "icsr": [f"0x{value:08X}" for value in state.icsr],
        "cfsr": None if state.cfsr is None else f"0x{state.cfsr:08X}",
        "hfsr": None if state.hfsr is None else f"0x{state.hfsr:08X}",
    }


def has_crashed(ram: dict[str, Any]) -> bool:
    return (ram.get("coreAtConsoleRead") or {}).get("crashed") is True


def crash_words(core: dict[str, Any], text: str, new: bool = False) -> str:
    """The cause, then the next step. `new`: the text is certainly from this program."""
    line, decode = error_line(text), ""
    said = f"; the RAM console has `{line}`{'' if new else ', which can be from an earlier program'}"
    if any(int(core[key] or "0", 16) for key in ("cfsr", "hfsr")):
        decode = (f" (`tan faultdecode --cfsr {core['cfsr']} --hfsr {core['hfsr']}` explains the "
                  "fault registers, which can also hold an older fault)")
    if core["exception"] == SVCALL:
        what = f"it stopped with a kernel panic or a failed assert{said}"
    else:
        what = (f"it crashed: the core stays in the exception {core['exceptionName']}"
                f"{said if line else ''}")
    return (f"The program was loaded and started, but then {what}. Correct the program{decode}, "
            "then run `tan reset` and load it again.")


def hint(
    core: dict[str, Any] | None, text: str, was_reset: bool = False, new: bool = False
) -> str:
    """What a run without a proven crash says about an error in the console text, or about a core in
    an NMI. `was_reset`: J-Link reset the board, so the core's state says nothing, and the program in the
    flash memory ran after that. `new`: as in `crash_words`."""
    line, check = error_line(text), "; check the console text"
    exception, name = (core["exception"], core["exceptionName"]) if core else (None, "")
    in_nmi = f"the core is in {name}, which alone does not prove a crash"
    if core is not None and core["crashed"]:
        return ""
    if line is None:
        return f"; {in_nmi}{check}" if exception == NMI else ""
    unknown = ("so {}cannot tell whether this program crashed or the line is from an earlier "
               "program")
    if was_reset:
        said = f"but J-Link reset the board to connect, {unknown.format('tan ')}"
    elif core is None:
        said = "but tan could not read the core, " + (
            "so it cannot tell whether this program crashed" if new else unknown.format("it "))
    elif exception == NMI:
        said = f"and {in_nmi}"
    elif exception in FAULTS:
        said = (f"and the core was in {name} in the last of two reads, which alone does not prove "
                "a crash")
    else:
        where = "" if exception == 0 else f" (it is in {name})"
        said = f"but the core is not in a fault{where}" + (
            "" if new else ", so the line can be from an earlier program")
    return f"; the RAM console has `{line}`, {said}{check}"
