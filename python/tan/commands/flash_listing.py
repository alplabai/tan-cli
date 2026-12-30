# SPDX-License-Identifier: Apache-2.0
"""The list of the J-Link probes that `tan flash` reads before each J-Link session (tan-cli#1312,
tan-cli#1693): is the selected probe there, and would J-Link open only that one?

The session only asks J-Link for its probes, so it has the rules of `jlink_runner` for such a session:
its time limit, its number of tries, and the same look at the USB devices before and after it. Its repeats
run in `jlink_runner.tried`. After a write session of the run, a refusal does not say to run the command
again (`_said`). Another probe may come or go meanwhile. After a write of this run that is not
proven good, tan never stops this J-Link either, and starts another one only when it has provably ended
(`flash_jlink`)."""
from __future__ import annotations

import contextlib
import signal
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_jlink, flash_stopped, jlink_notes
from tan.commands import flash_read_session as read_session
from tan.commands import jlink_choice as choice
from tan.commands import jlink_runner as jr
from tan.commands.flash_old_records import is_wrapper
from tan.commands.flash_sessions import Judged, judge
from tan.core import flow_d_messages as messages
from tan.core import jlink_listing_messages as listed
from tan.core import jlink_session as js
from tan.core import jlink_stop_messages as stops
from tan.core.jlink_crash import status_text
from tan.core.jlink_ending import died_before_target, reported_end
from tan.core.jlink_output import cannot_write, loader_version, read, version_text
from tan.core.jlink_words import Rerun, Words, kept
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS, CODE_VERIFY_FAILED, ProbeEnumerationError, canon_serial, parse_show_emu_list,
    verify_listing,
)
from tan.core.jlink_read_script import Only

NOT_STARTED = "The J-Link session that needs this list was not started."
#: The code of a refusal, its text, and how J-Link was kept from the other probes.
Verdict = tuple[str | None, str | None, str | None]


@dataclass(frozen=True)
class _Try:
    number: int
    verdict: Verdict
    found: Judged
    #: J-Link's outcome, `None` when it was not started
    outcome: Any
    #: a signal told tan to end meanwhile
    told: bool

    @property
    def late(self) -> bool:
        return self.outcome is not None and self.outcome.timed_out

    @property
    def told_and_over(self) -> bool:
        return self.told and self.found.ended


def check(guard: Any, argv0: str, exe: str, workspace: str | None) -> Verdict:
    """`guard`: a `flash_cmd._ProbeGuard`. With all its tries."""
    name, before = f"{js.CHECK_BEFORE}{guard.before}", []
    if guard.ctx is not None:
        guard.ctx.sessions.list_cause = ""

    def once(number: int) -> _Try:
        if before and before[-1].late:  # tan stopped it, so the probe can restart
            jr.wait_until_stable(guard, js.RETRY_DELAY_S)
        verdict, found, outcome = _once(guard, name, argv0, exe, workspace)
        told = outcome is not None and _told_to_end(guard, outcome)
        return _Try(number, verdict, found, outcome, told)

    def more(last: _Try) -> None:
        before.append(last)
        _note_retry(guard, name, last.found, last.outcome)

    last = jr.tried(Only.READS, once, _again, more)
    if last.told_and_over:
        return CODE_VERIFY_FAILED, _said(guard, last.found.outcome, Words(f"{messages.TOLD_TO_END}.")), None
    may_run = last.outcome is not None and not last.found.ended
    if last.verdict[0] is not None and (last.late or may_run) and guard.ctx is not None:
        guard.ctx.stopped_by.append((guard.entry_id, messages.STOP_JLINK))
    return _boot_words(guard, last.verdict, last.late or may_run)


def _boot_words(guard: Any, verdict: Verdict, stopped: bool) -> Verdict:
    """For the list before the boot check after a write. A read-back follows and says what is true about the
    data, so this gives the cause and its repair hint alone. Without one (`stopped`) the whole text stays."""
    what = "" if guard.ctx is None else guard.ctx.sessions.list_cause
    if verdict[0] is None or stopped or not what or guard.before != read_session.BOOT:
        return verdict
    return verdict[0], f"{what} {NOT_STARTED}", None


def _again(last: _Try) -> js.Again | None:
    if last.verdict[0] is None or last.told_and_over:
        return None
    step = js.next_step(js.Kind.IDENTIFY, last.found.outcome, last.number, stopped=last.found.ended)
    return js.Again.CRASHED_OR_HUNG if step is js.Step.RETRY else None


def _once(
    guard: Any, name: str, argv0: str, exe: str, workspace: str | None,
) -> tuple[Verdict, Judged, Any]:
    """One try: the verdict, how it ended, and J-Link's outcome, `None` when it was not started."""
    if (change := jr._usb_change(guard)) is not None:
        return _usb(guard, name, change)
    limit_s = js.time_limit_s(js.Kind.IDENTIFY)
    outcome = flash_jlink.run(
        [argv0, "-NoGui", "1", "-CommanderScript"], jr.LISTING, limit_s, exe, guard, workspace,
        listing=True)
    found = _judge(guard, outcome, exe)
    if not found.ended and getattr(outcome, "ended", None) is None:  # else it has its own note
        jlink_notes.left_early(jlink_notes.probe_names(guard), ended=False)
    text = f"{outcome.stdout}\n{outcome.stderr}"
    if found.outcome is js.Outcome.OK and (change := jr._usb_change(guard)) is not None:
        found = Judged(change.outcome, js.cause_of(change.outcome), None, found.ended)
        _add(guard, name, outcome, found)
        return _usb_words(guard, change), found, outcome
    if found.outcome is not js.Outcome.OK or not found.ended:
        _add(guard, name, outcome, found)
        return (CODE_VERIFY_FAILED, _why(guard, name, exe, outcome, found), None), found, outcome
    chosen = guard.selection
    code, isolation = verify_listing(chosen.serial, chosen.usb_path, chosen.candidates, text)
    if code is None:  # without a selected serial, there is exactly one emulator
        serial = chosen.serial or parse_show_emu_list(text)[0]
        if chosen.serial is None and (before := _swapped(guard, serial)) is not None:
            found = Judged(js.Outcome.PROBE_CHANGED, js.Cause.PROBE_CHANGED, None, True)
            _add(guard, name, outcome, found)
            _note_swap(guard, before, [serial])
            said = _said(guard, found.outcome, choice.another_serial(serial, before))
            return (CODE_VERIFY_FAILED, said, None), found, outcome
        # Only in the first good list of an entry: later ones can follow its write.
        version = loader_version(text) if guard.serial_seen is None else None
        if cannot_write(version, guard.writes_to):
            _add(guard, name, outcome, found)
            return (CODE_VERIFY_FAILED, _too_old(guard, version, exe), None), found, outcome
        _remember(guard, serial, text)
        _add(guard, name, outcome, found)
        return (None, None, isolation), found, outcome
    seen = bool(guard.serial_seen)
    found = _another_probe(code, seen, serials := parse_show_emu_list(text))
    _note_swap(guard, chosen.serial, serials)
    _add(guard, name, outcome, found)
    how, said = choice.list_problem(
        code, chosen, text, want=chosen.serial or guard.serial_seen, path=chosen.usb_path, seen=seen,
        program=exe)
    said = said or js.SENTENCES[js.cause_of(how)]
    return (code, _said(guard, how, said, "", listed_twice=_twice(serials)), None), found, outcome


def _too_old(guard: Any, version: tuple[int, int, str], exe: str) -> str:
    return _said(guard, js.Outcome.FAILED, stops.too_old(version_text(version), exe), "",
                 "This entry still needs J-Link V9.46 or newer, or name another J-Link with --jlink.")


def _swapped(guard: Any, serial: str) -> str | None:
    """The serial number of the probe in the list before, when that was another one. It is the only sign
    of a swap where tan cannot see the USB devices. Also for the next entry: `ctx` is that of the run."""
    before = guard.serial_seen
    if guard.ctx is not None:
        before = guard.ctx.sessions.serial if before is None else before
        guard.ctx.sessions.serial = serial if before is None else before
    return None if before is None or canon_serial(before) == canon_serial(serial) else before


def _note_swap(guard: Any, before: str | None, now: Sequence[str]) -> None:
    """For the message of a check after a good write (`flash_write_guard.elsewhere`). A probe that was
    there all the time beside the missing one is no swap."""
    old = {serial for _path, serial in guard.snapshot or ()}
    new = [serial for serial in now if canon_serial(serial) not in old]
    if guard.ctx is not None and before and new and canon_serial(before) not in map(canon_serial, now):
        guard.ctx.sessions.swapped = before, ", ".join(new)


def _judge(guard: Any, outcome: Any, exe: str) -> Judged:
    direct = is_wrapper(exe) is False
    found = judge(outcome, direct=direct, on_usb=bool(guard.snapshot))
    if not direct:
        found = _behind_a_wrapper(outcome, found)
    if found.outcome is js.Outcome.PROBE_LOST and (change := jr._usb_change(guard)) is None:
        # J-Link does not find it, but it is there.
        return Judged(js.Outcome.FAILED, None, None, found.ended)
    return found


def _behind_a_wrapper(outcome: Any, found: Judged) -> Judged:
    """J-Link can run on another PC there. So an exit status alone proves neither its end nor its crash:
    it can be the one of the wrapper or of the connection. The proof of the end is J-Link's last line, or
    the wrapper's own report. Only a crash that J-Link's output shows too lets tan read the list again."""
    if outcome.timed_out:
        return found if getattr(outcome, "ended", None) else replace(found, ended=False)
    crashed = found.outcome in js._CRASHES
    if found.ended and not crashed:
        return found
    ended = reported_end(outcome.stdout, outcome.stderr) and getattr(outcome, "stopped", True)
    if ended and died_before_target(outcome.stdout, outcome.stderr):
        crash = js.Outcome.CRASHED_BEFORE_TARGET
        return replace(found, outcome=crash, cause=js.cause_of(crash), ended=True)
    if crashed:
        found = replace(found, outcome=js.Outcome.FAILED, cause=None)
    return replace(found, ended=ended)


def _another_probe(code: str, seen: bool, serials: list[str]) -> Judged:
    """A complete list that does not show the selected probe alone. No other try changes that."""
    found = js.Outcome.SEVERAL_PROBES if code == CODE_AMBIGUOUS else (
        js.Outcome.PROBE_CHANGED if serials else js.Outcome.FAILED if seen else js.Outcome.NO_PROBE)
    return Judged(found, js.cause_of(found), None, True)


def _usb_words(guard: Any, change: Any) -> Verdict:
    said = change.words or js.SENTENCES[js.cause_of(change.outcome)]
    return change.code, _said(guard, change.outcome, said), None


def _usb(guard: Any, name: str, change: Any) -> tuple[Verdict, Judged, None]:
    found = Judged(change.outcome, js.cause_of(change.outcome), None, True)
    if guard.ctx is not None:
        guard.ctx.sessions.look(name, js.Kind.IDENTIFY, found.outcome, found.cause)
    with contextlib.suppress(ProbeEnumerationError):
        now = (guard.enumerate_probes or fc.enumerate_jlinks)() or ()
        _note_swap(guard, guard.serial_seen or guard.selection.serial, [p.serial for p in now if p.serial])
    return _usb_words(guard, change), found, None


def _add(guard: Any, name: str, outcome: Any, found: Judged) -> None:
    if guard.ctx is not None:
        guard.ctx.sessions.add(
            name, js.Kind.IDENTIFY, outcome, found, jr.LISTING, guard.ctx.build_root)


def _wrote(guard: Any) -> bool:
    """The write session of the entry (`jlink.session`) has run, and its write may be good."""
    return guard.block is not None and "session" in guard.block


def _started(guard: Any) -> tuple[bool, bool]:
    """Whether a write session has started: of this entry, and of any entry of the run."""
    sessions = None if guard.ctx is None else guard.ctx.sessions
    here = _wrote(guard) or (sessions is not None and sessions.written_in_entry)
    return here, here or (sessions is not None and sessions.written)


def _nothing(guard: Any) -> str:
    """Before that session nothing was written for the entry. Without its block tan does not know that."""
    return NOT_STARTED if guard.block is None or _wrote(guard) else f"{messages.FLOW_D.nothing}."


def unstable(guard: Any) -> str:
    """`messages.probe_not_stable` for an entry of `tan flash`, which can follow a write of an earlier one."""
    said = messages.probe_not_stable()
    return said if guard is None else _said(guard, js.Outcome.FAILED, said, "")


def refused_choice(ctx: Any, report: dict[str, Any], selection: Any, snapshot: Any, said: str) -> str:
    """`said` for an entry that starts after a write of an earlier one, and that has no probe."""
    ctx.sessions.new_entry(report)  # `open_guard`, which does this for the others, does not run
    several = selection.refusal_code == CODE_AMBIGUOUS and selection.missing is None
    if selection.missing is not None:  # it names the other probe, and not the one that wrote
        selection = replace(selection, serial=None, usb_path=None)
    guard = fc._ProbeGuard(selection, snapshot, ctx.enumerate_probes, None, ctx=ctx)
    return _said(guard, js.Outcome.SEVERAL_PROBES if several else js.Outcome.FAILED, said, "")


def _twice(serials: Sequence[str]) -> bool:
    return len({canon_serial(s) for s in serials}) < len(serials)


def _remember(guard: Any, serial: str, listing: str) -> None:
    """The probe of a good list: serial number, USB path, and whether it was the only one with that number.
    `None`: tan does not see it on USB, so it does not know."""
    guard.serial_seen = serial
    if guard.ctx is None:
        return
    count = [canon_serial(s) for _path, s in guard.snapshot or ()].count(canon_serial(serial))
    unique = False if count > 1 or _twice(parse_show_emu_list(listing)) else True if count else None
    guard.ctx.sessions.probe, guard.ctx.sessions.swapped = canon_serial(serial), None
    guard.ctx.sessions.listed_probe = serial, guard.selection.usb_path, unique


def _probe_option(guard: Any, several: bool) -> tuple[str, bool]:
    """The option that makes `tan probe dump` open the probe that tan wrote with, and no other one. And
    whether tan knows that this serial number is shared, so that only a wrapper can choose."""
    chosen, sessions = guard.selection, None if guard.ctx is None else guard.ctx.sessions
    serial, path, unique = (sessions is not None and sessions.wrote_probe) or (
        chosen.serial or guard.serial_seen, chosen.usb_path, None)
    if serial and _copies_on_usb(guard, serial) > 1:
        unique = False  # and stays so: the written one can leave, and then only the other one is there
        if sessions is not None:
            sessions.wrote_probe = serial, path, unique
    return listed.probe_option(serial, path, unique, several=several), unique is False


def _copies_on_usb(guard: Any, serial: str) -> int:
    """How many probes on USB have this serial number now. 0 where tan cannot see them."""
    with contextlib.suppress(ProbeEnumerationError):
        now = (guard.enumerate_probes or fc.enumerate_jlinks)() or ()
        return sum(canon_serial(p.serial) == canon_serial(serial) for p in now if p.serial)
    return 0


def _said(
    guard: Any, found: Any, said: str, tail: str = NOT_STARTED, later: str = "", listed_twice: bool = False,
) -> str:
    """`said` and `tail` while no write session of the run has started. After that the words of
    `jlink_listing_messages.after_a_write`, with the parts of `said` that do not say to run again.
    `found`: the outcome. A plain string has not said which of its parts those are, so after a write it
    is not said at all: `Words` with one part says that there is no such part."""
    here, started = _started(guard)
    if not started:
        return f"{said} {tail}" if tail else said
    sessions = None if guard.ctx is None else guard.ctx.sessions
    what = kept(said) if isinstance(said, Words) else listed.UNNAMED
    if sessions is not None:  # for a message that has its own next step (`SectorGuard.read_old`)
        sessions.list_cause = what
    option, shared = _probe_option(guard, found is js.Outcome.SEVERAL_PROBES and not listed_twice)
    option += "" if sessions is None else sessions.probe_core
    return listed.after_a_write(
        what, this_entry=here, unproven=sessions is not None and sessions.earlier_unproven,
        option=option, shared=shared or listed_twice, later=later)


def _why(guard: Any, name: str, exe: str, outcome: Any, found: Judged) -> str:
    """The cause and the next step."""
    if not found.ended:
        return _said(guard, found.outcome, Words(
            "J-Link did not finish the list of the probes and may still be running, so tan started "
            f"no other J-Link. Wait until {messages.NO_JLINK_RUNS}",
            Rerun(", then run the same command again"), "."), "")
    after = _started(guard)[1]
    if stops.refused_without_reason(outcome.stdout, outcome.stderr):
        said = Words(stops.no_reason(exe, outcome.returncode, after))  # `after`: no "run again" in it
        return _said(guard, found.outcome, said, _nothing(guard))
    tail = read_session.tail(outcome) or f"J-Link failed ({js.exit_text(outcome.returncode)})"
    facts = read(f"{outcome.stdout}\n{outcome.stderr}")
    if found.outcome is js.Outcome.FAILED and not outcome.success and facts.foreign_line:
        said = stops.stopped_early(
            exe, outcome.returncode, facts.foreign_line, bool(guard.snapshot), after)
        return _said(guard, found.outcome, Words(said), _nothing(guard))
    if found.cause is js.Cause.PROBE_BUSY and after:
        said = messages.probe_in_use("J-Link that lists the probes", True)
        return _said(guard, found.outcome, Words(f"{said[0].upper()}{said[1:]}"))
    rows = [] if guard.ctx is None else [a for a in guard.ctx.sessions.attempts if a.session == name]
    result = js.SessionResult(
        js.Kind.IDENTIFY, found.outcome, found.cause, tuple(rows[-rows[-1].attempt:] if rows else ()),
        None, seen=(facts,), returncode=outcome.returncode, problem=tail, refused=True,
        stopped=getattr(outcome, "stopped", True), certain=getattr(outcome, "certain", True),
        limit_s=js.time_limit_s(js.Kind.IDENTIFY), program=exe)
    said = result.message() or Words(
        f"J-Link did not list the probes completely ({tail}). Correct that",
        Rerun(" and run the command again"), ".")
    return _said(guard, found.outcome, said)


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
