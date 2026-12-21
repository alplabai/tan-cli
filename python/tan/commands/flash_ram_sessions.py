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
from tan.core.flash_plan import (
    FLOW_D_METHOD,
    FlashInputs,
    FlashPlan,
    FlashPlanError,
    flow_d_preflight_script,
)
from tan.core.ram_preflight import (
    READ_ONLY_ATTEMPTS,
    core_check_retryable,
    preflight_retryable,
    ram_run_wording,
    retry_read_only,
    wrapper_in_use,
)
from tan.core.ram_run import ap_verdict, attached_core, check_session, core_check, core_check_script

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
    limit: int = READ_ONLY_ATTEMPTS,
) -> list[T]:
    """Run a read-only session up to `limit` times; every attempt's result, in order.
    `failed(result)` is the attempt's `_Outcome` when that attempt failed (its transcript
    is kept), else `None`. A session that passed only after a failure is listed in
    `jlink.retriedSessions`."""
    results = retry_read_only(lambda _n: run(), retryable, sleep=time.sleep, limit=limit)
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
    return results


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


def _text(outcome: Any) -> str:
    return f"{outcome.stdout}\n{outcome.stderr}"


def _wording(ctx: Any, target: Any) -> Any:
    """The RAM-run refusal wording for the selector in use: the CLI's, else the
    manifest's own `jlink_serial` (not the one `--probe-usb-path` resolved to)."""
    serial = target.flash_args.get("jlink_serial") if isinstance(target.flash_args, dict) else None
    return ram_run_wording(
        probe_usb_path=ctx.probe_usb_path, probe_serial=ctx.probe_serial,
        manifest_serial=serial if isinstance(serial, str) else None,
    )


def preflight(
    report: dict[str, Any], ctx: Any, entry_id: str, elf_path: str, flash_args: Any,
    guard: Any, exe: Any, target: Any,
) -> tuple[str | None, dict[str, Any]]:
    """The read-only DPIDR preflight, retried per `preflight_retryable` (tan-cli#1639; under
    the board-farm wrapper its crashes are the wrapper's to retry), and worded for a
    RAM-run and the probe selector in use (tan-cli#1640; the manifest's own
    `jlink_serial`, not the one `--probe-usb-path` resolved to). Returns
    `(refusal or None, facts)`; a refusal after a spawn names its transcript."""
    inputs = FlashInputs(
        artefact=elf_path, flash_args=flash_args, core_id=entry_id, sku=ctx.sku,
        dry_run=False, force_confirm=ctx.force_confirm,
    )
    wording = _wording(ctx, target)
    facts: dict[str, Any] = {}
    wrapped = wrapper_in_use(os.environ)
    spawns: list[Any] = []

    def run() -> tuple[str | None, Any]:
        facts.clear()
        spawned: list[Any] = []
        refusal = fc._flow_d_preflight(
            inputs, ctx.venv_bin, ctx.workspace, probe_guard=guard, facts=facts,
            jlink_exe=exe, wording=wording, outcome_out=spawned,
        )
        spawns.extend(spawned)
        return refusal, (spawned[0] if spawned and refusal is not None else None)

    def retryable(result: tuple[str | None, Any]) -> bool:
        outcome = result[1]
        if outcome is None or (guard is not None and guard.tripped):
            return False
        return preflight_retryable(_text(outcome), outcome.returncode, wrapped=wrapped)

    def script() -> str:
        try:
            prepared = flow_d_preflight_script(inputs, FLOW_D_METHOD)
        except FlashPlanError as err:
            return f"(not rebuilt: {err})\n"
        return prepared[0] if prepared else "(no preflight script)\n"

    refusal, outcome = read_only(
        report, ctx, entry_id, "preflight", script, run, retryable, lambda r: r[1]
    )[-1]
    # JLinkExe spawns the preflight made: 0 when no preflight is armed.
    report["jlink"]["preflightAttempts"] = len(spawns)
    report["jlink"]["crashRetriesBy"] = "wrapper" if wrapped else "tan"
    if refusal is not None and outcome is not None:
        refusal += transcript_note(report, "preflight")
    return refusal, facts


def core_check_attempts(
    report: dict[str, Any], ctx: Any, entry_id: str, argv: tuple[str, ...], pre: list[str],
    guard: Any, exe: Any, session: Callable[..., Any],
) -> list[Any]:
    """The read-only core check, retried only when JLinkExe crashed before naming the HP
    access port (tan-cli#1639); every attempt's outcome, in order. `session` is
    `flash_ram._session`, which records each attempt's reset evidence."""
    script = core_check_script(pre)
    plan = FlashPlan(argv=argv, ok_message="", jlink_script=script)

    def run() -> Any:
        return session(report, "coreCheck", plan, True, ctx.venv_bin, ctx.workspace, guard,
                       jlink_exe=exe)

    def failed(outcome: Any) -> Any:
        return outcome if not outcome.success or check_session(_text(outcome), loadbin=False) else None

    def retryable(outcome: Any) -> bool:
        if guard is not None and guard.tripped:
            return False
        return failed(outcome) is not None and core_check_retryable(_text(outcome), outcome.returncode)

    return read_only(report, ctx, entry_id, "coreCheck", script, run, retryable, failed)


def check_summary(
    checks: list[Any],
) -> tuple[str, dict[str, Any], str | None, str, list[dict[str, Any]]]:
    """`(verdict, evidence, session error or None, transcript, attempts)` of the core
    check: the last attempt decides, except that an HP access port named by ANY attempt
    (a crashed one included) makes it `hp`, which `--assume-he` never overrides.
    `attempts` is every attempt's rc, verdict, access port and session error."""
    rows, attempts = [], []
    for n, outcome in enumerate(checks, 1):
        text = _text(outcome)
        bad = None if outcome.success else (fc._capture_tail(outcome) or "J-Link failed")
        bad = bad or check_session(text, loadbin=False)
        verdict, evidence = ("unreadable", {}) if bad else core_check(text)
        rows.append((verdict, evidence, bad, text))
        attempts.append({"attempt": n, "rc": outcome.returncode, "verdict": verdict,
                         "apAddr": (attached_core(text) or {}).get("apAddr"), "sessionError": bad})
    verdict, evidence, bad, text = rows[-1]
    hp = [r[3] for r in rows if ap_verdict(attached_core(r[3])) == "hp"]
    if hp and verdict not in ("hp", "conflict-hp"):
        # The evidence is the attempt that named the HP port, not a later one.
        verdict, evidence = "hp", core_check(hp[0])[1]
    return verdict, evidence, bad, text, attempts
