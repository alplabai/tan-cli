# SPDX-License-Identifier: Apache-2.0
"""Holds the M55 that a write does not halt, through its own debug port (tan-cli#1825). Pure: the scripts and
the reading of their answers. `other_core_plan` decides, and `tan.commands.flash_other_core` runs them.

J-Link sessions without `connect`, so J-Link does not reset the board when the core does not answer:

* READ proves which core answers at the port, and what its DHCSR is. It writes no memory or core register.
* HOLD halts the core, and RELEASE lets it go on. Only after a good READ. They give the port no address but
  DHCSR: a key that goes to another register of the core could change it.

The order around a write: READ until `settle` says `proven`, HOLD, READ for `judge_held`, the write, READ for
`judge_held`, RELEASE. **Only `judge_held` proves that the core is halted:** HOLD does not prove which core it
has halted. Reading DHCSR clears its mark of a reset, so nothing else may read it between HOLD and that READ,
and that READ is not repeated.

`other_core_board` has what was measured on the board, and what was not."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from tan.core import ap_access as ap
from tan.core import dhcsr
from tan.core.core_proof import DTCMCR, NAMES, size_kb
from tan.core.jlink_ending import session_end
from tan.core.jlink_output import reset_fallbacks
from tan.core.other_core_board import HOLD_WAIT_MS, LOOKS, RESET_MARK
from tan.core.other_core_board import Port as Found
from tan.core.ram_run import M55_CPUID

#: Before each script. J-Link's starter puts `exec DisableAutoUpdateFW` in front, and the probe is chosen
#: between them.
HEAD = ("si SWD", "speed 1000")
CPUID, DHCSR = 0xE000ED00, int(dhcsr.ADDRESS, 16)
#: The debug port of an M55 on the E8. Both cores give the same number.
IDR = 0x34770008
#: Its ROM table. Measured on the M55-HP.
BASE = 0xE00FF003
#: Written to DHCSR: the key, then halt and debug on, or both off.
HALT, GO = 0xA05F0003, 0xA05F0000
WAS_RESET = "the core was reset"
#: The blocks of the port's registers: CSW, TAR, -, DRW; and CFG, -, BASE, IDR.
_ACCESS, _IDENTITY = 0xD00, 0xDF0
_CSW, _TAR, _DRW = 0, 1, 3
_WAIT = ap.Step(f"Sleep {HOLD_WAIT_MS}")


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
    #: One READ or `settle`, when this core did not answer: what did.
    found: Found | None = None
    #: HOLD, `judge_held` or `judge_end`: the core was reset since DHCSR was read the last time.
    was_reset: bool = False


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
        ("BASE", "base", found.value("base") == BASE),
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
        instead = _instead(port, found)
        if instead is Found.OTHER_SIZE:
            size = size_kb(dtcmcr)
            wrong.append(f"so its DTCM has {'no known size' if size is None else f'{size} KB'}, but the SDK metadata "
                         f"of the module (without it: a measured E8) says {port.dtcm_kb:g} KB")
        return Result(State.NOT_PROVEN, "; ".join(wrong), dpidr=dpidr, found=instead)
    return Result(State.PROVEN, dhcsr=word, dpidr=dpidr)


def _instead(port: Port, found: ap.Answers) -> Found:
    """What answered when it was not proven to be this core."""
    data = ("cpuid", "dtcmcr", "dhcsr")
    if (found.value("idr") == IDR and ap.word_access(found.value("csw")) and found.value("tar") == CPUID
            and not found.unreadable and data[0] in found.failed
            and all(found.value(name) is None for name in data)):
        return Found.NO_DATA
    if found.unconfirmed or not ap.powered(found.value("power-after")):
        return Found.UNCLEAR
    asked = (("idr", found.value("idr") == IDR), ("cpuid", found.value("cpuid") == M55_CPUID),
             ("dtcmcr", size_kb(found.value("dtcmcr") or 0) == port.dtcm_kb))
    wrong = [name for name, good in asked if not good]
    if not wrong or any(found.value(name) is None or found.silent(name) for name in wrong):
        return Found.UNCLEAR
    return Found.OTHER_SIZE if wrong == ["dtcmcr"] else Found.ANOTHER


def settle(looks: Sequence[Result]) -> Result | None:
    """What the READs before a HOLD say together, each one a session of its own. `None`: look again."""
    last = looks[-1] if looks else None
    if last is not None and last.state is State.PROVEN:
        return last
    if len(looks) < LOOKS:
        return None
    if (all(look.state is State.SILENT_ONCE for look in looks)
            and len({(look.dpidr, look.silence) for look in looks}) == 1):
        return replace(last, state=State.NO_ANSWER, found=Found.SILENT)
    why = next((look.reason for look in reversed(looks) if look.state is State.NOT_PROVEN), None)
    same = last.found if len({(look.dpidr, look.reason, look.found) for look in looks}) == 1 else None
    return Result(State.NOT_PROVEN, why or "the looks at the port do not agree", dpidr=last.dpidr,
                  found=same or Found.UNCLEAR)


def judge_held(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """The first READ after HOLD, or after the write: is this core still held? Everything but `HELD` stops
    a write, also a port that does not answer."""
    look = judge_end(port, stdout, stderr, returncode)
    return replace(look, state=State.NOT_PROVEN, reason=WAS_RESET) if look.was_reset else look


def judge_end(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """The READ after the reset at the end, and after the RELEASE that can follow: `FREE`, `HELD` or
    `NOT_PROVEN`. Unlike in `judge_held`, a reset since the last look is no fault here: `was_reset` tells it,
    and only the first READ after the reset can (`other_core_board`)."""
    look = judge_read(port, stdout, stderr, returncode)
    if look.state is not State.PROVEN:
        return replace(look, state=State.NOT_PROVEN)
    look = replace(look, was_reset=bool(look.dhcsr & RESET_MARK))
    if dhcsr.proves_halt(look.dhcsr):
        return replace(look, state=State.HELD)
    free = not look.dhcsr & (dhcsr.C_HALT | dhcsr.S_HALT)
    return replace(look, state=State.FREE if free else State.NOT_PROVEN, reason=f"DHCSR is {_hex(look.dhcsr)}")


def settle_end(looks: Sequence[Result]) -> Result | None:
    """The READs after the reset when no program is expected on the core, each one a session of its own and
    judged by `judge_end`. Silence counts when three of them agree: `NO_ANSWER`. `None`: look again. After a
    first look, a missing mark of a reset proves nothing: that look can have cleared it."""
    last = looks[-1]
    if last.silence is None:
        return last if len(looks) == 1 or last.was_reset else replace(last, state=State.NOT_PROVEN)
    return settle([replace(look, state=State.SILENT_ONCE) for look in looks])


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
        problem = WAS_RESET
    if problem is None and not all(dhcsr.proves_halt(word) for word in after):
        problem = " and ".join(f"DHCSR is {_hex(word)}" for word in dict.fromkeys(after))
    return replace(_result(found, State.HALT_TAKEN, problem), was_reset=problem == WAS_RESET)


def judge_release(port: Port, stdout: str, stderr: str, returncode: int) -> Result:
    """`FREE` only when the core was held until then, and runs now without debug."""
    found, problem = _written(release_steps(port), stdout, stderr, returncode)
    if problem is None and not dhcsr.proves_halt(found.value("before")):
        problem = f"the core was not held before: DHCSR was {_hex(found.value('before'))}"
    asked = dhcsr.C_DEBUGEN | dhcsr.C_HALT | dhcsr.S_HALT
    if problem is None and found.value("dhcsr") & asked:
        problem = f"DHCSR is {_hex(found.value('dhcsr'))}"
    return _result(found, State.FREE, problem)
