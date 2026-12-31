# SPDX-License-Identifier: Apache-2.0
"""Holds the M55 that a write does not halt, through its own debug port (tan-cli#1825). Pure, and not used
by any command yet.

J-Link sessions without `connect`, so J-Link does not reset the board when the core does not answer:

* READ proves which core answers at the port, and what its DHCSR is. It writes no memory or core register.
* HOLD halts the core, and RELEASE lets it go on. Only after a good READ. They give the port no address but
  DHCSR: a key that goes to another register of the core could change it.

The order around a write: READ until `settle` says `proven`, HOLD, READ for `judge_held`, the write, READ for
`judge_held`, RELEASE. **Only `judge_held` proves that the core is halted:** HOLD does not prove which core it
has halted. Reading DHCSR clears its mark of a reset, so nothing else may read it between HOLD and that READ,
and that READ is not repeated.

Measured with J-Link V10.16 on the M55-HP of an E1M-AEN803: READ (273 sessions), HOLD (121) and RELEASE (118),
all with the expected verdict and without a reset. Not measured: this READ at a port that does not answer, V9.74,
the M55-HE through this path, and a held core across a reset or a real write."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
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
    #: One READ: nothing answered. No result yet, see `settle`.
    SILENT_ONCE = "silent-once"
    #: `settle`: nothing answers. The core may still run, or start later: never call it "not running".
    NO_ANSWER = "no-answer"
    #: HOLD: the core at the port has taken the halt. Not proven: which core. See `judge_held`.
    HALT_TAKEN = "halt-taken"
    #: `judge_held`: this core is halted, and was not reset since HOLD.
    HELD = "held"
    #: `judge_held`: this core runs. RELEASE: it runs, without debug.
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
    #: `SILENT_ONCE`: the kind of silence, `failed` or the number that every silent read gave.
    silence: str | None = None


def read_steps(port: Port) -> tuple[ap.Step, ...]:
    return (
        *ap.open_port(), ap.select(port.address + _IDENTITY),
        *ap.read_ap(3, "idr"), *ap.read_ap(2, "base"),
        ap.select(port.address + _ACCESS), *ap.read_ap(_CSW, "csw-before"),
        ap.write_ap(_CSW, ap.CSW), *ap.read_ap(_CSW, "csw"),
        ap.write_ap(_TAR, CPUID), *ap.read_ap(_TAR, "tar"), *ap.read_ap(_DRW, "cpuid"),
        ap.write_ap(_TAR, DTCMCR), *ap.read_ap(_DRW, "dtcmcr"),
        ap.write_ap(_TAR, DHCSR), *ap.read_ap(_TAR, "tar-dhcsr"), *ap.read_ap(_DRW, "dhcsr"),
        *ap.close_port())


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
    if found.value("dpidr") in (None, *ap.SILENT):
        return found, "the chip ID could not be read"
    if not ap.powered(found.value("power")):
        return found, "the debug port has no power, or reports an error"
    return found, None


def _hex(value: int | None) -> str:
    return "no value" if value is None else f"0x{value:08X}"


def _silence(found: ap.Answers) -> str | None:
    """How the port was silent, as far as one session can tell; `None`: it was not. An access that fails leaves an error
    behind that blocks all later ones, so failures count only when no read at all was good."""
    names = ("idr", "base", "csw-before", "csw", "tar", "cpuid", "dtcmcr", "tar-dhcsr", "dhcsr")
    if found.unreadable or any(line.startswith("WriteDP") for line in found.unconfirmed):
        return None
    if found.failed:
        return "failed" if set(names) <= set(found.failed) else None
    if found.unconfirmed or not ap.powered(found.value("power-after")):
        return None
    if (found.value("idr") == IDR and ap.word_access(found.value("csw"))
            and (found.value("tar"), found.value("tar-dhcsr")) == (CPUID, DHCSR)):
        names = ("cpuid", "dtcmcr", "dhcsr")
    said = {found.value(name) for name in names}
    return _hex(said.pop()) if len(said) == 1 and found.silent("dhcsr") else None


def judge_read(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """One look: `PROVEN`, `SILENT_ONCE` or `NOT_PROVEN`."""
    found, problem = _session(read_steps(port), stdout, stderr, returncode)
    dpidr, word, dtcmcr = (found.value(name) for name in ("dpidr", "dhcsr", "dtcmcr"))
    if problem:
        return Result(State.NOT_PROVEN, problem, dpidr=dpidr)
    silence = _silence(found)
    if silence:
        return Result(State.SILENT_ONCE, f"nothing answered at 0x{port.address:08X}", dpidr=dpidr,
                      silence=silence)
    wrong = [f"{name} is {_hex(found.value(key))}" for name, key, good in (
        ("IDR", "idr", found.value("idr") == IDR),
        ("CSW", "csw", ap.word_access(found.value("csw"))),
        ("TAR", "tar", found.value("tar") == CPUID),
        ("CPUID", "cpuid", found.value("cpuid") == M55_CPUID),
        (f"DTCMCR of the {NAMES.get(port.core, port.core)}", "dtcmcr",
         dtcmcr is not None and size_kb(dtcmcr) == port.dtcm_kb),
        ("TAR", "tar-dhcsr", found.value("tar-dhcsr") == DHCSR),
        ("DHCSR", "dhcsr", dhcsr.is_real(word) and word != dtcmcr),
        ("CTRL/STAT", "power-after", ap.powered(found.value("power-after"))),
    ) if not good]
    wrong += [f"`{line}` was not confirmed" for line in found.unconfirmed]
    if wrong:
        return Result(State.NOT_PROVEN, "; ".join(wrong), dpidr=dpidr)
    return Result(State.PROVEN, dhcsr=word, dpidr=dpidr)


#: The sessions that must agree before "nothing answers" counts: one failed access looks the same.
LOOKS = 3


def settle(looks: Sequence[Result]) -> Result | None:
    """What the READs before a HOLD say together, each one a session of its own. `None`: look again."""
    last = looks[-1] if looks else None
    if last is not None and last.state is State.PROVEN:
        return last
    if len(looks) < LOOKS:
        return None
    if (all(look.state is State.SILENT_ONCE for look in looks)
            and len({(look.dpidr, look.silence) for look in looks}) == 1):
        return replace(last, state=State.NO_ANSWER)
    why = next((look.reason for look in reversed(looks) if look.state is State.NOT_PROVEN), None)
    return Result(State.NOT_PROVEN, why or "the looks at the port do not agree", dpidr=last.dpidr)


def judge_held(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """The first READ after HOLD, or after the write: is this core still held? Everything but `HELD` stops
    a write, also a port that does not answer."""
    look = judge_read(port, stdout, stderr, returncode)
    if look.state is not State.PROVEN:
        return replace(look, state=State.NOT_PROVEN)
    if look.dhcsr & dhcsr.S_RESET_ST:
        return replace(look, state=State.NOT_PROVEN, reason="the core was reset")
    if dhcsr.proves_halt(look.dhcsr):
        return replace(look, state=State.HELD)
    free = not look.dhcsr & (dhcsr.C_HALT | dhcsr.S_HALT)
    return replace(look, state=State.FREE if free else State.NOT_PROVEN, reason=f"DHCSR is {_hex(look.dhcsr)}")


def _written(steps: Sequence[ap.Step], stdout: str, stderr: str, returncode: int,
             ) -> tuple[ap.Answers, str | None]:
    """The answers of HOLD or RELEASE, and why they prove nothing."""
    found, problem = _session(steps, stdout, stderr, returncode)
    if problem:
        return found, problem
    if not ap.word_access(found.value("csw")):
        return found, f"CSW is {_hex(found.value('csw'))}"
    if found.value("tar") != DHCSR:
        return found, f"TAR is {_hex(found.value('tar'))}"
    if found.unconfirmed or not ap.powered(found.value("power-after")):
        return found, "J-Link did not confirm every access"
    for name in ("before", "at-once", "dhcsr"):
        if name in found.values and not dhcsr.is_real(found.value(name)):
            return found, f"DHCSR is {_hex(found.value(name))}, which is no answer of a core"
    return found, None


def _result(found: ap.Answers, good: State, problem: str | None) -> Result:
    return Result(State.NOT_PROVEN if problem else good, problem, found.value("dhcsr"),
                  found.value("before"), found.value("dpidr"))


def judge_hold(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """Never `HELD`: only `judge_held` with the READ after it says that. `before` tells whether something
    else had halted the core: then tan must not let it go on."""
    found, problem = _written(hold_steps(port), stdout, stderr, returncode)
    after = [found.value(name) for name in ("at-once", "dhcsr")]
    if problem is None and any(word & dhcsr.S_RESET_ST for word in after):
        problem = "the core was reset"
    if problem is None and not all(dhcsr.proves_halt(word) for word in after):
        problem = " and ".join(f"DHCSR is {_hex(word)}" for word in dict.fromkeys(after))
    return _result(found, State.HALT_TAKEN, problem)


def judge_release(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """`FREE` only when the core was held until then, and runs now without debug."""
    found, problem = _written(release_steps(port), stdout, stderr, returncode)
    if problem is None and not dhcsr.proves_halt(found.value("before")):
        problem = f"the core was not held before: DHCSR was {_hex(found.value('before'))}"
    asked = dhcsr.C_DEBUGEN | dhcsr.C_HALT | dhcsr.S_HALT
    if problem is None and found.value("dhcsr") & asked:
        problem = f"DHCSR is {_hex(found.value('dhcsr'))}"
    return _result(found, State.FREE, problem)
