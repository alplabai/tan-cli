# SPDX-License-Identifier: Apache-2.0
"""`tan flash --raw <file>@<addr>` -- a byte-exact MRAM sector write for bench
backup/restore (tan-cli#1446).

A bench backs MRAM up with J-Link `savebin` and must put it back byte-exact:
`he_slot0` at 0x80010000, the ATOC sector at 0x8057C000. Flow D cannot (it writes a
built image plus a signed ATOC), so this is the same J-Link part-profile path with
`loadbin ..., noreset` + `verifybin` on a halted core and nothing else -- no signing, no
SETOOLS, no reset, no `go`.

**Guards, in order:** every `--raw` is parsed and its range validated BEFORE anything is
spawned (`tan.core.raw_write`: explicit hex address, 16 KiB sector alignment, whole
sectors, inside the SKU's MRAM, no overlap), under `--dry-run` too. A real write then
needs the CLI `--confirm` and a held bench reservation (see `_reservation_refusal`), and goes through
the Flow D probe-selection guard and DPIDR preflight. tan derives no address from a name
or a map, so an ATOC/STOC is only ever written where the user said.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import shutil
import socket
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_detached, flash_watchdog, jlink_runner
from tan.commands import flash_write_guard as write_guard
from tan.commands.jlink_choice import before_a_write
from tan.commands.jlink_runner import no_jlink_words
from tan.core.flash_plan import (
    COMPARED,
    FLOW_D_METHOD,
    FlashInputs,
    FlashPlan,
    FlashPlanError,
    FlashTarget,
    RAW_CONFIRM_REMEDY,
    dpidr_preflight_unarmed,
    fa_str_checked,
    jlink_speed,
    validate_identifier,
)
from tan.core.flow_d_confirm import with_sdk_id
from tan.core.flow_d_messages import (
    CHECK_THE_CHIP, HALTED_FOR_RAW, RAW as RAW_WORDING, START_RAW,
)
from tan.core.flow_d_report import (
    NOT_VERIFIED,
    VERIFICATION_READBACK,
    dpidr_in,
    reset_failures,
    sha256_of,
)
from tan.core.jlink_binary import resolve_jlink
from tan.core.link_refusal import RAM_RUN_ONLY_METHOD
from tan.core.sector_pad import Region
from tan.core.subprocess_env import spawn_env
from tan.core.raw_write import (
    CODE_FAILED,
    CODE_INVALID,
    CODE_RESERVATION,
    RawError,
    RawSpec,
    lease_changed,
    lease_holder,
    lease_swd_path,
    parse_raw,
    planned,
    raw_script,
    swd_port_missing,
    validate_ranges,
)

METHOD = "mram_raw"
#: The bench's reservation marker: the J-Link wrapper on a shared bench only serves a
#: caller that holds the named labgrid place. tan cannot verify the lease itself, so it
#: refuses a real write when the marker is absent and reports the place it ran under.
RESERVATION_ENV = "JLINK_RUN_PLACE"
#: The reservation-enforcing J-Link wrapper, as an EXPLICIT absolute path. The marker text
#: inside a program found on PATH or in the cwd is spoofable by anything that can put a file
#: there, so the wrapper is accepted only by identity with this configured path.
WRAPPER_ENV = "TAN_JLINK_WRAPPER"
#: Optional absolute path of `labgrid-client`; otherwise only these fixed directories are
#: searched -- never `$PATH`, which a shadowing binary could front-run.
LABGRID_ENV = "TAN_LABGRID_CLIENT"
#: Per-SESSION lease (tan-cli#1457). labgrid's holder name is `<host>/<user>`, identical for
#: every session of one user, so "the place is acquired by me" cannot tell this session from
#: another. `scripts/bench/tan-lease.sh acquire <place>` records a random nonce in
#: `LEASE_DIR/<place>.lease` (0600) and prints `export TAN_LEASE_NONCE=<nonce>` for ONLY the
#: acquiring shell; the gate needs the two to match. (labgrid reservation tokens would also
#: separate sessions but only exist for `reserve`-allocated places, not for `acquire`.)
NONCE_ENV = "TAN_LEASE_NONCE"
LEASE_DIR = "~/.cache/alplab-leases"
_PLACE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_NONCE_RE = re.compile(r"[0-9a-f]{32,128}")
LABGRID_DIRS = ("~/.local/bin", "/usr/local/bin", "/usr/bin", "/bin")
#: `reservation_refusal_when_seen`: at most so many repeats, and none starts after so many seconds.
PORT_REPEATS, PORT_POLL_S, PORT_WAIT_S = 20, 0.25, 8.0


def _read_blobs(specs: list[RawSpec]) -> tuple[list[RawSpec], list[str]]:
    """Each spec with its size filled in, plus the sha256s. J-Link runs with cwd=<west topdir>,
    not tan's cwd, so the path is made absolute once here: the file hashed is then the file
    loadbin/verifybin open (tan-cli#1513)."""
    sized: list[RawSpec] = []
    digests: list[str] = []
    for spec in specs:
        path = os.path.abspath(spec.path)
        try:
            size, digest = os.path.getsize(path), sha256_of(path)
        except OSError as err:
            raise RawError(f"cannot read {path} ({err})") from err
        sized.append(RawSpec(path, spec.address, size))
        digests.append(digest)
    return sized, digests


def _own_copies(sized: list[RawSpec], digests: list[str], folder: str) -> list[RawSpec]:
    """The same files, copied to `folder`, which stays as long as J-Link may run. J-Link can read
    them when tan has ended, and the user may build again by then. The copy must still be what tan
    has reported and checked."""
    copies = []
    for spec, digest in zip(sized, digests):
        path = os.path.join(folder, f"raw-{spec.address:08X}.bin")
        shutil.copyfile(spec.path, path)
        if sha256_of(path) != digest:
            raise RawError(f"{spec.path} changed while tan prepared the write; nothing was written")
        copies.append(RawSpec(path, spec.address, spec.size))
    return copies


def run_raw_entry(target: FlashTarget, ctx: Any) -> tuple[int, Any, list[str]]:
    """Raw-write one slice's MRAM. Returns `(rc, entry, text-lines)` like `_flash_entry`."""
    kind, entry_id = target.kind, target.id
    lines: list[str] = [f"flash: {kind} '{entry_id}' -> {METHOD}"]
    report: dict[str, Any] = {}
    probe_echo: dict[str, Any] | None = None

    def entry(status: str, rc: int, message: str, **kw: Any) -> Any:
        return fc._Entry(
            kind=kind, id=entry_id, method=METHOD, status=status, rc=rc, message=message,
            probe=probe_echo, extra=report, **kw,
        )

    def fail(message: str, code: str | None = CODE_FAILED, **kw: Any) -> tuple[int, Any, list[str]]:
        text = f"{METHOD}[{entry_id}]: {message}"
        lines.append(f"  FAIL: {text}")
        return 1, entry("failed", 1, text, issue_code=code, **kw), lines

    if kind != "slice":
        return fail("only a slice's MRAM can be raw-written, not a helper MCU", CODE_INVALID)
    if not isinstance(target.flash_args, dict) and target.flash_args is not None:
        return fail("flash_args is not a mapping", CODE_INVALID)
    flash_args: Any = dict(target.flash_args or {})

    # ── the blobs: parsed, read, hashed and range-checked before anything is spawned ──
    try:
        specs = [parse_raw(raw) for raw in ctx.raw]
        sized, digests = _read_blobs(specs)
        validate_ranges(sized, *reversed(_mram_window(ctx)))
        if target.flash_method == RAM_RUN_ONLY_METHOD and "jlink_flash_device" not in flash_args:
            flash_args["jlink_flash_device"] = _flash_device(ctx)
            if flash_args["jlink_flash_device"] is None:
                raise RawError(f"the SDK metadata names no jlink_flash_device for '{ctx.sku}', so "
                               "tan cannot write its MRAM through J-Link")
        device = fa_str_checked(flash_args, "jlink_flash_device", False)
        if device is None:
            raise RawError(
                "flash_args.jlink_flash_device is required -- only the part-number J-Link device "
                "profile unlocks the MRAM loader; tan does not guess one"
            )
        validate_identifier(device, "jlink_flash_device")
    except (RawError, FlashPlanError) as err:
        return fail(str(err), CODE_INVALID)
    report["raw"] = {"writes": planned(sized, digests), "resetCommands": False, "signs": False}

    # ── J-Link: trusted binary, probe selection, parameters ──
    found = resolve_jlink(ctx.jlink_path, project_dir=ctx.project_dir)
    exe = found.path if found is not None else None
    report["jlink"] = {"binary": exe, "binarySource": found.source if found else None}
    if exe is None and not ctx.dry_run:
        return fail(no_jlink_words(ctx.jlink_path, ctx.project_dir))
    try:
        flash_args, selection, snapshot = fc._flow_d_probe_selection(flash_args, ctx)
        probe_echo = fc._probe_echo(selection, ctx)
        if selection is not None and selection.refusal_code is not None:
            refusal = before_a_write(selection, snapshot, ctx, report)
            lines.append(f"  FAIL: {refusal}")
            return (
                1,
                entry("failed", 1, refusal, probe_refusal=selection.refusal_code),
                lines,
            )
        guard = None
        if selection is not None and (selection.serial is not None or selection.visible is None):
            guard = fc._ProbeGuard(
                selection, snapshot, ctx.enumerate_probes, probe_echo,
                ctx=ctx, entry_id=entry_id, writes_to=device)
        serial = fa_str_checked(flash_args, "jlink_serial", False)
        speed = jlink_speed(flash_args)
        if serial is not None:
            validate_identifier(serial, "jlink_serial", destination=fc._JLINK_SERIAL_DESTINATION)
        flash_args = with_sdk_id(flash_args, _debug(ctx).get("expect_dpidr"), ctx.sku)
    except FlashPlanError as err:
        return fail(str(err), CODE_INVALID)

    preamble = "".join(
        [f"SelectEmuBySN {serial}\n" if serial is not None else "",
         f"si SWD\nspeed {speed}\ndevice {device}\nconnect\n"]
    )
    script = raw_script(preamble, sized)
    argv = (
        "JLinkExe", "-device", device, "-if", "SWD", "-speed", str(speed),
        "-ExitOnError", "1", "-NoGui", "1", "-CommanderScript",
    )
    report["plan"] = {"argv": list(argv), "jlinkScript": _shown(ctx, script)}
    summary = ", ".join(
        f"{w['size']} B at {w['address']} ({w['sectorSpan']['count']} sector(s))" for w in report["raw"]["writes"]
    )

    if ctx.dry_run:
        msg = f"{METHOD}[{entry_id}]: would write {summary}; no reset; nothing spawned"
        lines.append(f"  {msg}")
        return 0, entry("ok", 0, msg), lines

    # The CLI `--confirm` (or ALP_FLASH_FORCE=1) ONLY: a manifest's `flash_args.confirm`
    # is project-controlled and must never arm a raw MRAM overwrite.
    confirmed = bool(ctx.force_confirm)
    if not confirmed:
        msg = (
            f"{METHOD}[{entry_id}]: would write {summary} -- NOT written: "
            f"--confirm was not given (flash_args.confirm does not arm --raw) -- {RAW_CONFIRM_REMEDY}"
        )
        lines.append(f"  {msg}")
        return 0, entry("planned", 0, msg), lines

    place = os.environ.get(RESERVATION_ENV, "").strip()
    refusal, verified = reservation_refusal_when_seen(
        place, exe, selection.usb_path if selection is not None else None
    )
    if refusal is not None or verified is None:
        return fail(refusal or "reservation could not be verified", CODE_RESERVATION)
    # Every later spawn (guard, DPIDR preflight, write, read-back) uses exactly the path that
    # was verified here -- the env var is not read again.
    exe = verified
    report["jlink"]["binary"] = exe
    report["jlink"]["reservation"] = {
        "env": RESERVATION_ENV, "place": place, "verified": "labgrid+session-lease", "usbPath": selection.usb_path,
    }

    # ── the wrong-board guard, exactly as for a Flow D write ──
    armed = not dpidr_preflight_unarmed(FLOW_D_METHOD, flash_args, None)
    if ctx.require_dpidr and not armed:
        return fail(
            "ALP_FLASH_REQUIRE_DPIDR=1 is set and flash_args.expect_dpidr / jlink_device are "
            "not both set -- refusing to write with no wrong-board guard", CODE_INVALID,
        )
    inputs = FlashInputs(
        artefact="", flash_args=flash_args, core_id=entry_id, sku=ctx.sku,
        dry_run=False, force_confirm=ctx.force_confirm)
    plan = FlashPlan(argv=argv, ok_message="", jlink_script=script)
    return _locked_write(_Raw(
        ctx, guard, exe, entry_id, report, plan, inputs, summary, fail, entry, lines, preamble), sized)


def _shown(ctx: Any, script: str) -> list[str]:
    """The script for `plan`, with the lines of the watchdog."""
    return (fc._DISABLE_FW_UPDATE + flash_watchdog.previewed(ctx, script, "tan-sectors")).splitlines()


@dataclass(frozen=True)
class _Raw:
    """What the write of one entry needs."""

    ctx: Any
    guard: Any
    exe: str
    entry_id: str
    report: dict[str, Any]
    plan: FlashPlan
    inputs: FlashInputs
    summary: str
    fail: Callable[..., tuple[int, Any, list[str]]]
    entry: Callable[..., Any]
    lines: list[str]
    #: of the script, up to and including `connect`
    preamble: str


def _locked_write(raw: _Raw, sized: list[RawSpec]) -> tuple[int, Any, list[str]]:
    """The same lock and the same mark "J-Link may still run" as an ordinary write
    (tan-cli#1712). A `--raw` write covers whole sectors, so its record has no old data."""
    from tan.commands import flash_sector_guard as sector_guard

    def refused(
        refusal: str, code: str | None, probe_code: str | None = None,
    ) -> tuple[int, Any, list[str]]:
        tripped = raw.guard is not None and raw.guard.tripped == refusal
        return raw.fail(refusal, None if tripped or probe_code else code,
                        probe_refusal=raw.guard.tripped_code if tripped else probe_code)

    with contextlib.ExitStack() as stack:
        try:
            sectors = sector_guard.open_guard(
                raw.ctx, raw.entry_id, raw.guard, raw.exe, raw.report, stack, 0)
            facts: dict[str, Any] = {}
            refusal = write_guard.check_id(
                raw.inputs, raw.ctx, raw.guard, raw.exe, facts, raw.report, RAW_WORDING)
            if refusal is not None:
                return refused(refusal, None)
            sectors.other.hold(raw.plan, RAW_WORDING)
            refusal = write_guard.check_halt(
                raw.plan, raw.ctx, raw.guard, raw.exe, raw.entry_id, raw.report, RAW_WORDING)
            if refusal is not None:
                check = raw.report["jlink"].get("haltCheck", {})
                other = check.get("chipChanged") and check["dpidr"]  # the code of the ID check
                return refused(
                    refusal, None if other else CODE_FAILED, write_guard.probe_code(check))
            folder = sectors.scratch()
            copies = _own_copies(sized, [w["sha256"] for w in raw.report["raw"]["writes"]], folder)
            raw = replace(raw, plan=flash_watchdog.armed(
                replace(raw.plan, jlink_script=raw_script(raw.preamble, copies)), raw.ctx,
                raw.report["jlink"], folder))
            sectors.other.check()
            sectors.save_mark(
                [(Region("raw", s.address, s.size), Path(s.path).read_bytes()) for s in copies])
        except sector_guard.Refused as err:
            return refused(str(err), err.code or CODE_FAILED)
        except (RawError, FlashPlanError) as err:
            return raw.fail(str(err), CODE_INVALID)
        except OSError as err:
            return raw.fail(f"cannot copy a --raw file ({err})", CODE_INVALID)
        result = _write(raw, facts, sectors)
        sectors.settle_mark(result[0] == 0)  # not after an exception: then the mark must stay
        return result


def _write(raw: _Raw, facts: dict[str, Any], sectors: Any) -> tuple[int, Any, list[str]]:
    """Write and verify (J-Link's flash cache), no reset."""
    ctx, guard, exe, entry_id, report = raw.ctx, raw.guard, raw.exe, raw.entry_id, raw.report
    plan, fail = raw.plan, raw.fail
    outcome = flash_detached.execute(plan, sectors, None)
    transcript = f"{outcome.stdout}\n{outcome.stderr}"
    report["jlink"]["dpidr"] = facts.get("dpidr") or dpidr_in(transcript)
    report["jlink"].update(NOT_VERIFIED)
    report["jlink"]["reset"] = "not-sent"  # as for `--no-reset`
    report["jlink"]["transcriptTail"] = fc.transcript_tail(transcript)
    report["jlink"].update(
        fc._save_session_log(ctx, entry_id, "raw-write", plan.jlink_script or "", outcome))
    if guard is not None and guard.tripped:
        return fail(guard.tripped, None, probe_refusal=guard.tripped_code)
    keys = ("address", "size", "path", "sha256")
    writes = [{key: w[key] for key in keys} for w in report["raw"]["writes"]]
    verdict = write_guard.judge_write(plan, outcome, ctx, entry_id, report["jlink"])
    report["jlink"]["haltBeforeWrite"] = verdict.facts
    # A write that must not reset fails on J-Link's own report of a halt or reset failure.
    report["jlink"]["resetFailures"] = list(reset_failures(transcript))
    if not outcome.success or verdict.problem is not None or report["jlink"]["resetFailures"]:
        verdict.facts.setdefault("written", "unknown")
        return fail(write_guard.explain_failure(
            plan, outcome, verdict, ctx, writes, report, guard, exe, entry_id, RAW_WORDING),
            None if verdict.other_chip else CODE_FAILED)  # the code of the ID check

    report["jlink"].update(fc.CACHE_VERIFIED)
    message = f"{METHOD}[{entry_id}]: wrote {raw.summary}"
    compared, checked, start = f"; {COMPARED}", CHECK_THE_CHIP, ""
    if ctx.readback and not ctx.stopped_by:
        checked = ""
        failure = fc._flow_d_readback(
            plan, outcome, ctx, writes, report, guard, exe, entry_id=entry_id
        )
        if failure is not None:
            code, text = failure
            write_guard.doubt(code, report["jlink"], ctx, entry_id)
            return fail(text, code if code.startswith("flash.readback") else None,
                        probe_refusal=code[len("flash.probe-"):] if code.startswith("flash.probe-") else None)
        if report["jlink"].get("verification") == VERIFICATION_READBACK:
            compared, start = "", f"; {START_RAW}"
            checked = "; read back in a fresh J-Link session (sha256 match)"
    message += f"{compared}; no reset command was sent{checked} -- {HALTED_FOR_RAW}{start}"
    raw.lines.append(f"  ok: {message}")
    unarmed = dpidr_preflight_unarmed(FLOW_D_METHOD, raw.inputs.flash_args, None)
    return 0, raw.entry("ok", 0, message, preflight_unarmed=unarmed), raw.lines


def _platform_refusal() -> str | None:
    """`pwd`/`grp`/`getuid` and `O_NOFOLLOW` are POSIX-only, imported lazily so that
    `import tan.cli` works everywhere; the raw-write interlock needs them, so it refuses
    where they are missing rather than guessing."""
    try:
        import grp  # noqa: F401
        import pwd  # noqa: F401
    except ImportError:
        return "unsupported on this platform: the --raw reservation interlock needs POSIX pwd/grp"
    if os.name == "nt" or not hasattr(os, "getuid") or not hasattr(os, "O_NOFOLLOW"):
        return "unsupported on this platform: the --raw reservation interlock needs POSIX uid/O_NOFOLLOW"
    return None


def _current_user() -> str:
    """The account name of the real uid (never `USER`/`LOGNAME`, which the caller controls)."""
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def _private_group(gid: int) -> bool:
    """Whether `gid` is a group only the current user belongs to (a user-private group)."""
    import grp
    import pwd

    me = _current_user()
    try:
        members = set(grp.getgrgid(gid).gr_mem)
    except KeyError:
        return False
    return members <= {me} and all(u.pw_name == me for u in pwd.getpwall() if u.pw_gid == gid)


def _node_problem(node: str, st: os.stat_result) -> str | None:
    mode = st.st_mode
    sticky_dir = stat.S_ISDIR(mode) and bool(mode & stat.S_ISVTX)
    if st.st_uid not in (0, os.getuid()):
        return f"{node} is owned by uid {st.st_uid}, not root or you"
    if stat.S_ISLNK(mode):
        return None  # a symlink's own mode bits are always 0777 and mean nothing
    if mode & stat.S_IWOTH and not sticky_dir:
        return f"{node} is world-writable"
    if mode & stat.S_IWGRP and not sticky_dir and not (
        st.st_gid == os.getgid() and _private_group(st.st_gid)
    ):
        return f"{node} is group-writable by a group others belong to"
    return None


def _chain_problem(start: str) -> str | None:
    node = start
    while True:
        try:
            st = os.lstat(node)
        except OSError:
            return f"{node} cannot be inspected"
        problem = _node_problem(node, st)
        if problem:
            return problem
        parent = os.path.dirname(node)
        if parent == node:
            return None
        node = parent


def _unsafe(path: str) -> str | None:
    """Why `path` cannot be trusted as an interlock binary, or `None`. It must be absolute,
    resolve (symlinks followed) to an executable regular file outside the cwd, and BOTH chains
    -- the given path itself and its directories as written (where a symlink lives), and the
    resolved target with its parents -- must be owned by root or the current user and not
    writable by others or by a group anyone else belongs to (a sticky directory is allowed)."""
    if not os.path.isabs(path):
        return "is not an absolute path"
    real = os.path.realpath(path)
    cwd = os.path.realpath(os.getcwd())
    if real == cwd or real.startswith(cwd + os.sep):
        return "lives under the current directory"
    if not (os.path.isfile(real) and os.access(real, os.X_OK)):
        return "is not an executable file"
    return _chain_problem(os.path.abspath(path)) or _chain_problem(real)


# What the shim defaults to so `labgrid-client` finds the coordinator (bin/JLinkExe, jlink-run.sh).
_DEFAULT_COORDINATOR = "100.64.0.1:20408"
#: Interpreter-steering variables a hostile environment could use to run its own code inside
#: a Python `labgrid-client`.
_PYTHON_ENV = ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONEXECUTABLE")


def _labgrid_client() -> str | None:
    """The absolute `labgrid-client` to run: `TAN_LABGRID_CLIENT`, else the first of the fixed
    directories holding a trustworthy one. Never a `$PATH` search."""
    configured = os.environ.get(LABGRID_ENV, "").strip()
    candidates = (
        [configured] if configured
        else [os.path.join(os.path.expanduser(d), "labgrid-client") for d in LABGRID_DIRS]
    )
    for candidate in candidates:
        if os.path.exists(candidate) and _unsafe(candidate) is None:
            return os.path.realpath(candidate)
    return None


def _lease_refusal(place: str) -> tuple[str | None, str | None]:
    """Refusal text unless THIS session proves it acquired `place`: `TAN_LEASE_NONCE` is set,
    well-formed, and equals the nonce in this user's own 0600 lease file for exactly that
    place. Any missing, unreadable, mis-owned, mis-moded or mismatching piece refuses. Returns
    `(refusal, changed)`: the `changed=` recorded at acquire time, to be compared with the
    place's CURRENT labgrid `changed:` so a stale lease from an earlier acquisition is refused."""
    how = (
        f"Acquire the place from this shell with `eval \"$(scripts/bench/tan-lease.sh acquire "
        f"{place})\"` so {NONCE_ENV} and {LEASE_DIR}/{place}.lease agree; a place held by another "
        "session of the same labgrid user is not yours to write."
    )
    if not _PLACE_RE.fullmatch(place):
        return f"the place name {place!r} is not a plain labgrid place name. {how}", None
    nonce = os.environ.get(NONCE_ENV, "").strip()
    if not _NONCE_RE.fullmatch(nonce):
        return f"{NONCE_ENV} is not set to a lease nonce, so this session has not acquired {place}. {how}", None
    directory = os.path.expanduser(LEASE_DIR)
    path = os.path.join(directory, f"{place}.lease")
    # Opened with O_NOFOLLOW and judged by fstat of the OPEN descriptors: no lstat-then-open race.
    try:
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return f"there is no lease directory {directory}: this session never acquired {place} with the lease helper. {how}", None
    try:
        dst = os.fstat(dfd)
        try:
            ffd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return (
                f"there is no readable regular lease file {path} (symlinks are refused): this "
                f"session never acquired {place} with the lease helper. {how}"
            ), None
        try:
            fst = os.fstat(ffd)
            if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != os.getuid() or dst.st_mode & 0o077:
                return f"the lease directory {directory} must be a directory owned by you with mode 0700. {how}", None
            if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_mode & 0o077:
                return f"the lease file {path} must be a regular file owned by you with mode 0600. {how}", None
            with os.fdopen(ffd, encoding="utf-8", closefd=False) as fh:
                text = fh.read(4096)
        except (OSError, UnicodeDecodeError):
            return f"the lease file {path} cannot be read. {how}", None
        finally:
            os.close(ffd)
    finally:
        os.close(dfd)
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    recorded = fields.get("nonce", "")
    # Validate the file's nonce's shape too, then compare bytes in constant time.
    if (
        fields.get("place") != place
        or not _NONCE_RE.fullmatch(recorded)
        or not hmac.compare_digest(recorded.encode("ascii"), nonce.encode("ascii"))
    ):
        return (
            f"{NONCE_ENV} does not match the lease on {place} -- another session holds that lease, "
            f"not this one. {how}"
        ), None
    changed = fields.get("changed", "").strip()
    if not changed:
        return (
            f"the lease on {place} records no labgrid `changed` value, so it cannot be bound to "
            f"one acquisition. {how}"
        ), None
    return None, changed


def _reservation_refusal(
    place: str, exe: str | None, usb_path: str | None
) -> tuple[str | None, str | None]:
    """`(refusal, verified_path)`: a refusal text, or `None` plus the REAL path of the wrapper
    to spawn from here on. Fails closed on any ambiguity. Needs: the place named
    (`JLINK_RUN_PLACE`); the J-Link program tan will run IS the wrapper configured in
    `TAN_JLINK_WRAPPER` (absolute, symlink-resolved, outside the cwd, trustworthy ownership and
    modes on both chains -- a marker string in a binary found on PATH proves nothing);
    `labgrid-client` (absolute, fixed directories) reports THIS uid's host/user as the single
    holder of the place; and the probe tan selected IS the leased place's `swd` USB path."""
    need = (
        f"Needs: {RESERVATION_ENV}=<labgrid place you hold>, {WRAPPER_ENV}=<absolute path of the "
        "reservation-enforcing JLinkExe wrapper> and tan running THAT program (--jlink "
        "<that path>, or it first on PATH), --probe-usb-path <the place's swd port>, and "
        "`labgrid-client` able to reach the coordinator."
    )
    if not place:
        return f"refusing to overwrite MRAM without a held bench reservation: {RESERVATION_ENV} is not set. {need}", None
    unsupported = _platform_refusal()
    if unsupported is not None:
        return f"{unsupported}. {need}", None
    lease, leased_changed = _lease_refusal(place)
    if lease is not None:
        return lease, None
    configured = os.environ.get(WRAPPER_ENV, "").strip()
    if not configured:
        return f"{WRAPPER_ENV} is not set, so no J-Link program can be recognised as the reservation wrapper. {need}", None
    why = _unsafe(configured)
    if why is not None:
        return f"{WRAPPER_ENV}={configured}: {why}. {need}", None
    real = os.path.realpath(configured)
    if not exe or not os.path.isabs(exe) or os.path.realpath(exe) != real:
        return (
            f"the J-Link program tan would run ({exe}) is not the configured wrapper "
            f"({configured}); a raw or look-alike JLinkExe would not enforce the lease. {need}"
        ), None
    text, why_show = _labgrid_show(place)
    me = f"{socket.gethostname()}/{_current_user()}"
    holder = lease_holder(text or "")
    if holder != me:
        return (
            f"you do not hold the labgrid place {place} (acquired by: "
            f"{holder or 'nobody / not readable / ambiguous'}; you are {me}"
            + (f"; labgrid-client: {why_show}" if why_show else "")
            + f"). {need}"
        ), None
    current_changed = lease_changed(text or "")
    if current_changed is None or current_changed != leased_changed:
        return (
            f"the lease on {place} was written for an earlier acquisition (labgrid `changed:` was "
            f"{leased_changed!r}, is {current_changed or 'not reported'!r}): the place has been "
            "released/re-acquired since, so this lease is stale. Release and acquire it again "
            "with the lease helper. " + need
        ), None
    leased = lease_swd_path(text or "")
    if leased is None and usb_path is not None:
        return swd_port_missing(place), None
    if leased is None or usb_path is None or leased != usb_path:
        return (
            f"the selected probe (--probe-usb-path {usb_path or 'not given'}) is not the leased "
            f"place's swd port ({leased or 'not reported by labgrid'}) -- refusing to write to a "
            f"probe the reservation does not cover. {need}"
        ), None
    return None, real


def reservation_refusal_when_seen(
    place: str, exe: str | None, usb_path: str | None
) -> tuple[str | None, str | None]:
    """`_reservation_refusal` for a probe that tan has just chosen. A probe that restarts can leave USB after
    the choice, and labgrid sees it later than tan (tan-cli#1745). So while the port is all that is missing,
    the whole check runs again. Each other answer counts at once."""
    end = jlink_runner._clock() + PORT_WAIT_S
    for _ in range(PORT_REPEATS):
        answer = _reservation_refusal(place, exe, usb_path)
        if answer[0] != swd_port_missing(place) or jlink_runner._clock() + PORT_POLL_S > end:
            return answer
        jlink_runner._sleep(PORT_POLL_S)
    return _reservation_refusal(place, exe, usb_path)


def _labgrid_show(place: str) -> tuple[str | None, str]:
    """`(output, why)` of `labgrid-client -p <place> show`: the output, or `None` with a reason
    it could not be had."""
    client = _labgrid_client()
    if client is None:
        return None, (
            f"no trustworthy labgrid-client found (set {LABGRID_ENV}=<absolute path>, or install "
            f"it in {', '.join(LABGRID_DIRS)})"
        )
    env = spawn_env({"LG_COORDINATOR": os.environ.get("LG_COORDINATOR") or _DEFAULT_COORDINATOR})
    for name in _PYTHON_ENV:
        env.pop(name, None)
    try:
        done = subprocess.run(
            [client, "-p", place, "show"], capture_output=True, text=True, timeout=30,
            check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return None, f"could not run {client}: {err}"
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-1:] or ["no output"]
        return None, f"{client} exited {done.returncode}: {tail[0]}"
    return done.stdout, ""


def _sku_variant(ctx: Any) -> tuple[str, str, dict[str, Any]] | None:
    """`(metadata root, silicon, the SKU's own SoC variant)` from the SDK in use; the variant is
    empty when the SKU resolves to none. `None`: the metadata cannot be read."""
    from tan.commands.build_output import read_sdk_som_and_soc
    from tan.core.size import resolve_variant

    metadata_root = os.path.join(ctx.sdk_root, "metadata") if ctx.sdk_root else None
    walked = (
        read_sdk_som_and_soc(metadata_root, ctx.sku)
        if metadata_root and ctx.sku and os.path.isdir(metadata_root)
        else None
    )
    if metadata_root is None or walked is None:
        return None
    silicon, silicon_variant, variants, _soc_flash_mb, _cores = walked
    return metadata_root, silicon, resolve_variant(silicon_variant, ctx.sku, variants) or {}


def _flash_device(ctx: Any) -> str | None:
    """The J-Link MRAM device of the SKU. The manifest of a RAM-only slice leaves it out, so that
    the slice's own image is never written; `--raw` does not use that image (tan-cli#1719)."""
    return _debug(ctx).get("jlink_flash_device")


def _debug(ctx: Any) -> dict[str, Any]:
    """`debug` of the SKU's variant, which can have the chip ID too. Empty: it has none."""
    found = _sku_variant(ctx)
    debug = found[2].get("debug") if found else None
    return debug if isinstance(debug, dict) else {}


def _mram_window(ctx: Any) -> tuple[int, int]:
    """`(base, length)` of the SKU's MRAM from the SoC metadata of the SDK in use: the SoC
    document's `soc_flash_base` and the SKU's OWN variant `mram_mb` (E3 ships 1.5 MB and
    5.5 MB parts, so there is no family fallback). Refuses -- never guesses -- when the SDK
    metadata, the variant or either number cannot be read."""
    found = _sku_variant(ctx)
    if found is None:
        raise RawError(
            f"cannot bound the write: no readable SoM preset / SoC metadata for '{ctx.sku}' "
            f"under {ctx.sdk_root} -- refusing to guess the MRAM window"
        )
    metadata_root, silicon, variant = found
    mb = variant.get("mram_mb")
    if not isinstance(mb, (int, float)) or isinstance(mb, bool) or mb <= 0:
        raise RawError(
            f"cannot bound the write: '{ctx.sku}' does not resolve to a SoC variant that states "
            "mram_mb (a family default would be wrong, e.g. E3 has 1.5 MB parts) -- refusing"
        )
    parts = silicon.split(":")
    try:
        with open(os.path.join(metadata_root, "socs", *parts[:2], f"{parts[2]}.json"), encoding="utf-8") as fh:
            base = json.load(fh).get("soc_flash_base")
    except (OSError, ValueError, IndexError):
        base = None
    if not isinstance(base, int) or isinstance(base, bool) or base <= 0:
        raise RawError(
            f"cannot bound the write: the SoC document for '{ctx.sku}' states no soc_flash_base "
            "-- refusing to assume the MRAM base"
        )
    return base, int(mb * 1024 * 1024)
