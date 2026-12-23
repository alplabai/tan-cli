# SPDX-License-Identifier: Apache-2.0
"""Reading the board after a write: a second time with the core halted, when it matters
(tan-cli#1712).

The first read does not halt the core, so a healthy program runs on undisturbed. But a core in
lockup can give wrong data then. Measured on the M55-HE of an E1M-AEN803 with J-Link V10.16, DHCSR
0x02190001: 674 words of a full dump were wrong, all read as 0, and three dumps with the core halted
before, between and after it were right. `h` works in lockup and does not reset. So a difference is
only real when a halted read shows it too."""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_read_session as read_session
from tan.commands import flash_write_guard as write_guard
from tan.core import dhcsr
from tan.core import flow_d_messages as messages
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flow_d_report import readback_script
from tan.core.flow_d_sectors import left_halted, read_while_halted

MISMATCH = "flash.readback-mismatch"
Failure = tuple[str, str]
#: `once(halted, out)` reads the board in one session and compares. It fills `out` with `readback`
#: and `readbackSession` for the JSON output, `dhcsr` (every value that was read), `halted`: the
#: session has ended and the core was halted during all of its reads, and `leftHalted`.
Once = Callable[[bool, dict[str, Any]], Failure | None]
_FACTS = ("dhcsr", "halted", "leftHalted")


def session_facts(transcript: str, asked: bool, done: bool) -> dict[str, Any]:
    """These facts for `out`. `asked`: the session was to halt the core. `done`: it has ended."""
    return {
        "dhcsr": dhcsr.samples(transcript),
        "halted": asked and done and read_while_halted(transcript),
        "leftHalted": asked and left_halted(transcript)}


def _why_again(failure: Failure | None, out: dict[str, Any]) -> str | None:
    if any(v != dhcsr.NO_ANSWER and v & dhcsr.S_LOCKUP for v in out.get("dhcsr", ())):
        return "lockup"
    if failure is not None:
        return "difference" if failure[0] == MISMATCH else None
    return "difference" if out.get("readback", {}).get("beside") else None


def _where(readback: dict[str, Any]) -> list[str]:
    """Where the first read found other data."""
    return [
        *(r["address"] for r in readback.get("regions", ()) if not r["match"]),
        *(d["first"] for d in readback.get("beside", {}).values())]


def read_board(
    once: Once, block: dict[str, Any], ctx: Any, kept: str | None = None,
) -> Failure | None:
    """`None`, or `(issue code, message)`, like `once`. Fills `block`, and `block["haltedRead"]` when
    there was a second read. `kept`: where the data from before the write is. When the first read
    found other data and the second one cannot say, the result is always a failure, and
    `haltedRead.unconfirmed` has the addresses."""
    first: dict[str, Any] = {}
    failure = once(False, first)
    why = _why_again(failure, first)
    if why is None or ctx.stopped_by:  # also when the first J-Link may still run
        return _use(first, block, failure)
    second: dict[str, Any] = {}
    result = once(True, second)
    block["haltedRead"] = {
        "because": why, "halted": second.get("halted", False),
        "dhcsr": [f"0x{v:08X}" for v in first.get("dhcsr", ())],
        "firstTranscript": first.get("readbackSession", {}).get("transcriptPath")}
    if second.get("halted") and (result is None or result[0] == MISMATCH):
        return _use(second, block, result)
    where = _where(first.get("readback", {}))
    block["haltedRead"].update(unconfirmed=where, leftHalted=second.get("leftHalted", False))
    if not where and result is not None and result[0].startswith("flash.probe-"):
        return _use(second, block, result)  # the probe is another one
    reason = second.get("readback", {}).get("reason") or "the core was not proven to be halted"
    message = messages.difference_unconfirmed(
        where, kept, bool(ctx.stopped_by), second.get("leftHalted", False))
    second["readback"] = {"performed": False, "reason": reason, "message": message}
    return _use(second, block, ("flash.readback-failed", message))


def read_regions(
    plan: FlashPlan, good: bool, ctx: Any, writes: list[dict[str, Any]], block: dict[str, Any],
    probe_guard: Any, jlink_exe: str | None, entry_id: str, halted: bool, jlink: dict[str, Any],
) -> Failure | None:
    """One session of `flash_cmd._flow_d_readback`. `good`: J-Link reported a good write. `jlink`:
    where a repeat of the session is counted."""
    def failed(reason: str, text: str, code: str = "flash.readback-failed") -> Failure:
        block["readback"] = {"performed": False, "reason": reason}
        return code, text

    regions = [
        (w["address"], w["size"], w["path"], w.get("sha256")) for w in writes if w.get("size")]
    if not regions or plan.jlink_script is None:
        return failed("no readable written region", "no written region to read back")
    tmp = tempfile.mkdtemp(prefix="tan-readback-")
    try:
        dests = [os.path.join(tmp, f"region{i}.bin") for i in range(len(regions))]
        try:
            script = readback_script(
                plan.jlink_script, [(a, n, d) for (a, n, _p, _h), d in zip(regions, dests)], halted)
        except (ValueError, FlashPlanError) as err:
            return failed(str(err), f"could not build the read-back session: {err}")
        read = read_session.execute(
            plan, script, read_session.READ_BACK, ctx, probe_guard, jlink_exe, entry_id, jlink)
        if probe_guard is not None and probe_guard.tripped:
            return failed(
                probe_guard.tripped, probe_guard.tripped, f"flash.probe-{probe_guard.tripped_code}")
        done = write_guard.ended(
            read, ctx, entry_id, messages.STOP_CHECK if good else messages.STOP_JLINK)
        block["readbackSession"] = fc._save_session_log(
            ctx, entry_id, "readback-halted" if halted else "readback", script, read)
        text = f"{read.stdout}\n{read.stderr}"
        block.update(session_facts(text, halted, done))
        if not done:
            return failed(write_guard.no_end(read, "read-back"), messages.readback_unfinished())
        if not read.success and not block["halted"]:
            tail = fc._capture_tail(read)
            if read_session.crashed(read):
                return failed("J-Link crashed two times",
                              messages.new_session_unreadable(False, True))
            if fc.target_unreachable(text):
                return fc._flow_d_readback_unreachable(block, "the session could not read memory")
            return failed(
                tail or "session failed", "J-Link reported a good write, but the fresh read-back "
                f"session failed: {tail or 'no output'}")
        return fc._readback_verdict(block, regions, dests)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _use(out: dict[str, Any], block: dict[str, Any], failure: Failure | None) -> Failure | None:
    block.update({k: v for k, v in out.items() if k not in _FACTS})
    return failure
