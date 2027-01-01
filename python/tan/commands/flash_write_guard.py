# SPDX-License-Identifier: Apache-2.0
"""The J-Link sessions around an MRAM write (tan-cli#1712), shared by Flow D and `--raw`:
the halt check before it, and the read-back that says what a failed write left behind.

`ctx.stopped_by` lists `(entry, reason)` for every entry after which `_run` starts no other:
its J-Link may still run, the board may hold an incomplete program, or the core did not halt
(the next entry would reset the same board, perhaps after an interrupted flash)."""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.commands import core_sizes
from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped, flash_watchdog
from tan.commands import flash_read_session as read_session
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import known_chip
from tan.commands.jlink_choice import BACK_ON_USB
from tan.core import core_proof
from tan.core import flow_d_board_messages as board_messages
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core import jlink_stop_messages as stops
from tan.core.dhcsr import HALT_LINES
from tan.core.flash_boot_list import READ_FAILED
from tan.core.flash_list_compare import what_changed
from tan.core.flash_plan import FlashInputs, FlashPlan
from tan.core.flow_d_board_messages import (
    core_unreachable, watchdog_refused, written_to_another_chip,
)
from tan.core.flow_d_halt import (
    Verdict, halt_proof, ignores_failed_halt, judge, on_another_chip, stops_at_failed_halt,
    through_reads,
)
from tan.core.flow_d_report import NOT_VERIFIED, SECTOR_BYTES, hex_addr, transcript_tail
from tan.core.flow_d_sectors import READ_DHCSR, halt_failed, last_step, savebin_line
from tan.core.jlink_crash import status_text
from tan.core.jlink_ending import SessionEnd, refused_start, session_end
from tan.core.jlink_output import (
    cannot_write, loader_version, read, same_id, seen_chip, version_text,
)
from tan.core.jlink_probe import CODE_VERIFY_FAILED
from tan.core.jlink_read_script import Only


def _end(outcome: Any) -> SessionEnd:
    return session_end(
        outcome.stdout, outcome.stderr, outcome.returncode,
        started=outcome.started, timed_out=outcome.timed_out,
        ended=getattr(outcome, "ended", None))


def ended(outcome: Any, ctx: Any, entry_id: str, why: str = messages.STOP_JLINK) -> bool:
    """Whether the J-Link of a session has ended. If not, no further entry starts, and the
    session proves nothing, whatever it printed."""
    if _end(outcome).ended:
        return True
    ctx.stopped_by.append((entry_id, why))
    return False


def no_proven_end(ctx: Any) -> bool:
    """Right after a session: it stopped the run, and not because tan was told to end or met another
    board."""
    return any(
        why not in (messages.STOP_SIGNAL, messages.STOP_SIGNAL_GOOD, messages.STOP_CHIP)
        for _entry, why in ctx.stopped_by)


def no_end(outcome: Any, session: str) -> str:
    """The reason in the JSON output for a session that is not known to have ended."""
    if getattr(outcome, "look_error", None):
        return messages.look_failed(outcome.look_error)
    if outcome.timed_out:
        return f"the {session} ran into tan's time limit"
    return f"J-Link's output of the {session} has no end"


def _earlier_open(block: dict[str, Any]) -> str | None:
    """The newest folder of an earlier flash that did not end well: this board may hold an
    incomplete program. One that still has data goes first."""
    rows = [r for r in block.get("openBackups", {}).get("records", ()) if not r["writeGood"]]
    best = [r for r in rows if not r["onlyErased"]] or rows
    return best[-1]["path"] if best else None


def kept_in(block: dict[str, Any]) -> str | None:
    """The folder with the data beside the images of this write. `None`: nothing was saved, for
    example for `--raw`."""
    own = block.get("backup", {})
    return own["path"] if own.get("sectors") else None


def _not_started(words: messages.Wording, outcome: Any, guard: Any, program: str | None) -> str:
    line = read(f"{outcome.stdout}\n{outcome.stderr}").foreign_line
    if outcome.started and line:
        on_usb = guard is not None and bool(guard.snapshot)
        return f"{stops.stopped_early(program, outcome.returncode, line, on_usb)} {words.nothing}."
    return stops.not_started(words.wrote_nothing, read_session.tail(outcome),
                             refused_start(outcome.stdout, outcome.stderr))


def _no_access(
    outcome: Any, ctx: Any, guard: Any, words: messages.Wording, earlier: str | None, tries: int = 1,
    opened: bool = False,
) -> str | None:
    """Why J-Link has no access to the board. What it says about the probe is checked on USB. `opened`: a
    session before this one read the chip ID, so J-Link had opened the probe."""
    facts, on_usb = read(f"{outcome.stdout}\n{outcome.stderr}"), guard is not None and bool(guard.snapshot)
    found, said = jr.where_is_it(
        guard, js.failure_in(facts, probe_seen=opened or ctx.sessions.listed or on_usb),
        guard.serial_seen if guard is not None else None, opened)
    if opened and found is js.Outcome.NO_TARGET_POWER and ctx.sessions.probe in ctx.sessions.no_vtref:
        return None  # J-Link measured 0 V when the chip answered, too
    if opened and earlier and (found is js.Outcome.PROBE_NOT_OPENED or said == BACK_ON_USB):
        return messages.probe_unread_after_open(words)
    return board_messages.no_access(words, facts, js.cause_of(found), said, earlier, tries)


def check_id(
    inputs: FlashInputs, ctx: Any, guard: Any, jlink_exe: str | None, facts: dict[str, Any],
    report: dict[str, Any], words: messages.Wording, head: str = "",
) -> str | None:
    """The wrong-board check, which halts nothing. A session without a proven end is refused even
    if it read the right ID. `jlink.idCheck` has the ID and the transcript of the session. `head`
    goes in front of a refusal after that session."""
    entry_id, spawned, refusals = inputs.core_id, [], []

    def check() -> Any:
        spawned.clear()
        refusals.append(fc._flow_d_preflight(
            inputs, ctx.venv_bin, ctx.workspace, probe_guard=guard, facts=facts,
            jlink_exe=jlink_exe, outcome_out=spawned))
        return spawned[-1] if spawned else None

    script, expected = fc.flow_d_preflight_script(inputs, fc.FLOW_D_METHOD) or ("", "")
    outcome = read_session.or_not_started(lambda: read_session.repeated(
        check, read_session.CHIP_ID, script, ctx, entry_id, report.setdefault("jlink", {}),
        guard, expected), read_session.CHIP_ID, script, ctx)
    refusal = refusals[-1] if refusals else messages.ID_UNREAD[None]
    if outcome is None:  # not armed, or refused before J-Link started
        return refusal
    if refusal is not None:
        ctx.sessions.failed(js.no_id(read(f"{outcome.stdout}\n{outcome.stderr}"))[0])
    log = fc._save_session_log(ctx, entry_id, "id-check", script, outcome)
    done, seen = ended(outcome, ctx, entry_id), seen_chip(outcome.stdout, outcome.stderr, expected)
    report.setdefault("jlink", {})["idCheck"] = {"ended": done, "dpidr": seen, **log}
    if done and refusal is None:
        return None
    if done and not _end(outcome).started:
        return head + _not_started(words, outcome, guard, jlink_exe)
    if seen is None and read_session.crashed(outcome):
        return head + messages.check_crashed(
            words, read_session.CHIP_ID, status_text(outcome.returncode), ctx.sessions.crashes())
    unknown = refusal == messages.ID_UNREAD[None] or (outcome.timed_out and seen is None)
    if not done and (refusal is None or unknown):
        return head + messages.check_unfinished(
            words, read_session.CHIP_ID, log.get("transcriptPath"))
    text, earlier = f"{head}{words.nothing}: {refusal}", _earlier_open(report["jlink"])
    if earlier and refusal in (messages.ID_UNREAD["target"], messages.ID_UNREAD[None]):
        text = head + messages.id_unread_after_open(
            words, refusal == messages.ID_UNREAD[None], earlier)
    elif earlier and refusal == messages.ID_UNREAD["probe"]:
        text = head + messages.probe_unread_after_open(words)
    if seen is None and (said := _no_access(outcome, ctx, guard, words, earlier)):
        text = head + said
    return text if done else (
        f"{text} J-Link may still be running: do not start another flash until "
        f"{messages.NO_JLINK_RUNS}.")


Read = tuple[int, int, str]


def halted_script(plan: FlashPlan, *parts: Sequence[Read], last: Sequence[str] = ()) -> str:
    """A session on the write's own connection that halts the core, reads the parts, each a list of
    `(address, size, file)`, and writes nothing. DHCSR is read before the first part and after each
    one. `last`: more lines behind them."""
    head = (plan.jlink_script or "").partition("\nconnect\n")[0]
    lines = [line for part in parts if part for line in (
        *(savebin_line(path, address, size) for address, size, path in part), READ_DHCSR)]
    return "\n".join([head, "connect", *HALT_LINES, *lines, *last, "exit"]) + "\n"


@dataclass(frozen=True)
class _HaltTry:
    """One try of `check_halt`."""

    outcome: Any
    tries: int
    log: dict[str, Any]
    #: no other try, whatever failed
    stop: bool
    #: only the read of the boot list failed
    only_extra: bool = False


def _try_to_halt(
    plan: FlashPlan, script: str, ctx: Any, guard: Any, jlink_exe: str | None, entry_id: str,
    block: dict[str, Any], sectors: Sequence[tuple[int, str]], extra: Sequence[tuple[int, str]],
    proofs: tuple[int, int],
) -> _HaltTry:
    """The session of `check_halt`, again when only the halt failed. `proofs`: how many proofs of the halt
    there must be before the read of `extra`, and in all."""
    def once(tries: int) -> _HaltTry:
        outcome = read_session.execute(
            plan, script, read_session.HALT, ctx, guard, jlink_exe, entry_id, block,
            files=[path for _a, path in (*sectors, *extra)])
        if guard is not None and guard.tripped:
            return _HaltTry(outcome, tries, {}, stop=True)
        log = fc._save_session_log(ctx, entry_id, "halt-check", script, outcome)
        # No more session on another board, or with a J-Link that cannot write this chip.
        stop = bool(_another_chip(outcome, ctx, block) or _old_loader(outcome, block, _device(plan)))
        return _HaltTry(outcome, tries, log, stop, not stop and bool(extra) and _only_extra_failed(
            outcome, ctx, sectors, *proofs))

    def again(last: _HaltTry) -> js.Again | None:
        return None if last.stop or last.only_extra or not _only_the_halt_failed(
            last.outcome, ctx, block, proofs[1]) else js.Again.NO_HALT

    def more(last: _HaltTry) -> None:
        ctx.sessions.failed()
        read_session.again(
            block, read_session.HALT, read_session.NO_HALT, last.log.get("transcriptPath"))

    return jr.tried(Only.HALTS, once, again, more)


def check_halt(
    plan: FlashPlan, ctx: Any, guard: Any, jlink_exe: str | None, entry_id: str,
    report: dict[str, Any], words: messages.Wording,
    sectors: Sequence[tuple[int, str]] = (), extra: Sequence[tuple[int, str]] = (),
    was_good: bool = False,
) -> str | None:
    """`None` when the core is proven to halt, else the refusal. One short session on the write's
    own connection, after the wrong-board check: the device of that check can attach to another
    core. It sends no `loadbin`, so tan knows that nothing was written.
    `sectors` are `(address, file)` of whole sectors to read while the core is halted. Then the
    halt must be proven before and after the reads, and every file must be complete.
    `extra` is the same for sectors that the write does not need (the boot list, tan-cli#1696).
    They are read last, with a proof of the halt of their own, and may stay incomplete. When only
    they can be the reason for a failure, the check runs again without them, and that one counts.
    `was_good`: the same check was good in this round. When now only the halt fails, that one still
    counts (`_first_counts`), and the files hold nothing of use."""
    block = report.setdefault("jlink", {})
    before_extra = 2 if sectors else 1

    def once(round_no: int) -> tuple[_HaltTry, int, int]:
        """One round, with all its tries for the halt. The second one is without `extra`."""
        there = extra if round_no == 1 else ()
        script = halted_script(
            plan, *([(address, SECTOR_BYTES, path) for address, path in part]
                    for part in (sectors, there)), last=[core_proof.READ_LINE])
        needed = before_extra + bool(there)
        return _try_to_halt(plan, script, ctx, guard, jlink_exe, entry_id, block, sectors, there,
                            (before_extra, needed)), needed, round_no

    def more(last: tuple[_HaltTry, int, int]) -> None:
        ctx.sessions.failed()
        for _address, path in extra:  # read without a proven halt
            Path(path).unlink(missing_ok=True)
        read_session.again(block, read_session.HALT, READ_FAILED, last[0].log.get("transcriptPath"))

    last, needed, rounds = jr.tried(
        Only.HALTS, once, lambda last: js.Again.LIST_UNREAD if last[0].only_extra else None, more)
    if guard is not None and guard.tripped:
        return guard.tripped
    outcome, tried = last.outcome, {"tries": last.tries, **last.log}
    if was_good and rounds == 1 and _first_counts(outcome, ctx, block, needed, _device(plan)):
        ctx.sessions.failed()
        block["haltCheck"]["failedAgain"] = tried
        return None
    return _halt_result(outcome, ctx, entry_id, words, block, sectors, needed, tried, _device(plan),
                        jlink_exe or plan.argv[0], guard)


def _old_loader(outcome: Any, block: dict[str, Any], device: str | None) -> str | None:
    """The version of a J-Link that cannot write this chip. In every halt check of an entry until its
    write session has started (`jlink.session`), and never after that. The list of the probes finds it
    earlier, but tan reads none when it sees no J-Link on this PC and none is selected (a wrapper to
    another PC, tan-cli#1759)."""
    end = _end(outcome)
    if "session" in block or not end.ended or not end.started or read_session.crashed(outcome):
        return None
    version = loader_version(f"{outcome.stdout}\n{outcome.stderr}")
    return version_text(version) if version and cannot_write(version, device) else None


def probe_code(check: dict[str, Any]) -> str | None:
    """The code of a refusal by `check_halt` (`check`: its `haltCheck`) that the list of the probes
    gives too."""
    return CODE_VERIFY_FAILED if check.get("jlinkTooOld") else None


def _halt_result(
    outcome: Any, ctx: Any, entry_id: str, words: messages.Wording, block: dict[str, Any],
    sectors: Sequence[tuple[int, str]], needed: int, tried: dict[str, Any],
    device: str | None = None, program: str = "", guard: Any = None,
) -> str | None:
    """What the last session of `check_halt` proves. `device`: `jlink_flash_device`."""
    text, old = f"{outcome.stdout}\n{outcome.stderr}", _old_loader(outcome, block, device)
    if old and not _another_chip(outcome, ctx, block):
        ctx.sessions.cause = None  # the version explains whatever else failed
        block["haltCheck"] = {
            **halt_proof(text, needed)[0], "ended": True, "dpidr": _chip(outcome, ctx, block)[1],
            **tried, "jlinkTooOld": True, "reason": f"J-Link {old} cannot write this chip",
            "transcriptTail": transcript_tail(text)}
        block["haltBeforeWrite"] = {**halt_proof(text, needed)[0], "written": "nothing"}
        return stops.too_old(old, program)
    if _chip_changed(outcome, ctx, block):
        ctx.sessions.failed(js.Cause.WRONG_CHIP if _another_chip(outcome, ctx, block) else None)
    halt, why = halt_proof(text, needed)
    done = ended(outcome, ctx, entry_id)
    block["haltCheck"] = {
        **halt, "ended": done, "dpidr": _chip(outcome, ctx, block)[1],
        "coreProof": core_sizes.in_halt_check(outcome, halt["halted"], ctx, device),
        **ignores_failed_halt(text), **tried}
    block["haltBeforeWrite"] = {**halt, "written": "nothing"}
    unread = [hex_addr(a) for a, p in sectors if not _whole_sector(p)]
    if done and _chip_changed(outcome, ctx, block):
        return _chip_refusal(outcome, ctx, guard, entry_id, words, block)
    if done and why is None and outcome.success and not unread:
        return None
    return _halt_refusal(
        outcome, done, why, unread, ctx, guard, entry_id, words, block, device, program)


def _chip(outcome: Any, ctx: Any, block: dict[str, Any]) -> tuple[str | None, str | None]:
    """The chip ID that this session must read (`Sessions.chip`), and the one that it read."""
    known = ctx.sessions.chip(block)
    return known, seen_chip(outcome.stdout, outcome.stderr, known)


def _another_chip(outcome: Any, ctx: Any, block: dict[str, Any]) -> bool:
    """This session read another chip ID than the first check."""
    known, seen = _chip(outcome, ctx, block)
    return bool(known and seen and not same_id(known, seen))


def elsewhere(
    outcome: Any, ctx: Any, entry_id: str, block: dict[str, Any], good: bool, start: bool = False,
) -> str | None:
    """The message when a check after a write met another board than the write, and no later entry starts.
    `outcome`: `None` when the list of the probes before the check stopped it. `good`: J-Link reported a
    good write. `start`: it is the check of the start."""
    if outcome is None:
        what, (before, now) = board_messages.PROBE, ctx.sessions.swapped or ("", "")
    else:
        what, (before, now) = board_messages.CHIP, (
            _chip(outcome, ctx, block) if _another_chip(outcome, ctx, block) else ("", ""))
    if not (before and now):
        return None
    ctx.stopped_by.append((entry_id, messages.STOP_CHIP))
    if outcome is not None:  # else the list has told its own cause
        ctx.sessions.failed(js.Cause.WRONG_CHIP)
    return board_messages.another_board_after(what, before, now, good=good, start=start)


def boot_elsewhere(outcome: Any, ctx: Any, entry_id: str, block: dict[str, Any]) -> bool:
    """The same for the boot check, whose `bootProbe` gets the message."""
    if said := elsewhere(outcome, ctx, entry_id, block, True, True):
        block["bootProbe"]["message"] = said
    return said is not None


def _chip_changed(outcome: Any, ctx: Any, block: dict[str, Any]) -> bool:
    """Another chip, or its last J-Link start read none, although J-Link ran to its end. Without a
    known ID there is nothing to compare."""
    known, seen = _chip(outcome, ctx, block)
    if seen is not None:
        return _another_chip(outcome, ctx, block)
    return bool(known and _end(outcome).started and not read_session.crashed(outcome))


def _chip_refusal(
    outcome: Any, ctx: Any, guard: Any, entry_id: str, words: messages.Wording, block: dict[str, Any],
) -> str:
    """The chip is checked before every write, and this is not the one from the check. No later entry
    starts: it may have no `expect_dpidr` that would find the wrong board. Without an ID the message
    names the cause that J-Link shows, if any; `reason` stays the same."""
    check, earlier = block["haltCheck"], _earlier_open(block)
    ctx.stopped_by.append((entry_id, messages.STOP_CHIP))
    why = messages.chip_changed(
        str(ctx.sessions.chip(block)), check["dpidr"], bool((block.get("idCheck") or {}).get("dpidr")))
    check.update(
        chipChanged=True, reason=why,
        transcriptTail=transcript_tail(f"{outcome.stdout}\n{outcome.stderr}"))
    if check["dpidr"] is None and (
            said := _no_access(outcome, ctx, guard, words, earlier, opened=True)):
        return said
    if earlier and check["dpidr"] is None:
        return messages.id_unread_after_open(words, True, earlier)
    return f"{words.nothing}: {why}"


def _only_extra_failed(
    outcome: Any, ctx: Any, sectors: Sequence[tuple[int, str]], before: int, needed: int,
) -> bool:
    """The check failed, but everything that the write needs was read behind a proven halt: the
    first `before` of the `needed` DHCSR values show it. So only the read of the boot list can be
    the reason, also when the core left the halt during it. After a crash no session follows: J-Link
    had reached the board (`flash_read_session`)."""
    text, end = f"{outcome.stdout}\n{outcome.stderr}", _end(outcome)
    good = outcome.success and halt_proof(text, needed)[1] is None
    start = through_reads(text, before)
    return (
        not good and end.ended and end.started and not read_session.crashed(outcome)
        and not ctx.stopped_by and not ctx.ctrl_c_in
        and start is not None and halt_proof(start, before)[1] is None and not halt_failed(start)
        and all(_whole_sector(path) for _a, path in sectors))


def _only_the_halt_failed(outcome: Any, ctx: Any, block: dict[str, Any], needed: int) -> bool:
    """The halt check may run again: J-Link reached the right board and has ended, and the core did
    not halt. `needed`: the DHCSR values that must prove the halt."""
    text, end = f"{outcome.stdout}\n{outcome.stderr}", _end(outcome)
    return (
        end.ended and end.started and not end.no_target and not read_session.crashed(outcome)
        and not ctx.stopped_by and not ctx.ctrl_c_in
        and not _another_chip(outcome, ctx, block)
        and halt_failed(text) and halt_proof(text, needed)[1] is not None)


def _first_counts(
    outcome: Any, ctx: Any, block: dict[str, Any], needed: int, device: str | None,
) -> bool:
    """After a good halt check, only the halt failed in this one. Only with a J-Link that can write the
    chip and is known to stop at a failed halt: with any other, nothing but this check stops the write."""
    return (
        not _chip_changed(outcome, ctx, block) and not _old_loader(outcome, block, device)
        and _only_the_halt_failed(outcome, ctx, block, needed)
        and stops_at_failed_halt(f"{outcome.stdout}\n{outcome.stderr}"))


def _halt_refusal(
    outcome: Any, done: bool, why: str | None, unread: list[str], ctx: Any, guard: Any,
    entry_id: str, words: messages.Wording, block: dict[str, Any], device: str | None, program: str,
) -> str:
    """The message when `check_halt` refuses. Fills `block["haltCheck"]`."""
    check = block["haltCheck"]
    ctx.sessions.failed()  # also when J-Link itself reported no error
    text, path = f"{outcome.stdout}\n{outcome.stderr}", check.get("transcriptPath")
    if not done:
        why = no_end(outcome, read_session.HALT)
        message = messages.check_unfinished(words, read_session.HALT, path, halts=True)
    elif not _end(outcome).started:
        why = f"J-Link did not start: {read_session.tail(outcome) or 'no output'}"
        message = _not_started(words, outcome, guard, program)
    elif read_session.crashed(outcome):
        why = (f"J-Link crashed{messages.times(ctx.sessions.crashes())} "
               f"(exit status {status_text(outcome.returncode)})")
        message = messages.check_crashed(
            words, read_session.HALT, status_text(outcome.returncode), ctx.sessions.crashes(),
            halts=True)
        ctx.stopped_by.append((entry_id, messages.STOP_NO_HALT))
    elif unread and halt_proof(text)[1] is None:  # the core halted, only the read failed
        why = f"J-Link did not read the sector(s) {', '.join(unread)} completely"
        check["unreadSectors"] = unread
        message = messages.sector_unread(unread)
    elif _no_core(text):
        ctx.stopped_by.append((entry_id, messages.STOP_NO_HALT))
        why = "J-Link could not connect to the core"
        message = _no_access(outcome, ctx, guard, words, _earlier_open(block)) or core_unreachable(
            words, device, path, _earlier_open(block))
    else:
        ctx.stopped_by.append((entry_id, messages.STOP_NO_HALT))
        what = "The core did not halt"
        if why is None:
            what = "The halt check failed"
            if last_step(text)[0] == core_proof.READ_LINE:  # the core had halted before it
                what += f" at its last read, `{core_proof.READ_LINE}`"
            why = f"the halt check failed (J-Link exit status {status_text(outcome.returncode)})"
        earlier, tries = _earlier_open(block), check["tries"]
        message = _no_access(outcome, ctx, guard, words, earlier, tries) or messages.halt_refused(
            words, path, what, earlier, tries)
    check.update(reason=why, transcriptTail=transcript_tail(text))
    return message


def _device(plan: FlashPlan) -> str | None:
    """`jlink_flash_device`, as J-Link got it: in the script, or as an option for `--raw`."""
    if found := re.search(r"^device (\S+)", plan.jlink_script or "", re.M):
        return found[1]
    return next((b for a, b in zip(plan.argv, plan.argv[1:]) if a == "-device"), None)


def _no_core(text: str) -> bool:
    facts = read(text)
    return facts.attached is None and (facts.core_error or facts.connect_error is not None)


def _whole_sector(path: str) -> bool:
    try:
        return os.path.getsize(path) == SECTOR_BYTES
    except OSError:
        return False


def judge_write(
    plan: FlashPlan, outcome: Any, ctx: Any, entry_id: str, block: dict[str, Any],
) -> Verdict:
    verdict = judge(
        plan.jlink_script or "", outcome.stdout, outcome.stderr, outcome.success,
        returncode=outcome.returncode, started=outcome.started, timed_out=outcome.timed_out,
        ended=getattr(outcome, "ended", None))
    known = ctx.sessions.chip(block) or known_chip(block)
    seen = seen_chip(outcome.stdout, outcome.stderr, known)
    if known and seen and not same_id(known, seen):
        # Never good, and nothing follows: no second round, no read-back and no later entry.
        ctx.stopped_by.append((entry_id, messages.STOP_CHIP))
        verdict = on_another_chip(verdict, known, seen)
    flash_watchdog.judged(block, verdict.watchdog)
    flash_stopped.watchdog(flash_watchdog.is_off(verdict), _earlier_open(block) is not None,
                           bool(verdict.watchdog and verdict.watchdog.gates))
    flash_stopped.judged(outcome, verdict)
    if verdict.problem is not None:
        ctx.sessions.failed()
    return verdict


def _explain_unread(
    outcome: Any, verdict: Verdict, ctx: Any, entry_id: str, block: dict[str, Any],
) -> str:
    """J-Link may still run, or tan was told to end: no session may start now."""
    what = kept_in(block) or block.get("transcriptPath")
    reason = no_end(outcome, "write") if verdict.may_run else messages.TOLD_TO_END
    block["failedWrite"] = {"state": "not-read", "reset": verdict.reset, "reason": reason}
    if not verdict.may_run:
        return messages.write_failed_unread(what)
    ctx.stopped_by.append((entry_id, messages.STOP_JLINK))
    return messages.still_writing(what)


def explain_failure(plan: FlashPlan, outcome: Any, verdict: Verdict, *args: Any, **kwargs: Any) -> str:
    """`_explain`. After a reset during the write, that comes first: the write counts as failed also when
    the board holds all the new data."""
    reset = verdict.watchdog and verdict.other_chip is None and verdict.watchdog.reset
    said = _explain(plan, outcome, verdict, *args, **kwargs)
    return f"{reset[0].upper()}{reset[1:]}. {said}" if reset else said


def _explain(
    plan: FlashPlan, outcome: Any, verdict: Verdict, ctx: Any, writes: list[dict[str, Any]],
    report: dict[str, Any], guard: Any, jlink_exe: str | None, entry_id: str,
    words: messages.Wording,
    read: Callable[[dict[str, Any]], tuple[str, str] | None] | None = None,
) -> str:
    """What the board holds after a failed write session, and the next step. Reads the written
    ranges in a new, read-only session, unless nothing was written or J-Link may still run.
    `read` replaces that read: it fills the given dict like `_flow_d_readback`."""
    block = report.setdefault("jlink", {})
    what = kept_in(block) or block.get("transcriptPath")
    outcome = replace(outcome, success=False)
    if verdict.problem:
        verdict.facts["reason"] = verdict.problem
    if verdict.other_chip is not None:
        return _explain_other_chip(words, verdict, ctx, entry_id, block)
    if verdict.facts["written"] == "nothing":
        return _explain_nothing(words, outcome, verdict, ctx, entry_id, block, guard, jlink_exe)
    if verdict.may_run or (entry_id, messages.STOP_SIGNAL) in ctx.stopped_by:
        return _explain_unread(outcome, verdict, ctx, entry_id, block)
    flash_stopped.board_differs()  # J-Link can call a write good that failed another check
    scratch: dict[str, Any] = {}
    try:
        failure = read(scratch) if read is not None else fc._flow_d_readback(
            plan, outcome, ctx, writes, {"jlink": scratch}, guard, jlink_exe, entry_id=entry_id)
    except OSError as err:  # a source file is gone, or no room for the read data
        failure = ("flash.readback-failed", str(err))
        scratch["readback"] = {"reason": str(err)}
    if scratch.get("sessionRetries"):
        block.setdefault("sessionRetries", []).extend(scratch["sessionRetries"])
    readback = scratch.get("readback", {})
    failed = {
        "state": "matches", "reset": verdict.reset, "regions": readback.get("regions", []),
        "transcript": scratch.get("readbackSession", {}).get("transcriptPath"),
        **({"beside": readback["beside"]} if readback.get("beside") else {}),
        **({"haltedRead": scratch["haltedRead"]} if "haltedRead" in scratch else {}),
    }
    block["failedWrite"] = failed
    if failure is None:
        flash_stopped.write_is_there()
        return _explain_match(words, verdict, ctx, entry_id, bool(readback.get("beside")))
    may_run, other = no_proven_end(ctx), (entry_id, messages.STOP_CHIP) in ctx.stopped_by
    ctx.stopped_by.append((entry_id, messages.STOP_INCOMPLETE))
    if failure[0] == "flash.readback-mismatch":
        failed["state"] = "differs"
        if readback.get("message"):
            return readback["message"]
        return messages.data_differs(fc._other_data_at(failed["regions"]), what)
    failed.update(state="unreadable", reason=readback.get("reason") or failure[1])
    return (other and readback.get("message")) or messages.data_unknown(may_run, what)


def doubt(code: str, block: dict[str, Any], ctx: Any, entry_id: str) -> None:
    """A check after a write that J-Link calls good failed with `code`. If it read other data, also
    without a proven halt, the write is not proven to be good. No further entry starts, also when
    the board could not be read."""
    halted = (block.get("freshReadback") or block).get("haltedRead", {})
    if code == "flash.readback-mismatch" or halted.get("unconfirmed"):
        ctx.stopped_by.insert(0, (entry_id, messages.STOP_NO_HALT if halted.get("haltFailed") else (
            messages.STOP_INCOMPLETE)))
        block.update(NOT_VERIFIED)
        flash_stopped.board_differs()
    elif not ctx.stopped_by:
        ctx.stopped_by.append((entry_id, messages.STOP_UNREAD))


def _explain_match(
    words: messages.Wording, verdict: Verdict, ctx: Any, entry_id: str, beside_changed: bool,
) -> str:
    """The new program is there. The older copy of the data beside it is only there when the
    compare found no other data beside the program."""
    said = messages.data_is_there(words)
    if verdict.unchecked_write:
        ctx.stopped_by.append((entry_id, messages.STOP_UNCHECKED))
        said += messages.unchecked_write(verdict.overwrote and not beside_changed)
    return said


def _explain_other_chip(
    words: messages.Wording, verdict: Verdict, ctx: Any, entry_id: str, block: dict[str, Any],
) -> str:
    """tan does not read that board: a new access can reset it, and it may be incomplete."""
    known, seen = verdict.other_chip or ("", "")
    nothing = verdict.facts["written"] == "nothing"
    if verdict.may_run:
        ctx.stopped_by.append((entry_id, messages.STOP_JLINK))
    if not nothing:
        block["failedWrite"] = {
            "state": "not-read", "reset": verdict.reset, "reason": verdict.problem}
    return written_to_another_chip(
        known, seen, nothing=nothing, may_run=verdict.may_run, words=words,
        folder=None if nothing else kept_in(block), log=block.get("transcriptPath"))


def _explain_nothing(
    words: messages.Wording, outcome: Any, verdict: Verdict, ctx: Any, entry_id: str,
    block: dict[str, Any], guard: Any, program: str | None,
) -> str:
    log = block.get("transcriptPath")
    if not _end(outcome).started:
        return _not_started(words, outcome, guard, program)
    if verdict.halt_failed:
        ctx.stopped_by.append((entry_id, messages.STOP_NO_HALT))
        return messages.halt_refused(words, log, earlier=_earlier_open(block))
    if verdict.watchdog is not None and verdict.watchdog.stopped is not None:
        return watchdog_refused(words, verdict.watchdog.why, _earlier_open(block))
    off = flash_watchdog.left_off(block, _earlier_open(block))
    what = what_changed(f"{outcome.stdout}\n{outcome.stderr}")
    if verdict.old_data_changed:
        verdict.facts["written"] = "unknown"  # only J-Link says that it stopped before that
        told_to_end = (entry_id, messages.STOP_SIGNAL) in ctx.stopped_by
        ctx.stopped_by.append((entry_id, messages.STOP_INCOMPLETE))  # no later boot step
        return messages.old_data_changed(log, "oldDataRetry" in block, told_to_end, what, _earlier_open(block)) + (
            flash_watchdog.may_be_off(block))
    if verdict.check_error is not None:
        return messages.old_data_unchecked(verdict.check_error, log, what) + off
    return messages.nothing_written(words, log) + off


def not_started(target: Any, ctx: Any) -> list[Any]:
    """The results of `target` and of the slices in its boot package when an earlier entry
    stopped the run."""
    after, why = (
        ctx.stopped_by[0] if ctx.stopped_by else (ctx.ctrl_c_in[0], messages.STOP_CTRL_C))
    return [
        fc._Entry(
            kind=target.kind, id=name, method=None, status="skipped", rc=-1,
            message=messages.not_started(name, after, why))
        for name in (target.id, *(co.id for co in target.co_slices))
    ]
