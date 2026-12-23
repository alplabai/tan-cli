# SPDX-License-Identifier: Apache-2.0
"""The J-Link sessions around an MRAM write (tan-cli#1712), shared by Flow D and `--raw`:
the halt check before it, and the read-back that says what a failed write left behind."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.core import flow_d_messages as messages
from tan.core.dhcsr import HALT_LINES
from tan.core.flash_plan import FlashPlan
from tan.core.flow_d_halt import Verdict, halt_proof, judge


def check_halt(
    plan: FlashPlan, ctx: Any, guard: Any, jlink_exe: str | None, entry_id: str,
    report: dict[str, Any], facts: dict[str, Any],
) -> str | None:
    """`None` when the core is proven to halt, else the refusal. The armed DPIDR preflight has
    already asked (`facts["halt"]`); otherwise one short session does, on the write's own
    connection. It sends no `loadbin`, so tan knows that nothing was written."""
    if "halt" in facts:
        return None
    block = report.setdefault("jlink", {})
    head = (plan.jlink_script or "").partition("\nconnect\n")[0]
    script = "\n".join([head, "connect", *HALT_LINES, "exit"]) + "\n"
    outcome = fc._execute(
        replace(plan, jlink_script=script), True, ctx.venv_bin, ctx.workspace, guard,
        jlink_exe=jlink_exe, timeout_s=fc._PREFLIGHT_TIMEOUT_S,
    )
    if guard is not None and guard.tripped:
        return guard.tripped
    text = f"{outcome.stdout}\n{outcome.stderr}"
    halt, why = halt_proof(text)
    block["haltCheck"] = {
        **halt, "session": "own", **fc._save_session_log(ctx, entry_id, "halt-check", script, outcome)}
    if why is None:
        return None
    block["haltBeforeWrite"] = {**halt, "written": "nothing"}
    tail = "" if outcome.success else f"{fc._capture_tail(outcome) or 'J-Link failed'}; "
    return tail + messages.halt_refused(why)


def judge_write(plan: FlashPlan, outcome: Any) -> Verdict:
    return judge(
        plan.jlink_script or "", outcome.stdout, outcome.stderr, outcome.success,
        started=outcome.started, timed_out=outcome.timed_out,
    )


def explain_failure(
    plan: FlashPlan, outcome: Any, verdict: Verdict, ctx: Any, writes: list[dict[str, Any]],
    report: dict[str, Any], guard: Any, jlink_exe: str | None, entry_id: str,
    words: messages.Wording,
) -> str:
    """What the board holds after a failed write session, and the next step. Reads the written
    ranges in a new, read-only session, unless nothing was written or J-Link may still run."""
    prefix = f"{verdict.problem}. " if verdict.problem else ""
    if verdict.facts["written"] == "nothing":
        return prefix + messages.nothing_written(verdict.halt_failed)
    block = report.setdefault("jlink", {})
    if outcome.timed_out:
        block["failedWrite"] = {"state": "not-read", "reset": verdict.reset}
        return prefix + messages.still_writing()
    scratch: dict[str, Any] = {}
    try:
        failure = fc._flow_d_readback(
            plan, outcome, ctx, writes, {"jlink": scratch}, guard, jlink_exe, entry_id=entry_id)
    except OSError as err:  # a source file is gone, or no room for the read data
        failure = ("flash.readback-failed", str(err))
        scratch["readback"] = {"reason": str(err)}
    readback = scratch.get("readback", {})
    regions = readback.get("regions", [])
    differ = [r["address"] for r in regions if not r["match"]]
    if failure is None:
        state, text = "matches", messages.data_is_there(verdict.reset, words)
    elif failure[0] == "flash.readback-mismatch":
        equal = [r["address"] for r in regions if r["match"]]
        state, text = "differs", messages.data_differs(differ, equal, verdict.reset, words)
    else:
        reason = readback.get("reason") or failure[1]
        state, text = "unreadable", messages.data_unknown(reason, verdict.reset)
    block["failedWrite"] = {
        "state": state, "reset": verdict.reset, "regions": regions,
        "transcript": scratch.get("readbackSession", {}).get("transcriptPath"),
    }
    return prefix + text
