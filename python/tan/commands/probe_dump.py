# SPDX-License-Identifier: Apache-2.0
"""`tan probe dump ADDR LENGTH --out FILE` (tan-cli#1670): save a memory region to a file.

The probe selection, the SW-DP ID and core checks and the transcript are `tan probe read`'s
(`tan.commands.probe_cmd`). J-Link writes into a directory tan owns; the user's file appears
only after the session succeeded, its banner named the expected board and core, and the file
has the full length. A failed dump therefore leaves no partial file, and an existing file
stays as it was.

Two ways to read (tan-cli#1755). Without a halt, single words are wrong while the core is in lockup
or restarts, so tan reads DHCSR before and after and then refuses the file (`tan.core.probe_live`).
With `--halt`, the core stands still: the checks in front of the halt and the release are those of
`tan probe regs`, and the proof of the halt is the one of `tan flash` (`flow_d_halt.halt_proof`). A program
that restarts all the time makes single halts fail, so when only the halt failed, the session runs again
(`jlink_session.Again.NO_HALT`), as in `tan flash`. The same for the state of the core in front of the halt,
when only a value of it was no real one (`Again.NO_STATE`)."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped, probe_live
from tan.commands import jlink_runner as jr
from tan.commands import probe_cmd as pc
from tan.commands import probe_regs as halts
from tan.commands.flash_ram_halt import without_restart
from tan.core import dhcsr
from tan.core import jlink_session as js
from tan.core import probe_dump as pd
from tan.core import probe_live as live
from tan.core import probe_regs as pr
from tan.core.flow_d_halt import halt_proof, through_reads
from tan.core.flow_d_sectors import halt_failed
from tan.core.jlink_output import savebin_done
from tan.core.jlink_read_script import Only
from tan.envelope import Issue
from tan.exit_codes import ExitCode


def _size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _publish(staged: str, req: pd.DumpRequest) -> str:
    """Copy the checked dump next to `req.out`, then rename it into place; its SHA-256.
    Raises `FileExistsError` when the target appeared meanwhile and `--force` was not given,
    or another `OSError`; the copy is removed either way."""
    part = f"{req.out}.tan-part-{os.getpid()}"
    digest = hashlib.sha256()
    try:
        with open(staged, "rb") as src, open(part, "wb") as dst:
            for chunk in iter(lambda: src.read(1 << 20), b""):
                digest.update(chunk)
                dst.write(chunk)
        if not req.force and os.path.lexists(req.out):
            raise FileExistsError(pd.exists_message(req.out))
        os.replace(part, req.out)
    finally:
        fc._unlink(part)
    return digest.hexdigest()


def dump(run: pc._Run, req: pd.DumpRequest) -> pc._Result:
    """The attached session, its checks, then the file."""
    refused = halts.halt_precheck(run) if req.halt else None
    if refused:
        return refused
    if run.taken.line:
        flash_stopped.say(f"probe dump: {run.taken.line}")
    bad = pc.read_gate(run)
    if bad:  # nothing attached
        return pc._stop(run, bad)
    directory = tempfile.mkdtemp(prefix="tan-dump-")
    try:
        into = _dump_halted if req.halt else _dump_live
        return into(run, req, os.path.join(directory, "region.bin"))
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _session(run: pc._Run, req: pd.DumpRequest, staged: str, script: str,
             options: tuple[str, ...], **job: Any) -> js.SessionResult:
    speed = int(run.options[run.options.index("-speed") + 1])
    return pc.session(
        run, "dump", script, options=options,
        timeout_s=pd.dump_timeout_s(req.length, speed, fc._FLASH_TIMEOUT_S),
        work_s=pd.dump_timeout_s(req.length, speed, 0.0),
        prepare=lambda: fc._unlink(staged),  # never publish what a failed try left behind
        **job)


def _not_whole(req: pd.DumpRequest, staged: str, res: js.SessionResult) -> str | None:
    """The message when the session ended well but the file is not proven to be the whole region.
    J-Link's own word for the `savebin` is needed in both ways to read. With a halt nothing else tells an
    error whose text tan does not know. Without one there is `-ExitOnError 1`, but V9.74 goes on
    after a failed `h` in spite of it (`flow_d_halt`), so tan does not rely on it here either."""
    why = ("J-Link could not read the memory" if res.facts.memory_error or res.facts.core_error
           else pd.size_problem(req.length, _size(staged)))
    if not why and not savebin_done(probe_live.transcript(res), req.address, req.length):
        why = "J-Link did not confirm that it read the whole region"
    return why and f"the dump failed: {why}; {req.out} was not written"


def _dump_live(run: pc._Run, req: pd.DumpRequest, staged: str) -> pc._Result:
    script = live.with_samples(run.pre, pd.dump_script(run.pre, staged, req.address, req.length))
    res = _session(run, req, staged, script, pd.dump_options(run.options))
    if not res.ok:
        return pc.session_failed(run, res, f"{req.out} was not written, the dump failed", read=True)
    problem = _not_whole(req, staged, res)
    if problem:
        return pc.fail(run, problem, res.facts.attached)
    bad = pc.attach_issue(run, res.facts)
    if bad:  # the bytes may belong to another board or core
        return pc._stop(run, bad)
    doubt = probe_live.look(run, "dump", res)
    if doubt:
        return pc._stop(run, Issue("probe.dump-unreliable", "error", live.dump_refused(
            req.out, doubt, probe_live.halt_option(run, res, short=True))))
    return _save(run, req, staged)


@dataclass(frozen=True)
class _StateTry:
    """One try of `_runs_before`."""

    res: js.SessionResult
    tries: int
    #: the wrong board or core
    bad: Issue | None = None
    dhcsr: Sequence[int] = ()
    #: nothing else is wrong than a value that is no real one
    again: bool = False


def _read_state(run: pc._Run) -> _StateTry:
    """The session in front of the halt, again when only a value of DHCSR was no real one."""
    done: list[_StateTry] = []

    def once(tries: int) -> _StateTry:
        res = pc.session(
            run, "state", pr.state_script(run.pre), before=done[-1].res if done else None,
            first_try=1 + sum(a.session == "state" for a in run.jlink.attempts))
        if done and res is done[-1].res:  # no time was left for this try
            return replace(done[-1], again=False)
        if not res.ok:
            return _StateTry(res, tries)
        bad = halts.halt_gate(run, res, "state")
        read = dhcsr.samples(probe_live.transcript(res))
        clean = bad is None and res.stopped and not any(f.reset_fallback for f in res.seen)
        done.append(_StateTry(res, tries, bad, read, again=(
            clean and len(read) >= pr.STATE_SAMPLES and not all(map(live.plausible, read)))))
        return done[-1]

    return jr.tried(Only.READS, once, lambda last: js.Again.NO_STATE if last.again else None)


def _naming(bad: Issue, again: str) -> Issue:
    """`bad` with the reason for the tries before, when its message does not have it yet."""
    if not again or again in bad.message:
        return bad
    return replace(bad, message=f"{bad.message.rstrip('.')}. Before this, {again}.")


def _runs_before(run: pc._Run, req: pd.DumpRequest) -> bool | pc._Result:
    """Is it the right core, and does it run, so that tan starts it again? A lockup or a reset is no reason
    to stop here: they are why the user halts the core."""
    last = _read_state(run)
    bad = last.bad if last.res.ok else pc.session_issue(run, last.res, "the state read failed", True)
    if bad:
        return pc._stop(run, _naming(bad, pd.no_state(last.tries - 1, last.tries) if last.tries > 1 else ""))
    before, tries = last.dhcsr, last.tries
    resume = pr.resume_after(before) if all(map(live.plausible, before)) else None
    run.report["state"] = {"dhcsr": [pr.decode_dhcsr(v) for v in before], "resume": resume,
                           **({"tries": tries} if tries > 1 else {})}
    if resume is None:
        return pc.fail(run, f"{pd.no_state(tries, tries)}, so tan does not know whether "
                            f"the core runs. tan did not halt it, and {req.out} was not written")
    if tries > 1:
        run.issues.append(Issue("probe.jlink-retried", "info", (
            f"{pd.no_state(tries - 1, tries)}, so tan ran the state session again ({tries} tries in all)")))
    return resume


@dataclass(frozen=True)
class _HaltTry:
    """One try of `_dump_halted`."""

    res: js.SessionResult
    tries: int
    #: in this one, only the halt failed
    no_halt: bool
    #: in how many of them
    failed: int


def _only_the_halt_failed(run: pc._Run, res: js.SessionResult) -> bool:
    """J-Link ended, reset nothing, was attached to the right core, and shows that this core ran before
    the `go`. After that line it always runs. A core that was reset while it stood still is another
    failure: a watchdog does the same again."""
    if (res.outcome not in (js.Outcome.OK, js.Outcome.FAILED) or res.cause is not None or res.refused
            or not res.stopped or any(f.reset_fallback for f in res.seen)):
        return False
    held = pd.before_release(probe_live.transcript(res))
    first, *later = dhcsr.samples(held) or (0,)
    if dhcsr.proves_halt(first) and any(v != dhcsr.NO_ANSWER and v & dhcsr.S_RESET_ST for v in later):
        return False
    return halt_failed(held) and halts.halt_gate(run, res, "dump") is None


def _never_halted(last: _HaltTry) -> bool:
    """Only the halt failed, in each try, and no value of DHCSR shows a halt in the last one."""
    if last.failed != last.tries:
        return False
    held = pd.before_release(probe_live.transcript(last.res))
    return not any(map(dhcsr.proves_halt, dhcsr.samples(held)))


def _halt_and_read(run: pc._Run, req: pd.DumpRequest, staged: str, script: str) -> _HaltTry:
    """The session that halts, again when only the halt failed."""
    done: list[js.SessionResult] = []

    def once(tries: int) -> _HaltTry:
        res = _session(
            run, req, staged, script, run.options, before=done[-1] if done else None,
            first_try=1 + sum(a.session == "dump" for a in run.jlink.attempts))
        if done and res is done[-1]:  # no time was left for this try
            return _HaltTry(res, tries - 1, no_halt=False, failed=tries - 1)
        done.append(res)
        no_halt = _only_the_halt_failed(run, res)
        return _HaltTry(res, tries, no_halt, tries if no_halt else tries - 1)

    return jr.tried(Only.HALTS, once, lambda last: js.Again.NO_HALT if last.no_halt else None)


def _dump_halted(run: pc._Run, req: pd.DumpRequest, staged: str) -> pc._Result:
    resume = _runs_before(run, req)
    if not isinstance(resume, bool):
        return resume
    script = pd.halted_script(run.pre, staged, req.address, req.length, resume)
    try:
        last = _halt_and_read(run, req, staged, script)
    except (KeyboardInterrupt, SystemExit):
        flash_stopped.say(without_restart(run.jlink.guard, f"The core may still be halted; {pr.RECOVERY}."))
        raise
    res, again = last.res, pd.no_halt(last.failed, last.tries) if last.tries > 1 else ""
    after = [halts.left_halted()] if res.ok and not resume else halts.resume_issues(res, resume, reads=2)
    stopped_at_halt = not res.ok and _never_halted(last)
    if stopped_at_halt:
        after = []  # there is nothing to resume
    if again and res.outputs:  # not when tan could not start J-Link again
        _report_halt(run, res, resume, last.tries)
    if not res.ok and not stopped_at_halt:
        bad = pc.session_issue(run, res, (
            f"{req.out} was not written, the dump failed{again and f' ({again})'}"), True)
        return pc._stop(run, _naming(bad, again), *after)
    bad = halts.halt_gate(run, res, "dump") or _not_halted(run, req, last, resume, again)
    problem = _not_whole(req, staged, res)
    if not bad and problem:
        bad = Issue("probe.read-failed", "error", pc.with_stuck_port(problem, res.facts.attached))
    if not bad and again:
        run.issues.append(Issue("probe.jlink-retried", "info", (
            f"{again}, so tan ran the dump session again ({last.tries} tries in all)")))
    return pc._stop(run, _naming(bad, again), *after) if bad else _save(run, req, staged, *after)


def _report_halt(run: pc._Run, res: js.SessionResult, resume: bool, tries: int) -> tuple[str, str | None]:
    """`data.halt`; `(the output before the release, why it does not prove the halt)`."""
    text = probe_live.transcript(res)
    held = through_reads(text, 2) or text  # what follows is the release
    proof, why = halt_proof(held, reads=2)
    run.report["halt"] = {**proof, "resume": resume, **({"tries": tries} if tries > 1 else {})}
    return held, why


def _not_halted(run: pc._Run, req: pd.DumpRequest, last: _HaltTry, resume: bool, again: str) -> Issue | None:
    """Why the bytes were not proven to come from a halted core. `again`: how often the halt failed."""
    held, why = _report_halt(run, last.res, resume, last.tries)
    if why:
        return Issue("probe.halt-failed", "error",
                     f"{req.out} was not written, because the core did not stay halted during the read "
                     f"({why}{again and f'; {again}'}). Run the command again.")
    word = dhcsr.samples(held)[-1]
    if word & dhcsr.S_RESET_ST:
        return Issue("probe.dump-unreliable", "error",
                     f"{req.out} was not written, because the core was reset during the read, also while "
                     f"it was halted (DHCSR 0x{word:08X}), for example by a watchdog. Run the command again.")
    return None


def _save(run: pc._Run, req: pd.DumpRequest, staged: str, *notes: Issue) -> pc._Result:
    """The file, after every check. `notes`: what a halt left to say."""
    try:
        digest = _publish(staged, req)
    except FileExistsError as err:
        return pc._stop(run, Issue("probe.out-exists", "error", str(err)), *notes)
    except OSError as err:
        return pc._stop(run, Issue("probe.read-failed", "error", f"cannot write {req.out} ({err})"), *notes)
    run.report["dump"] = {
        "address": f"0x{req.address:08X}", "length": req.length, "path": req.out,
        "sha256": digest,
    }
    line = f"probe dump: {req.length} bytes at 0x{req.address:08X} -> {req.out} sha256={digest}"
    return pc._finish(
        run, ExitCode.SUCCESS, [line, *[f"probe dump: {i.message}" for i in notes]], *notes)
