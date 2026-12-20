# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1642: the pure half of `tan probe regs` -- halt a core, read its core and
fault registers, resume it.

Two J-Link Commander sessions, both built here:

1. `state_script`: `connect` and two `mem32` reads of DHCSR (0xE000EDF0). No halt. The
   command checks this session's banner (SW-DP ID, Core-found AP) BEFORE anything halts.
2. `halt_script`: `connect`, `halt`, `regs`, `mem32` reads of DHCSR and the SCB, then --
   only when session 1 found the core running -- `go` and one more DHCSR read, so a core
   that was already halted is left halted ("as found").

The verbs are held to `ALLOWED_VERBS` (the tests scan every script): beyond the read
set there is `halt`, `regs` and `go`, never a write, reset, erase or load. Every `mem32`
address is a fixed System Control Space register, outside 0x50000000-0x5FFFFFFF
(`probe_plan.window_refusal`), and `scripts_touch_window` lets the tests prove it.

Register addresses and bit positions are the ARMv8-M architecture's (System Control
Space, DHCSR, IPSR exception numbers); no vendor value is used.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Sequence

from tan.core import faultdecode
from tan.core.probe_plan import window_refusal
from tan.core.ram_run import _MEM32_LINE

DHCSR = 0xE000EDF0
#: `(first address, register names)` -- one `mem32` per run of consecutive words.
SCB_READS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (0xE000ED04, ("ICSR", "VTOR")),
    (0xE000ED14, ("CCR",)),
    (0xE000ED24, ("SHCSR", "CFSR", "HFSR", "DFSR", "MMFAR", "BFAR")),
    (0xE000ED88, ("CPACR",)),
)
STATE_SAMPLES = 2
ALLOWED_VERBS = frozenset({
    "selectemubysn", "si", "speed", "device", "exec", "connect", "mem32", "halt", "regs",
    "go", "exit",
})
#: The registers a usable report must carry.
REQUIRED = ("PC", "LR", "SP", "XPSR", "CONTROL")
#: J-Link's register-dump spellings, mapped to one name each.
_ALIASES = {
    "PC": "PC", "R15": "PC", "R15(PC)": "PC", "PC(R15)": "PC",
    "LR": "LR", "R14": "LR", "R14(LR)": "LR", "LR(R14)": "LR",
    "SP": "SP", "R13": "SP", "SP(R13)": "SP", "R13(SP)": "SP",
    "MSP": "MSP", "PSP": "PSP", "XPSR": "XPSR", "CONTROL": "CONTROL",
}
_REG = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*(?:\([A-Za-z0-9]+\))?)\s*=\s*([0-9A-Fa-f]{1,8})\b")
#: What J-Link prints when the halt did not land.
HALT_FAILURES = ("CPU could not be halted", "Failed to halt CPU", "CPU is not halted")
_EXCEPTIONS = {
    0: "Thread", 1: "Reset", 2: "NMI", 3: "HardFault", 4: "MemManage", 5: "BusFault",
    6: "UsageFault", 7: "SecureFault", 11: "SVCall", 12: "DebugMonitor", 14: "PendSV",
    15: "SysTick",
}


def _mem32(address: int, words: int) -> str:
    return f"mem32 0x{address:X}, 0x{words:X}"


def state_script(pre: Sequence[str]) -> str:
    """Session 1: `connect`, DHCSR read twice, `exit`. Nothing halts."""
    return "\n".join([*pre, *[_mem32(DHCSR, 1)] * STATE_SAMPLES, "exit"]) + "\n"


def halt_script(pre: Sequence[str], resume: bool) -> str:
    """Session 2: `halt`, `regs`, DHCSR, the SCB words, then `go` + DHCSR when `resume`."""
    lines = [*pre, "halt", "regs", _mem32(DHCSR, 1)]
    lines += [_mem32(addr, len(names)) for addr, names in SCB_READS]
    if resume:
        lines += ["go", _mem32(DHCSR, 1)]
    return "\n".join([*lines, "exit"]) + "\n"


def script_verbs(script: str) -> list[str]:
    return [ln.split()[0].lower() for ln in script.splitlines() if ln.split()]


def scripts_touch_window(scripts: Sequence[str]) -> list[str]:
    """Every `mem32` line of `scripts` that overlaps the unsafe window (should be none)."""
    bad = []
    for script in scripts:
        for line in script.splitlines():
            if line.startswith("mem32 "):
                addr, words = (int(t.strip().rstrip(","), 16) for t in line.split()[1:3])
                if window_refusal(addr, words):
                    bad.append(line)
    return bad


def dhcsr_samples(transcript: str) -> list[int]:
    """Every DHCSR word J-Link dumped, in transcript order (one per `mem32` of it)."""
    out = []
    for raw in transcript.splitlines():
        match = _MEM32_LINE.match(raw.strip())
        if match and int(match.group(1), 16) == DHCSR:
            out.append(int(match.group(2).split()[0], 16))
    return out


def decode_dhcsr(value: int) -> dict[str, Any]:
    """The DHCSR status bits (ARMv8-M C1.6.3): S_HALT 17, S_SLEEP 18, S_LOCKUP 19,
    S_RETIRE_ST 24, S_RESET_ST 25, C_DEBUGEN 0."""
    bit = lambda n: bool(value >> n & 1)  # noqa: E731
    return {
        "raw": f"0x{value:08X}", "halted": bit(17), "sleeping": bit(18), "lockup": bit(19),
        "retiredSinceLastRead": bit(24), "resetSinceLastRead": bit(25), "debugEnabled": bit(0),
    }


def resume_after(samples: Sequence[int]) -> bool | None:
    """`True` when every pre-halt DHCSR sample shows a running core (so `go` restores it),
    `False` when any shows it halted (left halted), `None` when fewer than
    `STATE_SAMPLES` were read (the state is unknown: do not halt)."""
    if len(samples) < STATE_SAMPLES:
        return None
    return not any(s >> 17 & 1 for s in samples)


def parse_core_regs(transcript: str) -> dict[str, int]:
    """The core registers of J-Link's `halt` / `regs` dump; the LAST value of each wins
    (the `regs` output). `mem32` dump lines are skipped, unknown names ignored."""
    regs: dict[str, int] = {}
    for raw in transcript.splitlines():
        if _MEM32_LINE.match(raw.strip()):
            continue
        for name, value in _REG.findall(raw):
            key = _ALIASES.get(name.upper())
            if key:
                regs[key] = int(value, 16)
    return regs


def parse_scb(transcript: str) -> dict[str, int]:
    """The SCB words `halt_script` read, by name; a register J-Link did not dump is absent."""
    words: dict[int, int] = {}
    for raw in transcript.splitlines():
        match = _MEM32_LINE.match(raw.strip())
        if match:
            base = int(match.group(1), 16)
            for i, tok in enumerate(match.group(2).split()):
                words.setdefault(base + 4 * i, int(tok, 16))
    return {name: words[addr + 4 * i] for addr, names in SCB_READS
            for i, name in enumerate(names) if addr + 4 * i in words}


def exception_name(ipsr: int) -> str:
    if ipsr >= 16:
        return f"IRQ{ipsr - 16}"
    return _EXCEPTIONS.get(ipsr, f"reserved({ipsr})")


def halt_refusal(claim: str | None, verdict: str) -> str | None:
    """Why `regs` must not halt: it needs a claimed core and an attach CONFIRMED on that
    core's access port (stricter than `read`, which only refuses a contradiction)."""
    if claim is None:
        return ("`tan probe regs` halts a core, so it needs --core m55_he|m55_hp (or a manifest "
                "with exactly one slice)")
    want = claim.removeprefix("m55_")
    if verdict != want:
        return (f"--core {claim}, but the attach was not confirmed on the M55-{want.upper()} "
                f"access port (verdict {verdict}); tan halts only a confirmed core")
    return None


@dataclass
class RegsResult:
    """The `regs` report plus the facts the command turns into issues (it owns the codes):
    `halt_problem` -> probe.halt-failed, `incomplete` -> probe.regs-incomplete,
    `resume_problem` -> probe.resume-unconfirmed, `left_halted` -> probe.left-halted."""

    report: dict[str, Any]
    halt_problem: str | None = None
    incomplete: str | None = None
    resume_problem: str | None = None
    left_halted: bool = False
    halted: bool = False


def _hexmap(values: dict[str, int]) -> dict[str, str]:
    return {k: f"0x{v:08X}" for k, v in values.items()}


def regs_result(transcript: str, resume: bool) -> RegsResult:
    """Read session 2's transcript into the `regs` report and its problems."""
    dhcsr = dhcsr_samples(transcript)
    halt_marker = next((m for m in HALT_FAILURES if m in transcript), None)
    landed = bool(dhcsr) and bool(dhcsr[0] >> 17 & 1) and halt_marker is None
    res = RegsResult({"resumed": resume, "dhcsrAfterHalt": decode_dhcsr(dhcsr[0]) if dhcsr else None})
    if not landed:
        why = f"J-Link reported `{halt_marker}`" if halt_marker else (
            "DHCSR after the halt does not show S_HALT" if dhcsr else "DHCSR after the halt was not read")
        res.halt_problem = f"the halt did not land ({why}); no registers are returned"
        return res
    res.halted = True
    core, scb = parse_core_regs(transcript), parse_scb(transcript)
    missing = [r for r in REQUIRED if r not in core] + [
        n for _a, names in SCB_READS for n in names if n not in scb]
    res.report.update(core=_hexmap(core), scb=_hexmap(scb), missing=missing)
    if "XPSR" in core:
        ipsr = core["XPSR"] & 0x1FF
        res.report.update(ipsr=ipsr, exception=exception_name(ipsr))
    if all(k in scb for k in ("CFSR", "HFSR", "DFSR")):
        fault = faultdecode.decode(cfsr=scb["CFSR"], hfsr=scb["HFSR"], dfsr=scb["DFSR"],
                                   bfar=scb.get("BFAR"), mmfar=scb.get("MMFAR"))
        res.report["fault"] = faultdecode.report_to_json(fault, None)
    if missing:
        res.incomplete = "J-Link's output did not carry " + ", ".join(missing)
    if resume:
        after = dhcsr[1] if len(dhcsr) > 1 else None
        res.report["dhcsrAfterResume"] = decode_dhcsr(after) if after is not None else None
        if after is None or after >> 17 & 1:
            res.resume_problem = ("`go` was sent but DHCSR after it "
                                  + ("was not read" if after is None else "still shows S_HALT")
                                  + "; the core may still be halted")
    else:
        res.left_halted = True
    return res
