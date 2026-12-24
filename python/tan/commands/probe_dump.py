# SPDX-License-Identifier: Apache-2.0
"""`tan probe dump ADDR LENGTH --out FILE` (tan-cli#1670): save a memory region to a file.

The probe selection, the SW-DP ID and core checks and the transcript are `tan probe read`'s
(`tan.commands.probe_cmd`). J-Link writes into a directory tan owns; the user's file appears
only after the session succeeded, its banner named the expected board and core, and the file
has the full length. A failed dump therefore leaves no partial file, and an existing file
stays as it was."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile

from tan.commands import flash_cmd as fc
from tan.commands import probe_cmd as pc
from tan.core import probe_dump as pd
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
    bad = pc.read_gate(run)
    if bad:  # nothing attached
        return pc._stop(run, bad)
    directory = tempfile.mkdtemp(prefix="tan-dump-")
    try:
        return _dump_into(run, req, os.path.join(directory, "region.bin"))
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _dump_into(run: pc._Run, req: pd.DumpRequest, staged: str) -> pc._Result:
    speed = int(run.options[run.options.index("-speed") + 1])
    script = pd.dump_script(run.pre, staged, req.address, req.length)
    res = pc.session(
        run, "dump", script, options=pd.dump_options(run.options),
        timeout_s=pd.dump_timeout_s(req.length, speed, fc._FLASH_TIMEOUT_S),
        work_s=pd.dump_timeout_s(req.length, speed, 0.0),
        prepare=lambda: fc._unlink(staged),  # never publish what a crashed try left behind
    )
    if not res.ok:
        return pc.session_failed(run, res, f"{req.out} was not written, the dump failed", read=True)
    problem = ("J-Link could not read the memory" if res.facts.memory_error or res.facts.core_error
               else pd.size_problem(req.length, _size(staged)))
    if problem:
        return pc.fail(run, f"the dump failed: {problem}; {req.out} was not written",
                       res.facts.attached)
    bad = pc.attach_issue(run, res.facts)
    if bad:  # the bytes may belong to another board or core
        return pc._stop(run, bad)
    try:
        digest = _publish(staged, req)
    except FileExistsError as err:
        return pc._stop(run, Issue("probe.out-exists", "error", str(err)))
    except OSError as err:
        return pc.fail(run, f"cannot write {req.out} ({err})")
    run.report["dump"] = {
        "address": f"0x{req.address:08X}", "length": req.length, "path": req.out,
        "sha256": digest,
    }
    line = f"probe dump: {req.length} bytes at 0x{req.address:08X} -> {req.out} sha256={digest}"
    return pc._finish(run, ExitCode.SUCCESS, [line])
