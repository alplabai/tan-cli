# SPDX-License-Identifier: Apache-2.0
"""`tan flash --ram`: the core is halted, and proven to be, before the load session starts
(tan-cli#1743).

A program that crashes and restarts all the time makes single halts fail, and the next one can
work. So a read-only session halts the core, reads DHCSR and is tried up to `HALT_TRIES` times
(`jlink_session.Again.NO_HALT`).
`exec SetRestartOnClose = 0` keeps the core halted when that session ends: otherwise it runs
again, and the halt of the load session can fail although this one worked. That matters most with
J-Link V9.74, which goes on after a failed halt and would load into a running core. A Commander
script has no condition, so tan cannot stop it there: it can only not start the load.

The same session reads the size of the DTCM behind the halt, and nothing is loaded into a core with
the size of the other one (`core_proof`, tan-cli#1756).

When the run ends without a load, `let_run` starts the core again."""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from tan.commands import jlink_runner as jr
from tan.commands.flash_ram_sessions import (
    CHECKED, HP_CORE, OTHER_BOARD, OTHER_CORE, RamSessions, Refusal, judged,
)
from tan.commands.flash_read_session import HALT, NO_HALT
from tan.commands.flash_watchdog import earlier_flash
from tan.commands.jlink_process import _Signals
from tan.core import core_proof, dhcsr, ram_cache
from tan.core import jlink_session as js
from tan.core.flow_d_sectors import halt_failed
from tan.core.jlink_read_script import Only
from tan.core.open_flash_question import ALLOW_FLAG
from tan.core.ram_load_check import PREVIOUS_HALTED, RESET_RESTORES, reset_fallbacks, reset_words
from tan.core.ram_run import CODE_CORE_MISMATCH, CODE_FAILED

HALT_TRIES = js.most(js.Again.NO_HALT)
#: Added to a refusal when tan could not show that the core runs again.
STILL_HALTED = " The program on {} may still be halted, and `tan reset` starts it again."
#: The advice in these texts that is wrong while an earlier flash of the board may be incomplete, and
#: what stays: a restart can then leave the board unable to start. They are used in this order.
#: `test_no_restart_advice` finds a text of tan that is missing here. To unplug the probe is here as a
#: caution, as in `tan flash` (`flow_d_messages._MAY_BE_INCOMPLETE`): nobody has measured that it does harm.
_RESTARTS = (
    ("so run `tan reset` again", f"so run `tan reset {ALLOW_FLAG}` again"),  # it is held in reset
    (RESET_RESTORES, ""), (", and `tan reset` starts it again", ""),
    (" Switch that board off and on to start it again.", ""),
    ("Run `tan reset`, then run", "Run"), (ram_cache.RESET_ADVICE, "Try again"),
    (". Run `tan reset`, then retry", ""),
    (" Run `tan reset`, which starts both cores from the flash memory again, before you run anything else.", ""),
    ("then run `tan reset` and ", "then "),
    (", restart the board and try again", ", then try again"), ("restart the board and ", ""),
    (", or pulse nRESET with `tan reset --probe-usb-path <bus-port>`", ""),
    (" If it cannot connect, run `tan reset`; it restarts Linux too.", ""), (", reset the board", ""),
    (", or switch the board off and on", ""),
    ("Unplug the probe, plug it in and run the command again.", "Run the command again."),
    ("; only if the result is the same, unplug the probe and plug it in", ""),
    (", or unplug it and plug it in", ""),
    # a load into the RAM can restart the chip, too (tan-cli#1731)
    (" or, on an Ensemble E8, run a program that is known to be good with `tan flash --ram`. Both destroy the "
     "state that you want to see.", ". That destroys the state that you want to see."))
#: Measured with a crashing program: it runs on after these halts (E1M-AEN803, 6 of 6).
NEVER_HALTED = f"the core did not halt in {HALT_TRIES} tries"


def _reset(res: js.SessionResult) -> bool:
    return any(any(reset_fallbacks(out.text).values()) for out in res.outputs)


def _only_the_halt_failed(sessions: RamSessions, res: js.SessionResult) -> bool:
    """J-Link ended, was attached to the right core, reset nothing, and shows that this core did
    not halt. After anything else the checks before it may no longer hold."""
    return (res.outcome in (js.Outcome.OK, js.Outcome.FAILED) and res.cause is None and res.stopped
            and not _reset(res) and sessions.unproven(res) is None
            and halt_failed(res.facts.text))


@dataclass(frozen=True)
class _Try:
    """One try of `halt_core`."""

    res: js.SessionResult
    tries: int
    proven: bool
    core: dict[str, Any]
    refusal: Refusal | None
    #: only the halt failed
    no_halt: bool


def halt_core(sessions: RamSessions) -> Refusal | None:
    """`None` when the core is halted and stays so, else why nothing may be loaded. Fills
    `ram.haltCheck`; each repeat is in `jlink.sessionRetries`."""
    def once(tries: int) -> _Try:
        res = sessions.check_halt()
        words = dhcsr.samples(res.facts.text)
        proven = (res.ok and res.stopped and not sessions.astray and not _reset(res)
                  and sessions.unproven(res) is None)
        sessions.report["ram"]["haltCheck"] = {
            "halted": proven, "dhcsr": f"0x{words[-1]:08X}" if words else None, "tries": tries,
            "coreProof": (core := core_proof.proof(
                judged(res.outputs[-1]).stdout if proven else "", "m55_he", sessions.dtcm_kb))}
        refusal = None if proven else sessions.probe_refusal(res)
        return _Try(res, tries, proven, core, refusal, no_halt=not proven and refusal is None and not (
            sessions.astray) and _only_the_halt_failed(sessions, res))

    def more(_last: _Try) -> None:
        sessions.report["jlink"].setdefault("sessionRetries", []).append({
            "session": HALT, "exitStatus": None, "reason": NO_HALT,
            "transcript": sessions.runner.transcript_path})

    last = jr.tried(Only.HALTS, once, lambda one: js.Again.NO_HALT if one.no_halt else None, more)
    if last.proven:
        if last.tries > 1:
            sessions.retried("haltCheck")
        return _other_core(core_proof.other_core(last.core, sessions.dtcm_kb))
    if last.refusal is not None:
        return last.refusal
    if not last.no_halt:
        return _unusable(sessions, last.res)
    return Refusal(
        f"nothing was loaded, because {NEVER_HALTED}, which happens "
        "when its program crashes and restarts all the time. Write a working program to the board "
        "with `tan flash`, then run this command again.", CODE_FAILED)


def _other_core(why: str | None) -> Refusal | None:
    """Also with `--assume-he`: the size of the DTCM is evidence, and not a missing one."""
    return None if why is None else Refusal(
        f"nothing was loaded, because {why}. Check that the project is for the connected module; if "
        "it is, tan cannot use `--ram` on it, so build the program for the flash memory and write it "
        "with `tan flash`.", CODE_CORE_MISMATCH)


def _unusable(sessions: RamSessions, res: js.SessionResult) -> Refusal:
    if _reset(res):
        did, told = reset_words(reset_fallbacks("\n".join(out.text for out in res.outputs)))
        return Refusal(f"nothing was loaded, because J-Link {did} the board while it connected to "
                       f"halt the core. {told} Run the command again.", CODE_FAILED)
    said = res.message()
    if said is not None:
        return Refusal("nothing was loaded, because the session that halts the core failed. "
                       f"{said}", CODE_FAILED)
    other = sessions.astray and "J-Link did not name the core that tan checked"
    why = (sessions.unproven(res) or other or res.problem or "").rstrip(".")
    if not res.stopped:
        return Refusal("nothing was loaded, because tan could not check that the core stays halted"
                       f"{why and f': {why}'}. {js.MAY_STILL_RUN} Then run the command again.",
                       CODE_FAILED)
    return Refusal("nothing was loaded, because tan could not check that the core stays halted: "
                   f"{why or res.outcome.value}. Run `tan reset`, then run the command again.",
                   CODE_FAILED)


def _still_halted(sessions: RamSessions, said: str = "") -> str:
    """What may still be halted. The state of the load session can be in `said` already, with the
    advice to reset; it is about the last one in `halted`."""
    places = sessions.halted[:-1] if PREVIOUS_HALTED in said else sessions.halted
    return "".join({
        CHECKED: STILL_HALTED.format(
            "the core that tan checked" if sessions.astray else "the board"),
        HP_CORE: STILL_HALTED.format("the M55-HP core"),
        OTHER_CORE: STILL_HALTED.format("the core that J-Link attached to"),
        OTHER_BOARD: " The program on the other board may still be halted. Switch that board off "
                     "and on to start it again.",
    }[place] for place in places)


def let_run(sessions: RamSessions, refusal: Refusal) -> str:
    """The text of `refusal`, after tan started a core that it may have left halted."""
    sessions.release()
    more = _still_halted(sessions, refusal.text)
    if not more and NEVER_HALTED in refusal.text:
        more = " The program on the board runs on."
    if not more and refusal.tell_released:
        more = " The core is no longer halted."
    return _without_restart(
        sessions, refusal.text + ("." if more and not refusal.text.endswith(".") else "") + more)


def _without_restart(sessions: RamSessions, text: str) -> str:
    return without_restart(sessions.runner.guard, text)


def told(sessions: RamSessions | None, text: str) -> str:
    """Every message of a run goes through this. `None`: no J-Link session was possible yet."""
    return text if sessions is None else _without_restart(sessions, text)


def echoed(echo: dict[str, Any] | None) -> Any:
    """The probe of a run that has ended, from the `probe` of its entry, for `without_restart`."""
    echo = echo or {}
    return SimpleNamespace(serial_seen=echo.get("serial"), selection=SimpleNamespace(
        serial=None, usb_path=echo.get("usbPath")))


def without_restart(probe: Any, text: str) -> str:
    """`text` without the advice of `_RESTARTS`, and with the reason, when an earlier flash of the board
    is open or tan cannot read its record. `probe`: the probe guard of the run. A text that went through
    this once does not change any more."""
    plain = text
    for advice, instead in _RESTARTS:
        plain = plain.replace(advice, instead)
    if plain == text or not (earlier := earlier_flash(probe)):
        return text
    if earlier in plain:
        return plain
    return plain + ("" if plain.endswith(".") else ".") + earlier


@contextlib.contextmanager
def state_told(sessions: RamSessions) -> Iterator[None]:
    """When a signal ends tan in here, also between two sessions, tan starts no session any more
    and has no envelope: it says on standard error what may still be halted."""
    with _Signals() as signals:
        signals.ready()
        try:
            yield
        except BaseException:
            if sessions.halted:
                jr._tell(_without_restart(sessions, _still_halted(sessions)).strip())
            raise
