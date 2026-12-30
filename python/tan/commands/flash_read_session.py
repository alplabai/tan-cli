# SPDX-License-Identifier: Apache-2.0
"""A J-Link session of `tan flash` that writes nothing, and when tan repeats it (tan-cli#1712,
tan-cli#1693). Nothing here repeats a write session.

The rules are those of `jlink_runner` (`jlink_session.next_step`): a session that sends `connect` runs
again only when its output proves that J-Link crashed (3 tries) or hung (2 tries) before it reached the
board, and has ended. Measured with J-Link V9.74: exit status 139 right after the `S/N:` line of a
read-back, and the write before it was good. The chip ID check sends no `connect`, so it cannot reset the
board, and runs again after any crash (`Again.CHIP_ID_CRASHED`).

One exception: a read-back after a write that J-Link reported as good, and that nothing speaks against,
runs once more also when the crash came after J-Link had reached the board (`Again.READ_BACK_CRASHED`).
The program is complete then, so a reset does no harm, and without the read-back the user would have to
write again. After a write that is in doubt there is no exception (`flash_stopped.in_doubt`).

When only the halt failed, the halt check and the halted read run again (`Again.NO_HALT`). All these
numbers are in `jlink_session`, and the loop is `jlink_runner.tried`."""
from __future__ import annotations

import signal
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped, jlink_notes
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Judged, judge
from tan.core import flow_d_messages, jlink_crash, jlink_output
from tan.core import jlink_session as js
from tan.core import jlink_stop_messages as stops
from tan.core.core_proof import only_this_failed
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_ending import session_end, without_starts
from tan.core.jlink_read_script import NotAllowed, Only, refuse_others

CHIP_ID, HALT, READ_BACK, BOOT = "chip ID check", "halt check", "read-back", "boot check"
BOOT_LIST = "boot list read"
#: The `reason` of a repeat because the halt failed. A repeat after a crash has none.
#: `tan.core.flash_boot_list.RETRIES` has the others.
NO_HALT = "the core could not be halted"
HUNG = "J-Link hung before it reached the board"


def again(block: dict[str, Any], session: str, reason: str, transcript: str | None) -> None:
    """`block["sessionRetries"]`: tan runs `session` again, for another reason than a crash."""
    block.setdefault("sessionRetries", []).append({
        "session": session, "exitStatus": None, "reason": reason, "transcript": transcript})


def crashed(outcome: Any) -> bool:
    """J-Link crashed, so it does not run any more."""
    return jlink_crash.crashed(outcome.returncode) and session_end(
        outcome.stdout, outcome.stderr, outcome.returncode,
        started=outcome.started, timed_out=outcome.timed_out,
        ended=getattr(outcome, "ended", None)).ended


def tail(outcome: Any) -> str | None:
    """`flash_cmd._capture_tail` without the count of a wrapper on stderr, which would hide what
    J-Link said. When J-Link did not start: only the first line, as in `jlink_stop_messages`."""
    said = fc._capture_tail(replace(
        outcome, stdout=without_starts(outcome.stdout), stderr=without_starts(outcome.stderr)))
    return said and (jlink_output.read(f"{outcome.stdout}\n{outcome.stderr}").foreign_line or said)


def quoted_tail(outcome: Any) -> str | None:
    """`tail` for a message: the line of a wrapper is marked as one that tan has not checked."""
    if why := refused(outcome):
        return why
    line = jlink_output.read(f"{outcome.stdout}\n{outcome.stderr}").foreign_line
    said = tail(outcome)
    return stops.quoted(said) if said and line else said


def _repeats(session: str, outcome: Any, found: Judged, tries: int) -> bool:
    """Whether `session` runs again after its try number `tries`."""
    if found.identity is not None or not found.ended or told_to_end(outcome):
        return False
    if session == CHIP_ID:  # it sends no `connect`, so it cannot reset the board
        return (crashed(outcome) and tries < js.most(js.Again.CHIP_ID_CRASHED)
                and not flash_stopped.in_doubt())
    facts = jlink_output.read(f"{outcome.stdout}\n{outcome.stderr}")
    if js.next_step(
            js.Kind.READ, found.outcome, tries, connects=True,
            reset_seen=facts.reset_fallback is not None) is js.Step.RETRY:
        return True
    return (session == READ_BACK and flash_stopped.wrote_well() and crashed(outcome)
            and tries < js.most(js.Again.READ_BACK_CRASHED))


def repeated(
    run: Callable[[], Any], session: str, script: str, ctx: Any, entry_id: str,
    block: dict[str, Any], guard: Any = None, expected: str | None = None, only: Only = Only.READS,
) -> Any:
    """The outcome of `run()`, or of the last `run()` when J-Link crashed in the ones before
    (`_repeats`). Each one waits until the probe is stable when the J-Link before it was stopped or
    crashed. `ctx.sessions` has all of them, and `block["sessionRetries"]` those before the last.
    `None` from `run()`: no J-Link was started. `expected`: the chip ID, when `block` does not have the
    result of the chip ID check yet. Raises `NotAllowed` before the first one when `script` has a command
    that `only` does not need (`or_not_started`)."""
    refuse_others(script, session, only)
    # `block` can be the empty one of a read after a failed write.
    checked = next((b for b in (block, getattr(guard, "block", None) or {}) if "idCheck" in b), {})
    if guard is not None:
        guard.before = session

    def once(tries: int) -> tuple[Any, Judged | None, int]:
        outcome = rested()
        if outcome is None or (guard is not None and guard.tripped):  # no J-Link was started
            return outcome, None, tries
        # The list of the probes in `run` knows the probe, and so the chip ID of this run.
        found = judge(outcome, expected or ctx.sessions.chip(checked))
        ctx.sessions.add(
            session, js.Kind.IDENTIFY if session == CHIP_ID else js.Kind.READ, outcome, found,
            getattr(outcome, "script", None) or script, ctx.build_root)
        return outcome, found, tries

    def crashed_or_hung(last: tuple[Any, Judged | None, int]) -> js.Again | None:
        outcome, found, tries = last
        return js.Again.CRASHED_OR_HUNG if found is not None and _repeats(
            session, outcome, found, tries) else None

    def more(last: tuple[Any, Judged | None, int]) -> None:
        outcome, found, _tries = last
        _runs_again(session, script, outcome, found.outcome in js._HANGS, ctx, entry_id, block)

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

    return jr.tried(only, once, crashed_or_hung, more)[0]


def or_not_started(run: Callable[[], Any], session: str, script: str, ctx: Any) -> Any:
    """`run()`, a call of `repeated`. When tan itself refuses `script`, this is a J-Link that did not start,
    with the reason: it says nothing about the board, and after a write it proves nothing. An exception
    would end tan here without the state of the board."""
    try:
        return run()
    except NotAllowed as err:
        outcome = fc._Outcome(
            success=False, stderr=f"{stops.TAN_ERROR}: {err}", captured=True, started=False)
        ctx.sessions.add(session, js.Kind.READ, outcome, judge(outcome), script, ctx.build_root)
        return outcome


def refused(outcome: Any) -> str | None:
    """Why tan itself did not start this session (`or_not_started`, `jlink_process.only`)."""
    said = "" if outcome.started else outcome.stderr
    return stops.TAN_ERROR + said.partition(stops.TAN_ERROR)[2] if stops.TAN_ERROR in said else None


def _runs_again(
    session: str, script: str, outcome: Any, hung: bool, ctx: Any, entry_id: str,
    block: dict[str, Any],
) -> None:
    """The row in `block["sessionRetries"]`, the transcript and the line on standard error."""
    log = fc._save_session_log(
        ctx, entry_id, f"{session.lower().replace(' ', '-')}-{'hung' if hung else 'crashed'}",
        script, outcome).get("transcriptPath")
    if hung:
        again(block, session, HUNG, log)
        flash_stopped.say(f"{HUNG}, in the {session}. tan runs it again.")
        return
    status = jlink_crash.status_text(outcome.returncode)
    block.setdefault("sessionRetries", []).append({
        "session": session, "exitStatus": status, "transcript": log})
    flash_stopped.say(f"J-Link crashed in the {session} (exit status {status}). tan runs it again.")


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
    entry_id: str, block: dict[str, Any], files: Sequence[str] = (),
    timeout_s: float = js.time_limit_s(js.Kind.READ),
) -> Any:
    """`flash_cmd._execute` for such a session. `files`: what it reads into; a file of the run
    before must not count for the next one. A halt check whose last read failed, the one for the proof
    of the core, is a success (tan-cli#1756): the caller judges the halt and the files itself."""
    def run() -> Any:
        for path in files:
            Path(path).unlink(missing_ok=True)
        out = fc._execute(
            replace(plan, jlink_script=script), True, ctx.venv_bin, ctx.workspace, guard,
            # A read-back can read all of the MRAM, at a low speed.
            jlink_exe=jlink_exe, timeout_s=None if session == READ_BACK else timeout_s)
        return replace(out, success=True) if session == HALT and only_this_failed(out) else out

    return or_not_started(
        lambda: repeated(run, session, script, ctx, entry_id, block, guard), session, script, ctx)
