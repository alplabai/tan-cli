# SPDX-License-Identifier: Apache-2.0
"""A J-Link session of `tan flash` that writes nothing: tan runs it once more when J-Link crashes
(tan-cli#1712). Measured with J-Link V9.74: exit status 139 right after the `S/N:` line of a
read-back, and the write before it was good. A write session is never repeated."""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.core import jlink_crash
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_ending import session_end

CHIP_ID, HALT, READ_BACK, BOOT = "chip ID check", "halt check", "read-back", "boot check"
#: The `reason` of a repeat in `flash_halted_read`. A repeat after a crash has none.
NO_HALT = "the core could not be halted"


def crashed(outcome: Any) -> bool:
    """J-Link crashed, so it does not run any more."""
    return jlink_crash.crashed(outcome.returncode) and session_end(
        outcome.stdout, outcome.stderr, outcome.returncode,
        started=outcome.started, timed_out=outcome.timed_out).ended


def once_more(
    run: Callable[[], Any], session: str, script: str, ctx: Any, entry_id: str,
    block: dict[str, Any],
) -> Any:
    """The outcome of `run()`, or of a second `run()` when J-Link crashed in the first.
    `block["sessionRetries"]` has the first. `None` from `run()`: no J-Link was started. Raises
    `ValueError` before the first one when `script` writes the flash."""
    if re.search(r"^\s*load(bin|file)\b", script, re.M | re.I):
        raise ValueError(f"the {session} must not write the flash")
    outcome = run()
    if outcome is None or not crashed(outcome):
        return outcome
    log = fc._save_session_log(
        ctx, entry_id, f"{session.lower().replace(' ', '-')}-crashed", script, outcome)
    block.setdefault("sessionRetries", []).append({
        "session": session, "exitStatus": jlink_crash.status_text(outcome.returncode),
        "transcript": log.get("transcriptPath")})
    return run()


def execute(
    plan: FlashPlan, script: str, session: str, ctx: Any, guard: Any, jlink_exe: str | None,
    entry_id: str, block: dict[str, Any], **kw: Any,
) -> Any:
    """`flash_cmd._execute` for such a session."""
    return once_more(
        lambda: fc._execute(
            replace(plan, jlink_script=script), True, ctx.venv_bin, ctx.workspace, guard,
            jlink_exe=jlink_exe, **kw),
        session, script, ctx, entry_id, block)
