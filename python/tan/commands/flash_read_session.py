# SPDX-License-Identifier: Apache-2.0
"""A J-Link session of `tan flash` that writes nothing: tan runs it once more when J-Link crashes
(tan-cli#1712). Measured with J-Link V9.74: exit status 139 right after the `S/N:` line of a
read-back, and the write before it was good. When only the halt failed, the halt check and the halted
read run up to `HALT_TRIES` times. A write session is never repeated."""
from __future__ import annotations

import signal
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import jlink_notes
from tan.core import flow_d_messages, jlink_crash, jlink_output
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_ending import session_end, without_starts
from tan.core.jlink_read_script import refuse_others

CHIP_ID, HALT, READ_BACK, BOOT = "chip ID check", "halt check", "read-back", "boot check"
BOOT_LIST = "boot list read"
#: The `reason` of a repeat because the halt failed. A repeat after a crash has none.
#: `tan.core.flash_boot_list.RETRIES` has the others.
NO_HALT = "the core could not be halted"
#: A session that halts the core and writes nothing, in total. A program that locks up right after
#: every reset cannot always be halted (DHCSR changes between 0x03190001 and 0x03110001), but often
#: enough.
HALT_TRIES = 3


def again(
    block: dict[str, Any], session: str, reason: str, transcript: str | None,
    exit_status: str | None = None,
) -> None:
    """`block["sessionRetries"]`: tan runs `session` again, for another reason than a crash."""
    block.setdefault("sessionRetries", []).append({
        "session": session, "exitStatus": exit_status, "reason": reason, "transcript": transcript})


def crashed(outcome: Any) -> bool:
    """J-Link crashed, so it does not run any more."""
    return jlink_crash.crashed(outcome.returncode) and session_end(
        outcome.stdout, outcome.stderr, outcome.returncode,
        started=outcome.started, timed_out=outcome.timed_out,
        ended=getattr(outcome, "ended", None)).ended


def tail(outcome: Any) -> str | None:
    """`flash_cmd._capture_tail` without the count of a wrapper on stderr, which would hide what
    J-Link said."""
    return fc._capture_tail(replace(
        outcome, stdout=without_starts(outcome.stdout), stderr=without_starts(outcome.stderr)))


def once_more(
    run: Callable[[], Any], session: str, script: str, ctx: Any, entry_id: str,
    block: dict[str, Any], guard: Any = None,
) -> Any:
    """The outcome of `run()`, or of a second `run()` when J-Link crashed in the first. Each one
    waits until the probe is stable when the J-Link before it was stopped or crashed.
    `block["sessionRetries"]` has the first. `None` from `run()`: no J-Link was started. Raises
    `ValueError` before the first one when `script` has a command that a read session does not need."""
    refuse_others(script, session)

    def rested() -> Any:
        jlink_notes.rest(guard)  # when the probe does not come back, the session says so itself
        outcome = run()
        _note_signals(outcome, ctx, entry_id)
        if block.get("probeBusy") == session:  # not the warning of another session
            del block["probeBusy"]
        if outcome is not None and jlink_output.read(
                f"{outcome.stdout}\n{outcome.stderr}").probe_busy:
            block["probeBusy"] = session  # the user gets a warning (`flash_sector_guard.notes`)
        return outcome

    outcome = rested()
    if outcome is None or not crashed(outcome) or told_to_end(outcome):
        return outcome
    log = fc._save_session_log(
        ctx, entry_id, f"{session.lower().replace(' ', '-')}-crashed", script, outcome)
    block.setdefault("sessionRetries", []).append({
        "session": session, "exitStatus": jlink_crash.status_text(outcome.returncode),
        "transcript": log.get("transcriptPath")})
    return rested()


def told_to_end(outcome: Any) -> bool:
    """tan got SIGTERM or SIGHUP and has waited for this session all the same (`flash_jlink`)."""
    return any(n != signal.SIGINT for n in getattr(outcome, "signals", ()))


def _note_signals(outcome: Any, ctx: Any, entry_id: str) -> None:
    """The same as after a write: no other entry follows, and after SIGTERM or SIGHUP no session."""
    if signal.SIGINT in getattr(outcome, "signals", ()) and entry_id not in ctx.ctrl_c_in:
        ctx.ctrl_c_in.append(entry_id)
    if told_to_end(outcome):
        ctx.stopped_by.append((entry_id, flow_d_messages.STOP_SIGNAL))


def execute(
    plan: FlashPlan, script: str, session: str, ctx: Any, guard: Any, jlink_exe: str | None,
    entry_id: str, block: dict[str, Any], files: Sequence[str] = (), **kw: Any,
) -> Any:
    """`flash_cmd._execute` for such a session. `files`: what it reads into; a file of the run
    before must not count for the next one."""
    def run() -> Any:
        for path in files:
            Path(path).unlink(missing_ok=True)
        return fc._execute(
            replace(plan, jlink_script=script), True, ctx.venv_bin, ctx.workspace, guard,
            jlink_exe=jlink_exe, **kw)

    return once_more(run, session, script, ctx, entry_id, block, guard)
