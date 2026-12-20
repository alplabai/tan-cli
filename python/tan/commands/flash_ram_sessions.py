# SPDX-License-Identifier: Apache-2.0
"""The read-only J-Link sessions of `tan flash --ram` (the DPIDR preflight and the core
check): bounded retries and a kept transcript for every failed attempt (tan-cli#1639).

Which failure is worth a retry is `tan.core.ram_preflight`'s decision; this module runs
the attempts and writes each failed one to
`<build>/flash-logs/ram_run-<core>-<session>-<UTC>.log`, the directory the load
transcript already uses. `data.entries[].jlink.failedSessions[]` lists them, and a
refusal names the last one. The load session writes ITCM and never comes here."""
from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, TypeVar

from tan.commands import flash_cmd as fc
from tan.core.ram_preflight import retry_read_only

T = TypeVar("T")

#: The `method` prefix of every `--ram` log file (`flash_ram.METHOD`).
_METHOD = "ram_run"


def save_session(ctx: Any, entry_id: str, label: str, script: str, outcome: Any) -> dict[str, Any]:
    """Write one session's transcript; `{"rc", "transcriptPath" | "transcriptError",
    "transcriptTail"}`. Never raises."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", entry_id) or "entry"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    path = os.path.join(ctx.build_root, "flash-logs", f"{_METHOD}-{safe}-{label}-{stamp}.log")
    text = f"{outcome.stdout}\n{outcome.stderr}"
    record: dict[str, Any] = {"rc": outcome.returncode, "transcriptTail": fc.transcript_tail(text)}
    try:
        record["transcriptPath"] = fc._write_transcript(
            path,
            f"# tan flash --ram [{entry_id}] {label} session rc={outcome.returncode}\n"
            f"## script\n{fc._DISABLE_FW_UPDATE}{script}\n"
            f"## stdout\n{outcome.stdout}\n## stderr\n{outcome.stderr}\n",
        )
    except OSError as err:
        record["transcriptPath"] = None
        record["transcriptError"] = str(err)
    return record


def read_only(
    report: dict[str, Any],
    ctx: Any,
    entry_id: str,
    label: str,
    script: str | Callable[[], str],
    run: Callable[[], T],
    retryable: Callable[[T], bool],
    failed: Callable[[T], Any],
) -> T:
    """Run a read-only session up to `READ_ONLY_ATTEMPTS` times. `failed(result)` is the
    attempt's `_Outcome` when that attempt failed (its transcript is kept), else `None`.
    A session that passed only after a failure is listed in `jlink.retriedSessions`."""
    results = retry_read_only(lambda _n: run(), retryable, sleep=time.sleep)
    jlink = report["jlink"]
    for n, result in enumerate(results, 1):
        outcome = failed(result)
        if outcome is None:
            continue
        text = script() if callable(script) else script
        jlink.setdefault("failedSessions", []).append(
            {"session": label, "attempt": n, "attempts": len(results),
             **save_session(ctx, entry_id, label, text, outcome)}
        )
    if len(results) > 1 and failed(results[-1]) is None:
        jlink.setdefault("retriedSessions", []).append(label)
    return results[-1]


def transcript_note(report: dict[str, Any], label: str) -> str:
    """` [<label>: N failed attempt(s) of M, last rc=R; J-Link transcript: PATH]` for a
    refusal message, or "" when no attempt of `label` failed."""
    kept = [s for s in report.get("jlink", {}).get("failedSessions", ()) if s["session"] == label]
    if not kept:
        return ""
    last = kept[-1]
    where = last.get("transcriptPath") or f"not saved ({last.get('transcriptError')})"
    return (
        f" [{label}: {len(kept)} failed attempt(s) of {last['attempts']}, last rc={last['rc']}; "
        f"J-Link transcript: {where}]"
    )


def retried_warning(entry_id: str, report: dict[str, Any]) -> str | None:
    """The `flash.ram-session-retried` text when a read-only session passed only on a
    retry, else `None`."""
    jlink = report.get("jlink") or {}
    retried = jlink.get("retriedSessions") or []
    if not retried:
        return None
    paths = [s.get("transcriptPath") for s in jlink.get("failedSessions", ()) if s["session"] in retried]
    return (
        f"{entry_id}: the read-only {', '.join(retried)} session failed and passed on a retry "
        "(nothing is written in it, so the retry cannot change the board); the failed "
        f"attempts' J-Link transcripts: {', '.join(p or 'not saved' for p in paths)}"
    )
