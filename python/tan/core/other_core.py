# SPDX-License-Identifier: Apache-2.0
"""Holds the M55 that a write does not halt, through its own debug port (tan-cli#1825). Pure, and not used
by any command yet.

Four J-Link sessions without `connect`, so J-Link does not reset the board when the core does not answer:

* READ proves which core answers at the port. It writes nothing in the chip.
* HOLD halts it, CHECK sees that it stayed halted, RELEASE lets it go on. Only after a good READ. They
  give the port no address but DHCSR: a key that goes to another register of the core could change it.

Measured with J-Link V10.16 on an E1M-AEN803: READ on the M55-HP. HOLD, CHECK, RELEASE, a port that does
not answer, and V9.74 are not measured yet."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from tan.core import ap_access as ap
from tan.core import dhcsr
from tan.core.core_proof import DTCMCR, NAMES, size_kb
from tan.core.jlink_ending import session_end
from tan.core.jlink_output import reset_fallbacks
from tan.core.ram_run import M55_CPUID

CPUID, DHCSR = 0xE000ED00, int(dhcsr.ADDRESS, 16)
#: The debug port of an M55 on the E8. Both cores give the same number.
IDR = 0x34770008
#: Written to DHCSR: the key, then halt and debug on, or both off.
HALT, GO = 0xA05F0003, 0xA05F0000
#: The blocks of the port's registers: CSW, TAR, -, DRW; and CFG, -, BASE, IDR.
_ACCESS, _IDENTITY = 0xD00, 0xDF0
_CSW, _TAR, _DRW = 0, 1, 3
#: A restart asked for before the halt came up to 686 ms later (`tan.core.watchdog.WAIT_LINE`).
_WAIT = ap.Step("Sleep 1000")


@dataclass(frozen=True)
class Port:
    core: str
    address: int
    #: From the SDK metadata. The only thing here that tells the two cores apart.
    dtcm_kb: float


class State(StrEnum):
    #: READ: this core answers at the port.
    PROVEN = "proven"
    #: READ: nothing answers there. The core may still run, or start later: never call it "not running".
    NO_ANSWER = "no-answer"
    #: After HOLD, CHECK or RELEASE: the core is halted.
    HELD = "held"
    #: After HOLD, CHECK or RELEASE: the core runs.
    FREE = "free"
    #: None of them. After a HOLD the core may be halted all the same.
    NOT_PROVEN = "not-proven"


@dataclass(frozen=True)
class Result:
    state: State
    #: Why it is not the state that the session was for.
    reason: str | None = None
    #: The last DHCSR of the session, and the one before tan wrote to it.
    dhcsr: int | None = None
    before: int | None = None
    dpidr: int | None = None


def read_steps(port: Port) -> tuple[ap.Step, ...]:
    return (
        *ap.open_port(), ap.select(port.address + _IDENTITY),
        *ap.read_ap(3, "idr"), *ap.read_ap(2, "base"),
        ap.select(port.address + _ACCESS), *ap.read_ap(_CSW, "csw-before"),
        ap.write_ap(_CSW, ap.CSW), *ap.read_ap(_CSW, "csw"),
        ap.write_ap(_TAR, CPUID), *ap.read_ap(_TAR, "tar"), *ap.read_ap(_DRW, "cpuid"),
        ap.write_ap(_TAR, DTCMCR), *ap.read_ap(_DRW, "dtcmcr"),
        ap.write_ap(_TAR, DHCSR), *ap.read_ap(_DRW, "dhcsr"), *ap.close_port())


def _at_dhcsr(port: Port, *steps: ap.Step) -> tuple[ap.Step, ...]:
    """Any line can have no effect, and what the session before left counts then: the other core's port,
    another address, or an address step that moves TAR to the next register after each access. So these
    lines are sent twice, and no DRW is read between the last TAR and the write in `steps`. The board
    test proves only these very lines (`tests/fixtures/other_core_scripts.txt`)."""
    tar = ap.write_ap(_TAR, DHCSR)
    return (
        *ap.open_port(), *[ap.select(port.address + _ACCESS)] * 2,
        *[ap.write_ap(_CSW, ap.CSW)] * 2, *ap.read_ap(_CSW, "csw"),
        tar, *ap.read_ap(_DRW, "before"), tar, tar, *ap.read_ap(_TAR, "tar"),
        *steps, *ap.close_port())


def _write_dhcsr(value: int) -> tuple[ap.Step, ...]:
    """The second line waits for the end of the write. Its number means nothing."""
    return ap.write_ap(_DRW, value), ap.Step("ReadDP 3", "after-write")


def hold_steps(port: Port) -> tuple[ap.Step, ...]:
    return _at_dhcsr(port, *_write_dhcsr(HALT), *ap.read_ap(_DRW, "at-once"),
                     _WAIT, *ap.read_ap(_DRW, "dhcsr"))


def check_steps(port: Port) -> tuple[ap.Step, ...]:
    return _at_dhcsr(port, *ap.read_ap(_DRW, "dhcsr"))


def release_steps(port: Port) -> tuple[ap.Step, ...]:
    return _at_dhcsr(port, *_write_dhcsr(GO), *ap.read_ap(_DRW, "dhcsr"))


def _session(steps: Sequence[ap.Step], stdout: str, stderr: str, returncode: int,
             ) -> tuple[ap.Answers, str | None]:
    """The answers, and why the session as a whole proves nothing."""
    found = ap.answers(steps, stdout)
    if returncode != 0 or not session_end(stdout, stderr, returncode).whole:
        return found, "J-Link did not end normally"
    if not found.whole:
        return found, "J-Link's output does not show every line of the script once"
    if any(reset_fallbacks(f"{stdout}\n{stderr}").values()):
        return found, "J-Link reset the board"
    if found.value("dpidr") in ap.SILENT:
        return found, "the chip ID could not be read"
    if not ap.powered(found.value("power")):
        return found, "the debug port has no power, or reports an error"
    return found, None


def _hex(value: int | None) -> str:
    return "no value" if value is None else f"0x{value:08X}"


def judge_read(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    found, problem = _session(read_steps(port), stdout, stderr, returncode)
    dpidr = found.value("dpidr")
    if problem:
        return Result(State.NOT_PROVEN, problem, dpidr=dpidr)
    if (found.silent("cpuid") and found.silent("dtcmcr")
            and (found.silent("idr") or found.value("idr") == IDR)):
        return Result(State.NO_ANSWER, f"no core answers at 0x{port.address:08X}", dpidr=dpidr)
    dtcmcr = found.value("dtcmcr")
    wrong = [f"{name} is {_hex(found.value(key))}" for name, key, good in (
        ("IDR", "idr", found.value("idr") == IDR),
        ("CSW", "csw", ap.word_access(found.value("csw"))),
        ("TAR", "tar", found.value("tar") == CPUID),
        ("CPUID", "cpuid", found.value("cpuid") == M55_CPUID),
        (f"DTCMCR of the {NAMES.get(port.core, port.core)}", "dtcmcr",
         dtcmcr is not None and size_kb(dtcmcr) == port.dtcm_kb),
        ("DHCSR", "dhcsr", found.value("dhcsr") not in ap.SILENT),
        ("CTRL/STAT", "power-after", ap.powered(found.value("power-after"))),
    ) if not good]
    wrong += [f"`{line}` was not confirmed" for line in found.unconfirmed]
    if wrong:
        return Result(State.NOT_PROVEN, "; ".join(wrong), dpidr=dpidr)
    return Result(State.PROVEN, dhcsr=found.value("dhcsr"), dpidr=dpidr)


def _core_state(value: int | None) -> State:
    """Halted, or running and not asked to halt."""
    if value in ap.SILENT:
        return State.NOT_PROVEN
    if dhcsr.proves_halt(value):
        return State.HELD
    return State.NOT_PROVEN if value & (dhcsr.C_HALT | dhcsr.S_HALT) else State.FREE


def _judge(steps: Sequence[ap.Step], wanted: State, since_the_hold: tuple[str, ...],
           stdout: str, stderr: str, returncode: int) -> Result:
    """`since_the_hold`: the reads of DHCSR that must not show a reset. A read clears the mark, so it
    tells of a reset since the read before."""
    found, problem = _session(steps, stdout, stderr, returncode)
    last = found.value("dhcsr")
    if problem is None and not ap.word_access(found.value("csw")):
        problem = f"CSW is {_hex(found.value('csw'))}"
    if problem is None and found.value("tar") != DHCSR:
        problem = f"TAR is {_hex(found.value('tar'))}"
    if problem is None and (found.unconfirmed or not ap.powered(found.value("power-after"))):
        problem = "J-Link did not confirm every access"
    earlier = [found.value(name) for name in ("before", "at-once") if name in found.values]
    if problem is None and any(value in ap.SILENT for value in earlier):
        problem = "DHCSR could not be read"
    if problem is None and any((found.value(name) or 0) & dhcsr.S_RESET_ST for name in since_the_hold):
        problem = "the core was reset"
    state = State.NOT_PROVEN if problem else _core_state(last)
    if state is not wanted and problem is None:
        problem = f"DHCSR is {_hex(last)}"
    return Result(state, problem, last, found.value("before"), found.value("dpidr"))


def judge_hold(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """`before` tells whether something else had halted the core: then tan must not let it go on."""
    return _judge(hold_steps(port), State.HELD, ("at-once", "dhcsr"), stdout, stderr, returncode)


def judge_check(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    return _judge(check_steps(port), State.HELD, ("before", "dhcsr"), stdout, stderr, returncode)


def judge_release(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    return _judge(release_steps(port), State.FREE, (), stdout, stderr, returncode)
