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
`tan probe regs`, and the proof of the halt is the one of `tan flash` (`flow_d_halt.halt_proof`)."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile

from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped, probe_live
from tan.commands import probe_cmd as pc
from tan.commands import probe_regs as halts
from tan.core import dhcsr
from tan.core import jlink_session as js
from tan.core import probe_dump as pd
from tan.core import probe_live as live
from tan.core import probe_regs as pr
from tan.core.flow_d_halt import halt_proof, through_reads
from tan.core.jlink_output import savebin_done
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
             options: tuple[str, ...]) -> js.SessionResult:
    speed = int(run.options[run.options.index("-speed") + 1])
    return pc.session(
        run, "dump", script, options=options,
        timeout_s=pd.dump_timeout_s(req.length, speed, fc._FLASH_TIMEOUT_S),
        work_s=pd.dump_timeout_s(req.length, speed, 0.0),
        prepare=lambda: fc._unlink(staged),  # never publish what a crashed try left behind
    )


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


def _runs_before(run: pc._Run, req: pd.DumpRequest) -> bool | pc._Result:
    """The session in front of the halt: the right core, and whether it runs, so that tan starts it
    again. A lockup or a reset is no reason to stop here: they are why the user halts the core."""
    res = pc.session(run, "state", pr.state_script(run.pre))
    if not res.ok:
        return pc.session_failed(run, res, "the state read failed", read=True)
    bad = halts.halt_gate(run, res, "state")
    if bad:
        return pc._stop(run, bad)
    before = dhcsr.samples(probe_live.transcript(res))
    resume = pr.resume_after(before) if all(map(live.plausible, before)) else None
    run.report["state"] = {"dhcsr": [pr.decode_dhcsr(v) for v in before], "resume": resume}
    if resume is None:
        return pc.fail(run, "DHCSR (0xE000EDF0) could not be read twice, so tan does not know whether "
                            f"the core runs. tan did not halt it, and {req.out} was not written")
    return resume


def _dump_halted(run: pc._Run, req: pd.DumpRequest, staged: str) -> pc._Result:
    resume = _runs_before(run, req)
    if not isinstance(resume, bool):
        return resume
    script = pd.halted_script(run.pre, staged, req.address, req.length, resume)
    try:
        res = _session(run, req, staged, script, run.options)
    except (KeyboardInterrupt, SystemExit):
        flash_stopped.say(f"The core may still be halted; {pr.RECOVERY}.")
        raise
    after = [halts.left_halted(run)] if res.ok and not resume else halts.resume_issues(res, resume, reads=2)
    if not res.ok:
        return pc._stop(run, pc.session_issue(
            run, res, f"{req.out} was not written, the dump failed", True), *after)
    bad = halts.halt_gate(run, res, "dump") or _not_halted(run, req, res, resume)
    problem = _not_whole(req, staged, res)
    if not bad and problem:
        bad = Issue("probe.read-failed", "error", pc.with_stuck_port(problem, res.facts.attached))
    return pc._stop(run, bad, *after) if bad else _save(run, req, staged, *after)


def _not_halted(run: pc._Run, req: pd.DumpRequest, res: js.SessionResult, resume: bool) -> Issue | None:
    """Why the bytes were not proven to come from a halted core. Fills `data.halt`."""
    text = probe_live.transcript(res)
    held = through_reads(text, 2) or text  # what follows is the release
    proof, why = halt_proof(held, reads=2)
    run.report["halt"] = {**proof, "resume": resume}
    if why:
        return Issue("probe.halt-failed", "error",
                     f"{req.out} was not written, because the core did not stay halted during the read "
                     f"({why}). Run the command again.")
    last = dhcsr.samples(held)[-1]
    if last & dhcsr.S_RESET_ST:
        return Issue("probe.dump-unreliable", "error",
                     f"{req.out} was not written, because the core was reset during the read, also while "
                     f"it was halted (DHCSR 0x{last:08X}), for example by a watchdog. Run the command again.")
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
