# SPDX-License-Identifier: Apache-2.0
"""Which program runs after a Flow D write (tan-cli#1730). Pure, except `load_witness`, which reads
the build's `.config`.

A tick counter that has just started proves a restart, but not of which program: the old and the new
one can keep it at the same address. VTOR, the address of the vector table in use, says where the
running program is, and it can be read without a halt. Measured on the M55-HE of an E1M-AEN803 with
J-Link V10.16: a program in MRAM at 0x80250000 was replaced by one that the boot list copies to the
ITCM. After every pin reset the old program ran again, with VTOR 0x80250000 instead of 0.

VTOR cannot tell two programs at the same address apart. There the compare with the chip shows that
the new one is in the flash, and the tick counter shows that it was started."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tan.core import dhcsr
from tan.core.dhcsr import samples as dhcsr_words
from tan.core.flow_d_messages import times
from tan.core.flow_d_report import (
    DHCSR_S_HALT, DHCSR_S_LOCKUP, PCSR_NO_SAMPLES, dhcsr_confirms_reset, pcsr_in_ranges,
)
from tan.core.flow_d_uptime import UptimeProbe, load_uptime_probe, uptime_evidence
from tan.core.jlink_stop_messages import TAN_ERROR
from tan.core.ram_run import MRAM_BASE, ElfImage

NEW, OTHER, UNKNOWN = "new", "other", "unknown"
#: Zephyr, CMSIS and GCC startup files.
_TABLES = ("_vector_table", "_vector_start", "__isr_vector", "__Vectors", "g_pfnVectors")
#: Zephyr copies the table to RAM there.
_MOVED_TABLE = "_sram_vector_start"
#: MCUboot: it starts another program, so another VTOR is what a good boot looks like.
_STARTS_ANOTHER = ("CONFIG_MCUBOOT", "boot_go", "context_boot_go")
_VTOR_MASK = 0xFFFFFF80
_MRAM = (MRAM_BASE, MRAM_BASE + 0x1000000)


@dataclass(frozen=True)
class NewProgram:
    """`table`: the address of its vector table, `None` when the ELF does not say it. `spans`: all
    its memory, `code`: the part that is executed."""

    table: int | None
    moved_table: int | None
    spans: tuple[tuple[int, int], ...]
    code: tuple[tuple[int, int], ...]
    starts_another: bool


@dataclass(frozen=True)
class BootWitness:
    """What the ELF of the new program gives the check after the write."""

    uptime: UptimeProbe | None = None
    program: NewProgram | None = None


def load_witness(elf: ElfImage | None, elf_path: str) -> BootWitness:
    return BootWitness(load_uptime_probe(elf, elf_path), new_program(elf))


def new_program(elf: ElfImage | None) -> NewProgram | None:
    if elf is None:
        return None
    known = {n: at for n, (at, _size) in elf.symbols.items() if n not in elf.ambiguous}
    table = next((known[n] for n in _TABLES if n in known), None)
    return NewProgram(
        None if table is None else table & _VTOR_MASK,
        known.get(_MOVED_TABLE),
        tuple((s.vaddr, s.vaddr + s.memsz) for s in elf.segments if s.memsz),
        tuple((s.vaddr, s.vaddr + s.filesz) for s in elf.segments if s.filesz and s.flags & 1),
        any(n in elf.symbols for n in _STARTS_ANOTHER))


def vtor_in(transcript: str) -> int | None:
    """The last value that a `mem32` of VTOR printed. All ones is no answer."""
    found = re.findall(r"E000ED08\s*=\s*([0-9A-Fa-f]{8})", transcript)
    value = int(found[-1], 16) if found else None
    return None if value == 0xFFFFFFFF else value


def _within(address: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(low <= address < high for low, high in spans)


def judge(program: NewProgram | None, vtor: int | None, samples: Sequence[int]) -> str:
    """`samples`: values of the program counter. Evidence that does not agree is `UNKNOWN`."""
    if program is None or program.starts_another:
        return UNKNOWN
    real = [pc for pc in samples if pc not in PCSR_NO_SAMPLES]
    inside = bool(real) and all(_within(pc, program.code) for pc in real)
    # One sample can be in a program of the chip's ROM.
    outside = len(real) >= 2 and not any(_within(pc, program.spans) for pc in real)
    if vtor is not None and vtor == program.table:
        return UNKNOWN if outside else NEW
    if (vtor is None or program.table is None or vtor == program.moved_table
            or _within(vtor, program.spans)):  # not read, or the program moved its table
        return OTHER if outside else NEW if inside else UNKNOWN
    if any(_within(pc, program.spans) for pc in real):
        return UNKNOWN
    # Outside MRAM, VTOR alone is not enough: a program can move its table to RAM that its ELF
    # does not name, and a core without a clock can read as 0.
    return OTHER if outside or _MRAM[0] <= vtor < _MRAM[1] else UNKNOWN


def evidence(program: NewProgram | None, vtor: int | None) -> dict[str, Any]:
    """For `jlink.bootProbe`."""
    table = program.table if program else None
    return {
        "vtor": None if vtor is None else f"0x{vtor:08X}",
        "vectorTable": None if table is None else f"0x{table:08X}"}


#: In the message of a good write, when tan refused its own script of the boot check.
NOT_ASKED = "tan did not check whether the new program started"


def check_not_run(why: str, ended: bool) -> dict[str, Any]:
    """The update of the `jlink` block when the boot check was not started. `ended`: false when the listing
    ran into the time limit. When tan refused its own script, nothing proves a start, and `message` is the
    whole text for the user."""
    check = {"performed": False, "dhcsr": None, "ended": ended, "trouble": [], "reason": why}
    if TAN_ERROR not in why:
        return {"bootProbe": check}
    return {"reset": "unconfirmed", "bootProbe": {**check, "message": (
        f"{NOT_ASKED}. The boot check did not run: {why}. "
        "J-Link reported a good write. If the console shows the new app it booted.")}}


def veto(block: dict[str, Any]) -> bool:
    """tan refused its own script of the boot check."""
    return TAN_ERROR in block.get("bootProbe", {}).get("reason", "")


def other_runs(vtor: int | None, samples: Sequence[int]) -> dict[str, Any]:
    """The update of the `jlink` block when another program runs."""
    return {
        "reset": "unconfirmed", "coreRunning": True, "runningProgram": OTHER,
        "resetNote": f"VTOR is {evidence(None, vtor)['vtor']} and the PC samples are "
        f"{', '.join(f'0x{pc:08X}' for pc in samples) or 'missing'}: they do not belong to the "
        "new program. The compare with the chip says what is in the flash."}


def conclude(
    block: dict[str, Any], text: str, dhcsr: int | None, samples: Sequence[int],
    witness: BootWitness, image_ranges: Sequence[tuple[int, int]], elapsed: float | None,
) -> bool:
    """Whether the boot check confirms the reset or the boot; fills the `jlink` block. `elapsed`:
    seconds between the end of the write and the end of the check."""
    check = block["bootProbe"]
    halted = dhcsr is not None and bool(dhcsr & (DHCSR_S_HALT | DHCSR_S_LOCKUP))
    booted = None
    if witness.uptime is not None and elapsed is not None:
        check["uptime"], booted = uptime_evidence(text, witness.uptime, elapsed)
    vtor = vtor_in(text)
    check.update(evidence(witness.program, vtor))
    if len(words := dhcsr_words(text)) > 1:
        check["dhcsrEnd"] = f"0x{words[-1]:08X}"
    runs = judge(witness.program, vtor, samples)
    if runs == OTHER and dhcsr is not None and not halted:
        block.update(other_runs(vtor, samples))
        return False
    block["runningProgram"] = NEW if runs == NEW else UNKNOWN
    if dhcsr is not None and dhcsr_confirms_reset(dhcsr):
        block.update(
            reset="pin-reset", resetConfirmedBy="dhcsr", dhcsr=f"0x{dhcsr:08X}",
            witness=f"DHCSR 0x{dhcsr:08X}, S_RESET_ST set",
            resetNote="DHCSR, read without a halt, shows S_RESET_ST set with S_HALT and S_LOCKUP "
            "clear: a reset happened and the core runs.")
        return True
    if booted and runs == NEW:
        block.update(booted)
        return True
    block["restarted"] = bool(booted)
    # tan-cli#1537: PC samples inside the new image's range are no proof of a boot. An image
    # previously linked there produces the same ones.
    if not halted and pcsr_in_ranges(samples, image_ranges):
        block["coreRunning"] = check["pcsrInImageRange"] = True
        if block.get("reset") != "unconfirmed":  # J-Link reported no problem with the reset
            return False
        block["resetNote"] = (
            "every PC sample (DWT_PCSR, read without halting) lies inside the flashed image's "
            "range, but an image previously linked there produces the same samples: the new "
            "image is not proven to run, and the PIN reset is not proven.")
    return False


def locked_up(sessions: Sequence[Sequence[int]]) -> int | None:
    """The first DHCSR value of the read-back sessions that shows a core in lockup."""
    return next((
        v for values in sessions for v in values if v != dhcsr.NO_ANSWER and v & DHCSR_S_LOCKUP),
        None)


RESTARTS = "may keep restarting, or it wakes from a deep sleep"


def look_again(block: dict[str, Any], sessions: Sequence[Sequence[int]]) -> None:
    """A program that crashes after every reset can look good at the first read of DHCSR in the boot
    check. `sessions`: the DHCSR values of each read-back session after it. S_LOCKUP in any later read
    is a crash. The first read alone can still show the previous program, because the reset that tan
    sent can take effect after it, so its S_LOCKUP counts only when the core was reset once more.
    A read clears S_RESET_ST, so a later value of the same session with it shows a new reset, and tan
    sends none there; in the boot check, only when the first value has it too. The tick counter can
    show the same (`uptime_restarts`). Corrects the `jlink` block; without a boot check there is
    nothing to correct."""
    if "coreRunning" not in block:
        return
    check = block.get("bootProbe", {})
    boot = [int(check[key], 16) for key in ("dhcsr", "dhcsrEnd") if check.get(key)]
    seen = [*([boot] if boot and boot[0] & dhcsr.S_RESET_ST else []), *sessions]
    answers = [[v for v in values if v != dhcsr.NO_ANSWER] for values in seen]
    again = next((v for values in answers for v in values[1:] if v & dhcsr.S_RESET_ST), None)
    ticks = block.get("runningProgram") == NEW and check.get("uptime", {}).get("restarted")
    value = locked_up([boot[1:], *sessions])
    if value is None and (again is not None or ticks):
        value = locked_up([boot[:1]])
    if value is not None:
        block.update(coreState="locked-up", coreRunning=False)
        said = (f"DHCSR was 0x{value:08X}, S_LOCKUP set: the core was in lockup, so the program that "
                "runs has crashed")
    elif again is not None:
        block["coreState"] = "reset-again"
        said = (f"a later read shows DHCSR 0x{again:08X}, S_RESET_ST set again: the core was reset, "
                f"so the program {RESTARTS}")
    elif ticks:
        block["coreState"] = "reset-again"
        said = (f"the tick counter {check['uptime']['symbol']} started again more than one time "
                f"({', '.join(check['uptime']['ticks'])}), so the program {RESTARTS}")
    else:
        return
    if block.get("witness"):
        block["witness"] += f"; {said}"
    before = "A reset happened, but" if block.get("resetConfirmedBy") == "dhcsr" else (
        f"{block['resetNote'].rstrip('.')}. But" if block.get("resetNote") else "After the reset,")
    block["resetNote"] = f"{before} {said}."


def compared(extra: Mapping[str, Any]) -> bool:
    """`extra` of an entry: the data on the chip was just compared, so a power cycle does no harm."""
    fresh = extra.get("jlink", {}).get("freshReadback") or {}
    return fresh.get("state") == "verified"


def in_lockup(fresh: Mapping[str, Any]) -> bool:
    """`jlink.freshReadback` with the state `unreachable`: the first read found no other data, only
    a core in lockup, and there was no good read with the core halted."""
    return "unconfirmed" in fresh.get("haltedRead", {})


#: `flow_d_power_advice` takes it out when another entry of the run failed.
OR_POWER_CYCLE = "; otherwise switch the board's power off and on"


def next_step(extra: Mapping[str, Any], flow_d: bool) -> str:
    """The last part of `flash.jlink-reset-unconfirmed`."""
    advice = "" if flow_d and not compared(extra) else OR_POWER_CYCLE
    return f"If the console shows the new app it booted{advice}."


def unseen(jlink: Mapping[str, Any]) -> str:
    """The middle part of `flash.jlink-reset-unconfirmed`: what the boot check saw."""
    check = jlink.get("bootProbe", {})
    if check.get("performed") is False:
        return f"the boot check did not run: {check['reason']} "
    if check.get("crashed"):
        return (f"J-Link crashed{times(check.get('crashes', 1))} in the boot check; this is no reason "
                "to flash again. ")
    if jlink.get("coreState") == "locked-up":
        return "the core is in lockup, so the program that runs has crashed. "
    if jlink.get("coreState") == "reset-again":
        return f"the core was reset again after the check, so the program {RESTARTS}. "
    if jlink.get("restarted"):
        return ("a program started after the write, but tan could not see whether it is the new "
                "one. ")
    if jlink.get("coreRunning"):
        return ("core running, reset not proven: a read-only DHCSR/PCSR check shows a running "
                "core but not a reset since the write -- it may be the old image. ")
    return ("no witness: the halt failed and the read-only DHCSR/PCSR check read nothing "
            "that confirms the reset (the target may be in low power). ")
