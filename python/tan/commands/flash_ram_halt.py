# SPDX-License-Identifier: Apache-2.0
"""`tan flash --ram`: the core is halted, and proven to be, before the load session starts
(tan-cli#1743).

A program that crashes and restarts all the time makes single halts fail, and the next one can
work. So a read-only session halts the core, reads DHCSR and is tried up to `HALT_TRIES` times.
`exec SetRestartOnClose = 0` keeps the core halted when that session ends: otherwise it runs
again, and the halt of the load session can fail although this one worked. That matters most with
J-Link V9.74, which goes on after a failed halt and would load into a running core. A Commander
script has no condition, so tan cannot stop it there: it can only not start the load.

When the run ends without a load, `let_run` starts the core again."""
from __future__ import annotations

from tan.commands import jlink_runner as jr
from tan.commands.flash_halted_read import HALT_TRIES
from tan.commands.flash_ram_memory import unproven_core
from tan.commands.flash_ram_sessions import RamSessions, Refusal
from tan.commands.flash_read_session import HALT, NO_HALT
from tan.core import dhcsr
from tan.core import jlink_session as js
from tan.core.flow_d_sectors import halt_failed
from tan.core.ram_load_check import reset_fallbacks
from tan.core.ram_run import CODE_FAILED

#: Added to a refusal when tan could not show that the core runs again.
STILL_HALTED = " The program on the board may still be halted, and `tan reset` starts it again."


def _reset(res: js.SessionResult) -> bool:
    return any(any(reset_fallbacks(out.text).values()) for out in res.outputs)


def _only_the_halt_failed(res: js.SessionResult) -> bool:
    """J-Link ended, was attached to the right core, reset nothing, and shows that this core did
    not halt. After anything else the checks before it may no longer hold."""
    return (res.outcome in (js.Outcome.OK, js.Outcome.FAILED) and res.cause is None and res.stopped
            and not _reset(res) and unproven_core(res.facts) is None
            and halt_failed(res.facts.text))


def halt_core(sessions: RamSessions) -> Refusal | None:
    """`None` when the core is halted and stays so, else why nothing may be loaded. Fills
    `ram.haltCheck`; each repeat is in `jlink.sessionRetries`."""
    jlink = sessions.report["jlink"]
    for tries in range(1, HALT_TRIES + 1):
        res = sessions.check_halt()
        words = dhcsr.samples(res.facts.text)
        proven = (res.ok and res.stopped and not _reset(res) and unproven_core(res.facts) is None)
        sessions.report["ram"]["haltCheck"] = {
            "halted": proven, "dhcsr": f"0x{words[-1]:08X}" if words else None, "tries": tries}
        if proven:
            if tries > 1:
                jlink["retriedSessions"] = list(dict.fromkeys(
                    [*jlink.get("retriedSessions", ()), "haltCheck"]))
            return None
        refusal = sessions.probe_refusal(res)
        if refusal is not None:
            return refusal
        if not _only_the_halt_failed(res):
            return _unusable(res)
        if tries < HALT_TRIES:
            jlink.setdefault("sessionRetries", []).append({
                "session": HALT, "exitStatus": None, "reason": NO_HALT,
                "transcript": sessions.runner.transcript_path})
    return Refusal(
        f"nothing was loaded, because the core did not halt in {HALT_TRIES} tries, which happens "
        "when its program crashes and restarts all the time. Run `tan reset`, and run the same "
        "command again right after it.", CODE_FAILED)


def _unusable(res: js.SessionResult) -> Refusal:
    if _reset(res):
        return Refusal("nothing was loaded, because J-Link reset the board on its own while tan "
                       "halted the core. Switch the board off and on and run the command again.",
                       CODE_FAILED)
    said = res.message()
    if said is not None:
        return Refusal("nothing was loaded, because the session that halts the core failed. "
                       f"{said}", CODE_FAILED)
    why = (unproven_core(res.facts) or res.problem or res.outcome.value).rstrip(".")
    return Refusal("nothing was loaded, because tan could not check that the core is halted: "
                   f"{why}. Run `tan reset`, then run the command again.", CODE_FAILED)


def let_run(sessions: RamSessions, refusal: Refusal) -> str:
    """The text of `refusal`, after tan started a core that it may have left halted."""
    if sessions.may_be_halted:
        sessions.release()
    known = not sessions.may_be_halted or "`tan reset`" in refusal.text
    return refusal.text if known else refusal.text + STILL_HALTED


def tell_interrupted(sessions: RamSessions) -> None:
    """tan is ending without an envelope, and starts no session any more."""
    if sessions.may_be_halted:
        jr._tell(STILL_HALTED.strip())
