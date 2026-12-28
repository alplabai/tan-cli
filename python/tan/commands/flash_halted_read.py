# SPDX-License-Identifier: Apache-2.0
"""Reading the board after a write: a second time with the core halted, when it matters
(tan-cli#1712).

The first read does not halt the core, so a healthy program runs on undisturbed. But a core in
lockup can give wrong data then. Measured on the M55-HE of an E1M-AEN803 with J-Link V10.16, DHCSR
0x02190001: 674 words of a full dump were wrong, all read as 0, and three dumps with the core halted
before, between and after it were right. `h` works in lockup and does not reset. So a difference is
only real when a halted read shows it too.

When only the halt failed, tan tries that read again (`jlink_session.Again.NO_HALT`). It writes
nothing."""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_read_session as read_session
from tan.commands import flash_stopped
from tan.commands import flash_write_guard as write_guard
from tan.commands import jlink_runner as jr
from tan.core import dhcsr
from tan.core import flow_d_messages as messages
from tan.core import flow_d_running as running
from tan.core import jlink_session as js
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flow_d_report import readback_script
from tan.core.flow_d_sectors import halt_failed, left_halted, read_while_halted
from tan.core.jlink_read_script import Only

MISMATCH = "flash.readback-mismatch"
Failure = tuple[str, str]
#: `once(halted, out)` reads the board in one session and compares. It fills `out` with `readback`
#: and `readbackSession` for the JSON output, `dhcsr` (every value that was read), `halted`: the
#: session has ended and the core was halted during all of its reads, `haltFailed`: it has ended,
#: and J-Link could not halt the core, and `leftHalted`.
Once = Callable[[bool, dict[str, Any]], Failure | None]
_FACTS = ("dhcsr", "halted", "haltFailed", "leftHalted")


def session_facts(transcript: str, asked: bool, done: bool) -> dict[str, Any]:
    """These facts for `out`. `asked`: the session was to halt the core. `done`: it has ended."""
    halted = asked and done and read_while_halted(transcript)
    return {
        "dhcsr": dhcsr.samples(transcript),
        "halted": halted,
        "haltFailed": asked and done and not halted and halt_failed(transcript),
        "leftHalted": asked and left_halted(transcript)}


def _why_again(failure: Failure | None, out: dict[str, Any]) -> str | None:
    if any(v != dhcsr.NO_ANSWER and v & dhcsr.S_LOCKUP for v in out.get("dhcsr", ())):
        return "lockup"
    if failure is not None and failure[0] == MISMATCH:
        return "difference"
    return "difference" if out.get("readback", {}).get("beside") else None


def _proves_nothing(why: str | None, failure: Failure | None) -> bool:
    """What a core in lockup shows can be wrong, also when it is the new data and a signal leaves no time
    for a second read."""
    return why == "lockup" and (failure is None or failure[0] == MISMATCH)


def _where(readback: dict[str, Any]) -> list[str]:
    """Where a read found other data. Of a short read, only the bytes that arrived can be that."""
    return [
        *fc._other_data_at(readback.get("regions", [])),
        *(d["first"] for d in readback.get("beside", {}).values())]


def _read_halted(
    once: Once, ctx: Any, jlink: dict[str, Any],
) -> list[tuple[Failure | None, dict[str, Any]]]:
    """The result of each try of the halted read, and what it filled. A try whose halt failed is in
    `jlink.sessionRetries` when another one follows."""
    reads: list[tuple[Failure | None, dict[str, Any]]] = []

    def read(_tries: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        reads.append((once(True, out), out))
        return out

    def again(out: dict[str, Any]) -> js.Again | None:
        # Also after a Ctrl-C (`ctx.ctrl_c_in`), unlike the halt check before a write: something is written,
        # and only this read can tell the user what is on the board.
        return None if not out.get("haltFailed") or ctx.stopped_by else js.Again.NO_HALT

    def more(out: dict[str, Any]) -> None:
        ctx.sessions.failed()
        read_session.again(
            jlink, read_session.READ_BACK, read_session.NO_HALT,
            out.get("readbackSession", {}).get("transcriptPath"))

    jr.tried(Only.READS, read, again, more)
    return reads


def read_board(
    once: Once, block: dict[str, Any], ctx: Any, kept: str | None = None,
    jlink: dict[str, Any] | None = None,
) -> Failure | None:
    """`None`, or `(issue code, message)`, like `once`. Fills `block`, and `block["haltedRead"]` when
    there was a second read. `kept`: where the data from before the write is. `jlink`: the block of
    the entry, when `block` is another one. When no read with a halted core can say, and any read
    found other data, the result is always a failure, and `haltedRead.unconfirmed` has the addresses."""
    first: dict[str, Any] = {}
    jlink = block if jlink is None else jlink
    failure = once(False, first)
    why = _why_again(failure, first)
    reads = [(failure, first)]
    if why is not None and not ctx.stopped_by:  # the first J-Link may still run
        flash_stopped.read_again()  # tan must not stop this read (tan-cli#1693)
        reads += _read_halted(once, ctx, jlink)
    sessions = [out.get("dhcsr", []) for _result, out in reads]
    running.look_again(jlink, sessions)
    if len(reads) == 1 and not _proves_nothing(why, failure):
        return _use(first, block, failure)
    result, second = reads[-1]
    where = list(dict.fromkeys(a for _r, out in reads for a in _where(out.get("readback", {}))))
    block["haltedRead"] = {
        "because": why, "tries": len(reads) - 1, "dhcsr": [f"0x{v:08X}" for v in first.get("dhcsr", ())],
        "halted": second.get("halted", False), "haltFailed": second.get("haltFailed", False),
        "firstTranscript": first.get("readbackSession", {}).get("transcriptPath")}
    if second.get("halted") and (result is None or result[0] == MISMATCH):
        if result is None:
            flash_stopped.read_again(answer=True)
        return _use(second, block, result)
    block["haltedRead"].update(unconfirmed=where, leftHalted=second.get("leftHalted", False))
    if not where and result is not None and (
            result[0].startswith("flash.probe-") or messages.STOP_CHIP in (w for _e, w in ctx.stopped_by)):
        return _use(second, block, result)  # the probe or the board is another one
    reason = second.get("readback", {}).get("reason") or "the core was not proven to be halted"
    if where and second.get("haltFailed"):
        reason = read_session.NO_HALT
        message = messages.halt_impossible(
            where, kept, len(reads) - 1,
            jlink.get("coreState") == "locked-up" or running.locked_up(sessions) is not None,
            second["leftHalted"])
    elif where:
        message = messages.difference_unconfirmed(
            where, kept, write_guard.no_proven_end(ctx), second.get("leftHalted", False))
    else:
        message = messages.crashed_unconfirmed(
            any(r is None for r, _out in reads), write_guard.no_proven_end(ctx),
            second.get("leftHalted", False))
    second["readback"] = {"performed": False, "reason": reason, "message": message}
    return _use(second, block, ("flash.readback-failed", message))


def read_regions(
    plan: FlashPlan, good: bool, ctx: Any, writes: list[dict[str, Any]], block: dict[str, Any],
    probe_guard: Any, jlink_exe: str | None, entry_id: str, halted: bool, jlink: dict[str, Any],
) -> Failure | None:
    """One session of `flash_cmd._flow_d_readback`. `good`: J-Link reported a good write. `jlink`:
    where a repeat of the session is counted."""
    def failed(reason: str, text: str | None, code: str = "flash.readback-failed") -> Failure:
        block["readback"] = {
            "performed": False, "reason": reason, **({} if text else {"message": reason})}
        return code, text or reason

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
            why, said = probe_guard.tripped, write_guard.elsewhere(None, ctx, entry_id, jlink, good)
            return failed(said or why, None if said else why, f"flash.probe-{probe_guard.tripped_code}")
        done = write_guard.ended(read, ctx, entry_id, messages.STOP_CHECK if good else messages.STOP_JLINK)
        block["readbackSession"] = fc._save_session_log(
            ctx, entry_id, "readback-halted" if halted else "readback", script, read)
        text = f"{read.stdout}\n{read.stderr}"
        block.update(session_facts(text, halted, done))
        if not done:
            return failed(write_guard.no_end(read, "read-back"), messages.readback_unfinished())
        if said := write_guard.elsewhere(read, ctx, entry_id, jlink, good):
            return failed(said, None)
        if not read.success and not block["halted"]:
            tail = read_session.tail(read)
            if read_session.crashed(read):
                return failed(f"J-Link crashed{messages.times(count := ctx.sessions.crashes())}",
                              messages.new_session_unreadable(False, count))
            if fc.target_unreachable(text):
                return fc._flow_d_readback_unreachable(block, "the session could not read memory")
            return failed(tail or "session failed", "J-Link reported a good write, but the fresh read-back "
                          f"session failed: {read_session.quoted_tail(read) or 'no output'}")
        return fc._readback_verdict(block, regions, dests)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _use(out: dict[str, Any], block: dict[str, Any], failure: Failure | None) -> Failure | None:
    block.update({k: v for k, v in out.items() if k not in _FACTS})
    return failure
