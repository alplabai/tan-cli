# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1642: the pure half of `tan probe regs` -- halt a core, read its core and
fault registers, resume it.

The command runs three J-Link Commander sessions; the two that attach are built here:

0. (the command, `probe_plan.dp_script`) a DP-level SW-DP read, no CPU attach. It must
   show the manifest's `expect_dpidr`, else `probe_plan.AEN_DPIDR`, before any `connect`.
1. `state_script`: `connect` and two `mem32` reads of DHCSR (0xE000EDF0). No halt. The
   command refuses to halt unless this session's banner reports the expected SW-DP ID, CPUID
   `ram_run.M55_CPUID` and a Core-found AP on the claimed core (`ram_run.core_check`), and
   unless it shows no connect-under-reset fallback and no S_RESET_ST in DHCSR (`reset_seen`).
2. `halt_script`: `connect`, `halt` (J-Link prints the register dump for it), `mem32`
   reads of DHCSR, the SCB and DTCMCR, then -- only when session 1 found the core running --
   `go` and one more DHCSR read. For a core that was already halted tan sends no `go`, but J-Link may
   let it run when its session ends (seen with V10.16).
   No register is returned when DTCMCR has the size of the other core (`core_proof`).

The verbs are held to `ALLOWED_VERBS` (the tests scan every script): beyond the read
set there is `halt` and `go`, never a write, reset, erase or load. Every `mem32`
address is a register of the core itself, and `scripts_touch_window` lets the tests prove
that nothing enters 0x50000000-0x5FFFFFFF: a live read there can leave the debug port stuck
(tan-cli#1749).

Register addresses and bit positions are the ARMv8-M architecture's (System Control
Space, DHCSR, DFSR, IPSR exception numbers); no vendor value is used. The register-dump
parser is pinned by a JLinkExe V9.74 capture from an E1M-AEN803 M55-HE
(`tests/fixtures/jlink_halt_m55_he_v974.txt`).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from tan.core import core_proof, dhcsr, faultdecode, jlink_output
from tan.core.jlink_output import parse_dump
from tan.core.probe_plan import window_refusal

DHCSR = 0xE000EDF0
S_HALT, S_RESET_ST = 17, 25
#: `(first address, register names)` -- one `mem32` per run of consecutive words.
SCB_READS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (0xE000ED04, ("ICSR", "VTOR")),
    (0xE000ED14, ("CCR",)),
    (0xE000ED24, ("SHCSR", "CFSR", "HFSR", "DFSR", "MMFAR", "BFAR")),
    (0xE000ED88, ("CPACR",)),
)
STATE_SAMPLES = 2
ALLOWED_VERBS = frozenset({
    "selectemubysn", "si", "speed", "device", "exec", "connect", "mem32", "halt", "go", "exit",
})
#: DFSR.HALTED (bit 0): set by tan's own `halt`, so it is masked out of the fault decode
#: (the raw DFSR stays in `regs.scb`).
DFSR_HALTED = 1 << 0
#: The registers a usable report must carry; a banked ARMv8-M spelling satisfies one.
REQUIRED: dict[str, tuple[str, ...]] = {
    "PC": ("PC",), "LR": ("LR",), "SP": ("SP",), "XPSR": ("XPSR",),
    "CONTROL": ("CONTROL", "CONTROL_S", "CONTROL_NS"),
}
#: Reported when absent (`optionalMissing`), never an error.
OPTIONAL: dict[str, tuple[str, ...]] = {
    "MSP": ("MSP", "MSP_S", "MSP_NS"), "PSP": ("PSP", "PSP_S", "PSP_NS"),
}
RECOVERY = ("resume it with a J-Link Commander `go` on the same probe, or pulse nRESET with "
            "`tan reset --probe-usb-path <bus-port>`")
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
    """Session 2: `halt` (J-Link prints the register dump for it, so no `regs`), DHCSR,
    the SCB words, the size of the DTCM (tan-cli#1756), then `go` + DHCSR when `resume`. There is no
    `-ExitOnError`, so `go` is sent also when one of these reads fails."""
    lines = [*pre, "halt", _mem32(DHCSR, 1)]
    lines += [_mem32(addr, len(names)) for addr, names in SCB_READS]
    lines.append(core_proof.READ_LINE)
    if resume:
        lines += ["go", _mem32(DHCSR, 1)]
    return "\n".join([*lines, "exit"]) + "\n"


def script_verbs(script: str) -> list[str]:
    return [ln.split()[0].lower() for ln in script.splitlines() if ln.split()]


def scripts_touch_window(scripts: Sequence[str]) -> list[str]:
    """Every `mem32` line of `scripts` that overlaps 0x50000000-0x5FFFFFFF (should be none)."""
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
    return dhcsr.samples(transcript)


def _bit(value: int, n: int) -> bool:
    return bool(value >> n & 1)


def decode_dhcsr(value: int) -> dict[str, Any]:
    """The DHCSR status bits (ARMv8-M C1.6.3): S_HALT 17, S_SLEEP 18, S_LOCKUP 19,
    S_RETIRE_ST 24, S_RESET_ST 25, C_DEBUGEN 0."""
    return {
        "raw": f"0x{value:08X}", "halted": _bit(value, S_HALT), "sleeping": _bit(value, 18),
        "lockup": _bit(value, 19), "retiredSinceLastRead": _bit(value, 24),
        "resetSinceLastRead": _bit(value, S_RESET_ST), "debugEnabled": _bit(value, 0),
    }


def resume_after(samples: Sequence[int]) -> bool | None:
    """`True` when every pre-halt DHCSR sample shows a running core (so `go` restores it),
    `False` when any shows it halted (no `go`), `None` when fewer than
    `STATE_SAMPLES` were read (the state is unknown: do not halt)."""
    if len(samples) < STATE_SAMPLES:
        return None
    return not any(_bit(s, S_HALT) for s in samples)


def reset_seen(samples: Sequence[int]) -> bool:
    """A DHCSR sample with S_RESET_ST: the core was reset since the last read, so its
    state is not the one the user asked about."""
    return any(_bit(s, S_RESET_ST) for s in samples)


#: The next step after a reset (tan-cli#1759). S_RESET_ST stays set until it is read, so the first read
#: after a power-on shows it too. A new program comes last: it replaces the state the user asked about.
AFTER_A_RESET = ("Run `tan probe regs` again first: one earlier reset or power-on can be the whole cause. "
                 "Only if this message comes again, flash the board again or, on an Ensemble E8, run a "
                 "program that is known to be good with `tan flash --ram`. Both destroy the state that "
                 "you want to see.")
SESSION_ONE_RESET = (
    "the no-halt session shows a reset (J-Link's connect-under-reset fallback, or S_RESET_ST in "
    f"DHCSR): the core's state is not the one asked about, so nothing was halted. {AFTER_A_RESET}")


def halt_reset(transcript: str, under_reset: bool) -> str | None:
    """Why the halt session's registers are post-reset, else `None`: J-Link's
    connect-under-reset fallback, or S_RESET_ST in the first DHCSR after the halt (a reset
    between the sessions -- watchdog, Secure Enclave, another tool). S_RESET_ST clears on
    read, so a DHCSR read J-Link makes itself during `connect` can hide it."""
    if under_reset:
        return ("the halt session shows J-Link's connect-under-reset fallback: the registers "
                "are post-reset (regs.trusted false), not the state of the running core. "
                + AFTER_A_RESET)
    samples = dhcsr_samples(transcript)
    if samples and _bit(samples[0], S_RESET_ST):
        return ("DHCSR after the halt shows S_RESET_ST (bit 25): the core was reset after "
                "the no-halt session, so the registers (regs.trusted false) are not the state "
                "session 1 found. " + AFTER_A_RESET)
    return None


#: What a session that ended before any target output can and cannot say.
NO_TARGET_OUTPUT = ("no target command output was seen (no `J-Link>si` echo), so nothing "
                    "reached the target unless its output was lost")


def crash_resume_note() -> str:
    """The hedged resume warning for a halt session that ended with no target output."""
    return ("the halt session (meant to end with `go`) ended every time with " + NO_TARGET_OUTPUT
            + "; if it did, the core may be left halted -- read DHCSR (`mem32 0xE000EDF0, "
            "0x1`, bit 17 S_HALT) to check, and " + RECOVERY)


def attach_evidence(transcript: str) -> bool:
    """Did the session reach a core? A `Core found` / CPUID banner line, any output after
    the `halt` echo, or any DHCSR sample. A connect-failure marker alone proves nothing:
    J-Link retries a failed connect and may attach on the next try."""
    core = jlink_output.attached_core(transcript) or {}
    if core.get("coreFoundAp") is not None or core.get("cpuid") or dhcsr_samples(transcript):
        return True
    _before, halt, after = transcript.partition(f"{jlink_output.PROMPT}halt")
    return bool(halt) and any(
        ln.strip() and not ln.startswith(jlink_output.PROMPT) for ln in after.splitlines())


def resume_problem(transcript: str, resume: bool, reads: int = 1) -> str | None:
    """Why the core may be left halted after a halt session that was meant to resume it:
    no DHCSR after `go` with S_HALT clear. `None` when nothing was to be resumed, when it
    was confirmed, or when the session shows no evidence it ever attached (nothing was
    halted) -- judged from `attach_evidence`, never from a connect-failure marker. A
    session that died after echoing `halt` counts as attached: its output may be lost. `reads`: the
    DHCSR reads between the halt and `go`."""
    crashed_in_halt = (not jlink_output.read(transcript).completed
                       and any(jlink_output.answer(transcript, h) is not None for h in ("halt", "h")))
    if not resume or not (attach_evidence(transcript) or crashed_in_halt):
        return None
    samples = dhcsr_samples(transcript)
    after = samples[reads] if len(samples) > reads else None
    if after is not None and not _bit(after, S_HALT):
        return None
    seen = "was not read" if after is None else "still shows S_HALT"
    return (f"tan halted the core and meant to resume it, but DHCSR after `go` {seen}: "
            f"the core may be left halted -- {RECOVERY}")


def parse_scb(transcript: str) -> dict[str, int]:
    """The SCB words `halt_script` read, by name; a register J-Link did not dump is absent."""
    words = jlink_output.memory_words(transcript)
    return {name: words[addr + 4 * i] for addr, names in SCB_READS
            for i, name in enumerate(names) if addr + 4 * i in words}


def exception_name(ipsr: int) -> str:
    if ipsr >= 16:
        return f"IRQ{ipsr - 16}"
    return _EXCEPTIONS.get(ipsr, f"reserved({ipsr})")


def halt_refusal(claim: str | None, verdict: str, taken: bool = False) -> str | None:
    """Why `regs` must not halt: it needs a claimed core and an attach CONFIRMED on that
    core (stricter than `read`, which only refuses a contradiction). `verdict` is
    the one of `ram_run.core_check`. `taken`: tan chose the core, the user gave no `--core`."""
    if claim is None:
        return "`tan probe regs` halts a core, so it needs --core m55_he|m55_hp"
    want = claim.removeprefix("m55_")
    if verdict != want:
        given = f"tan took {claim} from the build" if taken else f"--core {claim}"
        return (f"{given}, but the attach was not confirmed on the M55-{want.upper()} "
                f"(verdict {verdict}); tan halts only a confirmed core")
    return None


def hp_pin_refusal(
    claim: str | None, pin_source: str | None, command: str = "tan probe regs"
) -> str | None:
    """A halt of the HP (`regs`, `dump --halt`) only on a part a manifest names as an Ensemble E8. Both M55s
    report CPUID 0x411FD220, so the core's identity rests on the access-port pin alone; a pin
    taken from the core name with no manifest is not enough to halt the HP on.

    The size of the DTCM proves the core too (`core_proof`, tan-cli#1756), but only after the halt.
    That is enough for `--core m55_he` without a manifest: a halt of the HP by mistake is short."""
    if claim != "m55_hp" or pin_source != "core-name":
        return None
    return (f"`{command} --core m55_hp` needs a system manifest whose part resolves to an "
            "Ensemble E8 (pass --build-root, and --sdk-root if the SKU does not resolve): the "
            "HP's identity rests on the access-port pin alone, and with no manifest that pin "
            "is only assumed from the core name")


def cpuid_refusal(cpuid: str | None, expected: int) -> str | None:
    """`None` when the attach banner's CPUID is `expected` (the Ensemble M55)."""
    try:
        if cpuid is not None and int(cpuid, 16) == expected:
            return None
    except ValueError:
        pass
    return (f"the attach reported CPUID {cpuid}, not 0x{expected:08X} (Cortex-M55); "
            "tan halts only a confirmed M55")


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


def _hexmap(values: dict[str, int]) -> dict[str, str]:
    return {k: f"0x{v:08X}" for k, v in values.items()}


def _absent(core: dict[str, int], table: dict[str, tuple[str, ...]]) -> list[str]:
    return [name for name, spellings in table.items() if not any(s in core for s in spellings)]


def fault_report(scb: dict[str, int]) -> dict[str, Any] | None:
    """The CFSR/HFSR/DFSR decode with DFSR.HALTED masked: tan's own `halt` sets it, so on
    a healthy core it would read as a fault. `dfsrMasked` names what was masked; the raw
    DFSR stays in `regs.scb`."""
    if not all(k in scb for k in ("CFSR", "HFSR", "DFSR")):
        return None
    fault = faultdecode.decode(cfsr=scb["CFSR"], hfsr=scb["HFSR"],
                               dfsr=scb["DFSR"] & ~DFSR_HALTED,
                               bfar=scb.get("BFAR"), mmfar=scb.get("MMFAR"))
    out = faultdecode.report_to_json(fault, None)
    out["dfsrMasked"] = ["HALTED"] if scb["DFSR"] & DFSR_HALTED else []
    return out


def _registers(res: RegsResult, transcript: str) -> None:
    dump, scb = parse_dump(transcript), parse_scb(transcript)
    core = dump.core
    missing = _absent(core, REQUIRED) + [
        n for _a, names in SCB_READS for n in names if n not in scb]
    res.report.update(core=_hexmap(core), fp=_hexmap(dump.fp), unparsed=dump.unparsed,
                      scb=_hexmap(scb), missing=missing, optionalMissing=_absent(core, OPTIONAL))
    if "XPSR" in core:
        ipsr = core["XPSR"] & 0x1FF
        res.report.update(ipsr=ipsr, exception=exception_name(ipsr))
    fault = fault_report(scb)
    if fault is not None:
        res.report["fault"] = fault
    if missing:
        res.incomplete = "J-Link's output did not carry " + ", ".join(missing)


def regs_result(transcript: str, resume: bool) -> RegsResult:
    """Read session 2's transcript into the `regs` report and its problems. The resume
    check runs whether or not the halt landed."""
    dhcsr = dhcsr_samples(transcript)
    marker = jlink_output.halt_failure(transcript)
    landed = bool(dhcsr) and _bit(dhcsr[0], S_HALT) and marker is None
    res = RegsResult({"resumed": resume,
                      "dhcsrAfterHalt": decode_dhcsr(dhcsr[0]) if dhcsr else None})
    if resume:
        after = dhcsr[1] if len(dhcsr) > 1 else None
        res.report["dhcsrAfterResume"] = decode_dhcsr(after) if after is not None else None
        res.resume_problem = resume_problem(transcript, resume)
    else:
        res.left_halted = True
    if not landed:
        why = f"J-Link reported `{marker}`" if marker else (
            "DHCSR after the halt does not show S_HALT" if dhcsr
            else "DHCSR after the halt was not read")
        res.halt_problem = f"the halt did not land ({why}); no registers are returned"
        return res
    _registers(res, transcript)
    return res
