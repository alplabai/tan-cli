# SPDX-License-Identifier: Apache-2.0
"""The list of the J-Link probes that `tan flash` reads before each J-Link session (tan-cli#1312,
tan-cli#1693): is the selected probe there, and would J-Link open only that one?

The session only asks J-Link for its probes, so it has the rules of `jlink_runner` for such a session:
its time limit, its number of tries, and the same look at the USB devices before and after it. Another
probe may come or go meanwhile. After a write of this run that is not proven good, tan never stops this
J-Link either, and starts another one only when it has provably ended (`flash_jlink`)."""
from __future__ import annotations

import contextlib
import signal
import threading
from collections.abc import Iterator, Sequence
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_jlink, flash_stopped
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Judged, judge
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core.jlink_crash import status_text
from tan.core.jlink_output import read
from tan.core.jlink_probe import CODE_VERIFY_FAILED, parse_show_emu_list, verify_listing

#: After this time, tan says what it waits for. A good list took at most 3.6 s in 400 trials.
SAYS_AFTER_S = 10.0
NOT_STARTED = "The J-Link session that needs this list was not started."
#: The code of a refusal, its text, and how J-Link was kept from the other probes.
Verdict = tuple[str | None, str | None, str | None]


def check(guard: Any, argv0: str, exe: str, workspace: str | None) -> Verdict:
    """`guard`: a `flash_cmd._ProbeGuard`. With all its tries."""
    name, tries = f"{js.CHECK_BEFORE}{guard.before}", 0
    while True:
        tries += 1
        verdict, found, outcome = _once(guard, name, argv0, exe, workspace)
        told = outcome is not None and _told_to_end(guard, outcome)
        if told and found.ended:
            return CODE_VERIFY_FAILED, f"{messages.TOLD_TO_END}. {NOT_STARTED}", None
        if verdict[0] is None:
            return verdict
        step = js.next_step(js.Kind.IDENTIFY, found.outcome, tries, stopped=found.ended)
        if step is not js.Step.RETRY:
            if outcome is not None and (outcome.timed_out or not found.ended) and guard.ctx is not None:
                guard.ctx.stopped_by.append((guard.entry_id, messages.STOP_JLINK))
            return verdict
        _note_retry(guard, name, found, outcome)
        jr._sleep(js.RETRY_DELAY_S)
        if outcome is not None and outcome.timed_out:  # tan stopped it, so the probe can restart
            jr.wait_until_stable(guard, js.RETRY_DELAY_S)


def _once(
    guard: Any, name: str, argv0: str, exe: str, workspace: str | None,
) -> tuple[Verdict, Judged, Any]:
    """One try: the verdict, how it ended, and J-Link's outcome, `None` when it was not started."""
    if (change := jr._usb_change(guard)) is not None:
        return _usb(guard, name, change)
    limit_s = js.time_limit_s(js.Kind.IDENTIFY)
    with _says_after(f"tan waits for J-Link, which lists the probes. A try takes at most {limit_s:.0f} s."):
        outcome = flash_jlink.run(
            [argv0, "-NoGui", "1", "-CommanderScript"], jr.LISTING, limit_s, exe, guard, workspace,
            listing=True)
    found = _judge(guard, outcome)
    text = f"{outcome.stdout}\n{outcome.stderr}"
    if found.outcome is js.Outcome.OK and (change := jr._usb_change(guard)) is not None:
        found = Judged(change.outcome, js.cause_of(change.outcome), None, found.ended)
        _add(guard, name, outcome, found)
        return _usb_words(change), found, outcome
    if found.outcome is not js.Outcome.OK or not found.ended:
        _add(guard, name, outcome, found)
        return (CODE_VERIFY_FAILED, _why(guard, name, exe, outcome, found), None), found, outcome
    chosen = guard.selection
    code, said, isolation = verify_listing(chosen.serial, chosen.usb_path, chosen.candidates, text)
    if code is None:  # without a selected serial, there is exactly one emulator
        guard.serial_seen = chosen.serial or parse_show_emu_list(text)[0]
    else:
        found = _another_probe(code, bool(guard.serial_seen), parse_show_emu_list(text))
    _add(guard, name, outcome, found)
    return (code, fc._usb_path_hint(code, said, guard, exe), isolation), found, outcome


def _judge(guard: Any, outcome: Any) -> Judged:
    found = judge(outcome, listing=True, on_usb=bool(guard.snapshot))
    if found.outcome is js.Outcome.PROBE_LOST and (change := jr._usb_change(guard)) is None:
        # J-Link does not find it, but it is there.
        return Judged(js.Outcome.FAILED, None, None, found.ended)
    return found


def _another_probe(code: str, seen: bool, serials: list[str]) -> Judged:
    """A complete list that does not show the selected probe alone. No other try changes that."""
    found = js.Outcome.SEVERAL_PROBES if code == fc.CODE_AMBIGUOUS else (
        js.Outcome.PROBE_CHANGED if serials else js.Outcome.FAILED if seen else js.Outcome.NO_PROBE)
    return Judged(found, js.cause_of(found), None, True)


def _usb_words(change: Any) -> Verdict:
    said = change.words or js.SENTENCES[js.cause_of(change.outcome)]
    return change.code, f"{said} {NOT_STARTED}", None


def _usb(guard: Any, name: str, change: Any) -> tuple[Verdict, Judged, None]:
    found = Judged(change.outcome, js.cause_of(change.outcome), None, True)
    if guard.ctx is not None:
        guard.ctx.sessions.look(name, js.Kind.IDENTIFY, found.outcome, found.cause)
    return _usb_words(change), found, None


def _add(guard: Any, name: str, outcome: Any, found: Judged) -> None:
    if guard.ctx is not None:
        guard.ctx.sessions.add(
            name, js.Kind.IDENTIFY, outcome, found, jr.LISTING, guard.ctx.build_root)


def _why(guard: Any, name: str, exe: str, outcome: Any, found: Judged) -> str:
    """The cause and the next step."""
    if not found.ended:
        return ("J-Link did not finish the list of the probes and may still be running, so tan started "
                f"no other J-Link. Wait until {messages.NO_JLINK_RUNS}, then run the same command again.")
    tail = fc._capture_tail(outcome) or f"J-Link failed ({js.exit_text(outcome.returncode)})"
    facts = read(f"{outcome.stdout}\n{outcome.stderr}")
    rows = [] if guard.ctx is None else [a for a in guard.ctx.sessions.attempts if a.session == name]
    result = js.SessionResult(
        js.Kind.IDENTIFY, found.outcome, found.cause, tuple(rows[-rows[-1].attempt:] if rows else ()),
        None, seen=(facts,), returncode=outcome.returncode, problem=tail, refused=True,
        stopped=getattr(outcome, "stopped", True), certain=getattr(outcome, "certain", True),
        limit_s=js.time_limit_s(js.Kind.IDENTIFY), program=exe)
    said = result.message() or (
        f"J-Link did not list the probes completely ({tail}). Correct that and run the command again.")
    return f"{said} {NOT_STARTED}"


def _told_to_end(guard: Any, outcome: Any) -> bool:
    """tan waited for a J-Link that it must not stop, and got a signal meanwhile."""
    signals = getattr(outcome, "signals", ())
    ctx = guard.ctx
    if ctx is not None and signal.SIGINT in signals and guard.entry_id not in ctx.ctrl_c_in:
        ctx.ctrl_c_in.append(guard.entry_id)
    told = any(n != signal.SIGINT for n in signals)
    if told and ctx is not None:
        ctx.stopped_by.append((guard.entry_id, messages.STOP_SIGNAL))
    return told


def _note_retry(guard: Any, name: str, found: Judged, outcome: Any) -> None:
    """On stderr, and for the warning `flash.session-retried`."""
    how = "the probe was not on USB" if outcome is None else "J-Link " + js._how(
        js.Attempt(name, js.Kind.IDENTIFY, 1, found.outcome, outcome.returncode))
    flash_stopped.say(f"{how[0].upper()}{how[1:]} when tan looked for the probes. tan looks again.")
    if guard.block is None:
        return
    crashed = found.outcome in js._CRASHES
    guard.block.setdefault("sessionRetries", []).append({
        "session": name, "exitStatus": status_text(outcome.returncode) if crashed else None,
        **({} if crashed else {"reason": how}),
        "transcript": None if guard.ctx is None else guard.ctx.sessions.transcript_path})


def retried(rows: Sequence[dict[str, Any]]) -> list[str]:
    """For the warning: why a list was read again. A crash is told with those of the other sessions."""
    why = list(dict.fromkeys(
        r["reason"] for r in rows if "reason" in r and r["session"].startswith(js.CHECK_BEFORE)))
    return [f"When tan looked for the probes, {' and '.join(why)}, so tan looked again. Nothing was "
            "written by that."] if why else []


@contextlib.contextmanager
def _says_after(text: str) -> Iterator[None]:
    timer = threading.Timer(SAYS_AFTER_S, flash_stopped.say, (text,))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
