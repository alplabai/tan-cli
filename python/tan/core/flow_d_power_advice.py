# SPDX-License-Identifier: Apache-2.0
"""One rule for a whole run of `tan flash` (tan-cli#1712): advise a power cycle only when no entry
failed or was not started. Else a part of the board may hold an incomplete program, and another
message of the same run says to keep the board switched on. The texts are made while the later
entries are still to come, so the advice is taken out at the end of the run. Pure."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from tan.core import flow_d_messages as messages
from tan.core import other_core_messages, watchdog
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
    return text.replace(OR_POWER_CYCLE, "").replace(watchdog.RESTART, "")


def _incomplete(entry: Mapping[str, Any]) -> bool:
    """tan cannot say that this failed entry wrote nothing or everything. `--ram` never writes the MRAM,
    and looks at the records of earlier flashes itself (`flash_watchdog`)."""
    halt = (entry.get("jlink") or {}).get("haltBeforeWrite") or {}
    return _failed(entry) and "ram" not in entry and halt.get("written") != "nothing"


def _without_reset(text: str) -> str:
    """Also without the restart that an entry advises which wrote nothing itself, or because of the other
    Cortex-M55 (tan-cli#1825)."""
    for advice in (other_core_messages.RESET, other_core_messages.NO_DEBUGGER):
        text = text.replace(f" {advice}", "")
    return without_advice(text).replace(watchdog.LEFT_OFF, watchdog.LEFT_OFF_ONLY).replace(
        watchdog.SWITCH_OFF, "Run the same command again.")


def _in(value: Any, change: Callable[[str], str]) -> Any:
    if isinstance(value, dict):
        return {key: _in(v, change) for key, v in value.items()}
    if isinstance(value, list):
        return [_in(v, change) for v in value]
    return change(value) if isinstance(value, str) else value


def check(
    entries: list[dict[str, Any]], lines: list[str], issues: list[Issue],
    stopped_by: Sequence[tuple[str, str]],
) -> None:
    """Change the texts of a run in place."""
    if may_advise(entries, stopped_by):
        return
    runs = any(why in (messages.STOP_JLINK, messages.STOP_CHECK) for _entry, why in stopped_by)
    change = _without_reset if runs or any(_incomplete(e) for e in entries) else without_advice
    entries[:] = [_in(entry, change) for entry in entries]
    lines[:] = [change(line) for line in lines]
    issues[:] = [replace(i, message=change(i.message)) for i in issues]
