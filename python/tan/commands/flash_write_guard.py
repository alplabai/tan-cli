# SPDX-License-Identifier: Apache-2.0
"""The J-Link sessions around an MRAM write (tan-cli#1712), shared by Flow D and `--raw`:
the halt check before it, and the read-back that says what a failed write left behind.

`ctx.open_jlink` names the entries whose J-Link may still run. `_run` starts no entry after
one."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.core import flow_d_messages as messages
from tan.core.dhcsr import HALT_LINES
from tan.core.flash_plan import FlashInputs, FlashPlan
from tan.core.flow_d_halt import Verdict, halt_proof, judge
from tan.core.jlink_crash import crashed, status_text
from tan.core.jlink_ending import reached_end, session_end


def check_id(
    inputs: FlashInputs, ctx: Any, guard: Any, jlink_exe: str | None, facts: dict[str, Any],
) -> str | None:
    """The wrong-board check, which halts nothing. A session that ran into the time limit is
    refused even if it had read the right ID by then."""
    entry_id, spawned = inputs.core_id, []
    refusal = fc._flow_d_preflight(
        inputs, ctx.venv_bin, ctx.workspace, probe_guard=guard, facts=facts, jlink_exe=jlink_exe,
        outcome_out=spawned)
    if not any(outcome.timed_out for outcome in spawned):
        return refusal
    ctx.open_jlink.append(entry_id)
    return messages.halt_refused(
        "the read-only chip ID check ran into tan's time limit", True, entry_id, None)


def check_halt(
    plan: FlashPlan, ctx: Any, guard: Any, jlink_exe: str | None, entry_id: str,
    report: dict[str, Any],
) -> str | None:
    """`None` when the core is proven to halt, else the refusal. One short session on the write's
    own connection, after the wrong-board check: the device of that check can attach to another
    core. It sends no `loadbin`, so tan knows that nothing was written."""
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
    log = fc._save_session_log(ctx, entry_id, "halt-check", script, outcome)
    ended = reached_end(text) and not outcome.timed_out
    block["haltCheck"] = {**halt, "ended": ended, **log}
    if outcome.timed_out:
        why = "the halt check ran into tan's time limit"
    elif not ended and outcome.started and not crashed(outcome.returncode):
        why = "J-Link's output of the halt check has no end"
    elif why is None and not outcome.success:
        why = f"the halt check failed (J-Link exit status {status_text(outcome.returncode)})"
    if why is None:
        return None
    block["haltBeforeWrite"] = {**halt, "written": "nothing"}
    may_run = not session_end(
        outcome.stdout, outcome.stderr, outcome.returncode,
        started=outcome.started, timed_out=outcome.timed_out).ended
    if may_run:
        ctx.open_jlink.append(entry_id)
    tail = "" if outcome.success else f"{fc._capture_tail(outcome) or 'J-Link failed'}; "
    return tail + messages.halt_refused(why, may_run, entry_id, log.get("transcriptPath"))


def judge_write(plan: FlashPlan, outcome: Any) -> Verdict:
    return judge(
        plan.jlink_script or "", outcome.stdout, outcome.stderr, outcome.success,
        returncode=outcome.returncode, started=outcome.started, timed_out=outcome.timed_out,
    )


def explain_failure(
    plan: FlashPlan, outcome: Any, verdict: Verdict, ctx: Any, writes: list[dict[str, Any]],
    report: dict[str, Any], guard: Any, jlink_exe: str | None, entry_id: str,
    words: messages.Wording,
) -> str:
    """What the board holds after a failed write session, and the next step. Reads the written
    ranges in a new, read-only session, unless nothing was written or J-Link may still run."""
    prefix = f"{verdict.problem}. " if verdict.problem else ""
    block = report.setdefault("jlink", {})
    log = block.get("transcriptPath")
    if verdict.facts["written"] == "nothing":
        return prefix + messages.nothing_written(verdict.halt_failed, entry_id, log)
    if verdict.may_run:
        ctx.open_jlink.append(entry_id)
        block["failedWrite"] = {"state": "not-read", "reset": verdict.reset}
        return prefix + messages.still_writing(outcome.timed_out, entry_id, log)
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
        state, text = "unreadable", messages.data_unknown(
            reason, verdict.reset, bool(ctx.open_jlink), entry_id, log)
    block["failedWrite"] = {
        "state": state, "reset": verdict.reset, "regions": regions,
        "transcript": scratch.get("readbackSession", {}).get("transcriptPath"),
    }
    return prefix + text


def not_started(target: Any, ctx: Any) -> list[Any]:
    """The results of `target` and of the slices in its boot package when an earlier entry left a
    J-Link behind."""
    return [
        fc._Entry(
            kind=target.kind, id=name, method=None, status="skipped", rc=-1,
            message=messages.not_started(name, ctx.open_jlink[0]))
        for name in (target.id, *(co.id for co in target.co_slices))
    ]
