# SPDX-License-Identifier: Apache-2.0
"""One rule for a whole run of `tan flash` (tan-cli#1712): advise a power cycle only when no entry
failed or was not started. Else a part of the board may hold an incomplete program, and another
message of the same run says to keep the board switched on. The texts are made while the later
entries are still to come, so the advice is taken out at the end of the run. Pure."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from tan.core import flow_d_messages as messages
from tan.core.flow_d_running import OR_POWER_CYCLE
from tan.envelope import Issue


def _failed(entry: Mapping[str, Any]) -> bool:
    """A write that failed, but whose data tan then found on the board, is complete."""
    failed_write = (entry.get("jlink") or {}).get("failedWrite") or {}
    return entry["status"] == "failed" and failed_write.get("state") != "matches"


def _not_started(entry: Mapping[str, Any]) -> bool:
    """Only an entry of `messages.not_started`. Another `skipped` one is never written by
    `tan flash`, for example a helper MCU."""
    return entry["status"] == "skipped" and messages.NOT_STARTED in entry["message"]


def may_advise(
    entries: Sequence[Mapping[str, Any]], stopped_by: Sequence[tuple[str, str]],
) -> bool:
    if any(why in (messages.STOP_JLINK, messages.STOP_CHECK) for _entry, why in stopped_by):
        return False  # J-Link may still run
    return not any(_failed(entry) or _not_started(entry) for entry in entries)


def without_advice(text: str) -> str:
    for words in (messages.FLOW_D, messages.RAW):
        text = text.replace(messages.next_step(words), messages.next_step(words, False))
    for start in (messages.POWER_CYCLE, messages.START_RAW):
        text = text.replace(f"; {start}", "")
    for compared in (True, False):
        text = text.replace(
            messages.previous_program_runs(compared),
            messages.previous_program_runs(compared, False))
    return text.replace(OR_POWER_CYCLE, "")


def _in(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _in(v) for key, v in value.items()}
    if isinstance(value, list):
        return [_in(v) for v in value]
    return without_advice(value) if isinstance(value, str) else value


def check(
    entries: list[dict[str, Any]], lines: list[str], issues: list[Issue],
    stopped_by: Sequence[tuple[str, str]],
) -> None:
    """Change the texts of a run in place."""
    if may_advise(entries, stopped_by):
        return
    entries[:] = [_in(entry) for entry in entries]
    lines[:] = [without_advice(line) for line in lines]
    issues[:] = [replace(i, message=without_advice(i.message)) for i in issues]
