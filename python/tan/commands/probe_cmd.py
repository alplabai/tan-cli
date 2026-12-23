# SPDX-License-Identifier: Apache-2.0
"""`tan probe <identify|read|dump|regs>` -- J-Link probes (tan-cli#1406, #1642, #1670).

The AEN bench dogfood needed raw `JLinkExe` for two read-only questions; this is
that, going through the machinery `tan flash --ram` already uses: the trusted
J-Link binary (`resolve_jlink`), the probe-selection guard
(`--probe-usb-path` / `--probe-serial`, the `ShowEmuList` TOCTOU check that is
what the board-farm `JLINK_RUN_PLACE` shim hooks), `flash_cmd._execute` ->
`_spawn_jlink`, and the `--ram` attach check's own scripts. No verb writes or
resets, and `identify` / `read` / `dump` (`probe_dump`) send no halt: see `tan.core.probe_plan` for the
script rules. `identify` reads the DPIDR at DP level and attaches no CPU unless
`--attach` is given, because a failed attach makes J-Link fall back to connect
under reset on its own (tan-cli#1606).
`regs` (tan-cli#1642) is the one verb that halts: it gates the halt on a no-halt
session's banner, then halts, reads and resumes (`tan.core.probe_regs`).

Flat verb command (like `tan sdk`): an unknown verb gets a real coded envelope,
not a parser-level usage error.
"""
from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import typer

from tan.commands import flash_cmd as fc
from tan.commands import flash_ram as fr
from tan.commands.build_output import resolve_metadata_sdk_root
from tan.core import probe_plan as pp
from tan.core import probe_regs as pr
from tan.core.dp_id import _dp_id_value
from tan.core.probe_dump import CODE_OUT_EXISTS, DumpRequest, memory_target
from tan.core.system_manifest import effective_build_root, find_manifest
from tan.core.flash_plan import (
    _DEFAULT_JLINK_SPEED,
    FlashPlan,
    FlashPlanError,
    parse_system_manifest,
    fa_int_checked,
    fa_str,
    fa_str_checked,
    validate_identifier,
)
from tan.core.global_flags import accept_global_flags
from tan.core.jlink_binary import ENV_OVERRIDE as JLINK_ENV, resolve_jlink
from tan.core.ram_load_check import attach_reset_marker
from tan.core.ram_run import (
    RamRunError,
    ap_verdict,
    attached_core,
    check_session,
    core_check,
    parse_mem32,
)
from tan.envelope import Envelope, Issue
from tan.exit_codes import ExitCode
from tan.output_format import FORMAT_HELP, OutputFormat, resolve_format

COMMAND = "probe"
VERBS = ("identify", "read", "dump", "regs")
_SCHEMA_VERSION = fc._DATA_SCHEMA_VERSION  # the string "1", like every other command
_SCRIPT_PREFIX = "tan-probe-"
_GUARD_SCRIPT = (fc._DISABLE_FW_UPDATE + "ShowEmuList\nexit\n").splitlines()
#: The DP-only identify session's argv (tan-cli#1606): no `-device`, `-if` or `-speed`, so
#: nothing on the command line can lead J-Link into a CPU attach; the script sets SWD and
#: the speed. The same shape `tan reset` and the probe guard spawn.
_DP_ARGV = ("JLinkExe", "-NoGui", "1", "-CommanderScript")
_Result = tuple[ExitCode, dict[str, Any], list[Issue], list[str]]


@dataclass
class _Run:
    """Everything one verb needs, resolved once by `_prepare`."""

    verb: str
    core: str | None
    build_root: str
    exe: str
    pre: list[str]
    argv: tuple[str, ...]
    guard: Any
    echo: dict[str, Any] | None
    expected: str | None
    selected_id: str | None
    report: dict[str, Any]
    issues: list[Issue] = field(default_factory=list)
    log: list[str] = field(default_factory=list)
    attach: bool = False
    #: `(session, how it ended)` when JLinkExe ended with no target output, retry included
    crashed: tuple[str, str] | None = None
    #: a session's time limit when the default is too short (a large `dump`)
    timeout_s: float | None = None


def _body(verb: str, report: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"schemaVersion": _SCHEMA_VERSION, "verb": verb, **(report or {})}


def _refuse(verb, issue, data=None, rc=ExitCode.RUNTIME_FAILURE) -> _Result:
    return rc, _body(verb, data), [issue], [f"probe {verb}: {issue.message}"]


def _arg_issue(err: pp.ProbeArgError) -> Issue:
    if err.code == pp.CODE_READ_TOO_LARGE:
        return Issue("probe.read-too-large", "error", str(err))
    if err.code == pp.CODE_READ_UNSAFE_REGION:
        return Issue("probe.read-unsafe-region", "error", str(err))
    if err.code == CODE_OUT_EXISTS:
        return Issue("probe.out-exists", "error", str(err))
    return Issue("probe.bad-argument", "error", str(err))


def _load_slices(
    build_root: str,
) -> tuple[list[tuple[str, dict]], bool, Issue | None, tuple[str, str | None]]:
    """`(slices, manifest present, warning, (sku, hw_info.silicon))`. An existing but unusable
    manifest is a `probe.manifest-unusable` warning: the comparison it would have armed is
    skipped."""
    path = find_manifest(build_root, fc._is_file)
    if not fc._is_file(path):
        return [], False, None, ("", None)
    try:
        manifest = parse_system_manifest(fc._read(path))
    except Exception as err:  # noqa: BLE001 -- a broken manifest only loses the comparison
        return [], True, Issue(
            "probe.manifest-unusable", "warning",
            f"{path} exists but is not usable ({type(err).__name__}: {err}); the expect_dpidr "
            "comparison and the manifest's probe settings were skipped",
        ), ("", None)
    slices = [(sl.core_id, sl.flash_args) for sl in manifest.slices]
    return slices, True, None, (manifest.sku, manifest.silicon)


def _attach_params(
    flash_args: dict[str, Any], jlink_report: dict[str, Any], ap_addr: int | None = None
):
    """`(preamble, speed, expect_dpidr)` from the selected slice's flash_args; echoes a
    `jlink_device` substitution into the report."""
    serial = fa_str_checked(flash_args, "jlink_serial", False)
    wanted = fa_str(flash_args, "jlink_device") or pp.DEFAULT_DEVICE
    validate_identifier(wanted, "jlink_device", destination="a J-Link Commander script line")
    device = wanted if wanted.startswith("Cortex-") else pp.DEFAULT_DEVICE
    jlink_report["device"] = device
    if device != wanted:  # the part profile is a flash loader, not a read attach
        jlink_report["deviceSubstitutedFrom"] = wanted
    speed = fa_int_checked(flash_args, "jlink_speed") or _DEFAULT_JLINK_SPEED
    if serial is not None:
        validate_identifier(serial, "jlink_serial", destination=fc._JLINK_SERIAL_DESTINATION)
    return pp.make_preamble(serial, speed, device, ap_addr), speed, fa_str(flash_args, "expect_dpidr")


def _ap_pin(core: str | None, where: tuple[str, str | None], part: tuple[str, str | None],
            present: bool) -> tuple[int | None, dict | None]:
    """`(address, report)` of the E8 access-port pin for `core` (tan-cli#1641, `pp.ap_pin`):
    from the manifest's part (`pp.manifest_part`), from the core name only when there is no
    manifest. `where` is `(project dir, --sdk-root)`, `part` the manifest's `(sku,
    hw_info.silicon)`. `report` is `None` with no claimed core; its `address` is `None` when
    J-Link scans. Raises `pp.PartConflict`."""
    if core not in pp.CORES:
        return None, None
    silicon = None
    if present:
        sdk = resolve_metadata_sdk_root(where[1], where[0])
        found = fr.silicon_for(str(sdk) if sdk else None, part[0])
        silicon = pp.manifest_part(part[0], found, part[1])
    addr, source = pp.ap_pin(core, silicon, present)
    return addr, {"address": None if addr is None else f"0x{addr:08X}", "source": source,
                  "silicon": silicon}


def _prepare_issue(err: Exception) -> Issue:
    if isinstance(err, pp.PartConflict):
        return Issue("probe.part-conflict", "error", str(err))
    return Issue("probe.failed", "error", str(err))


def _prepare(
    verb, core, build_root, probe_serial, probe_usb_path, jlink_path, project_dir, enumerate_probes,
    sdk_root=None,
) -> _Run | _Result:
    slices, present, warning, part = _load_slices(build_root)
    build_root = effective_build_root(build_root, fc._is_file)
    flash_args, selected_id, ambiguity, note = pp.select_slice(slices, core)
    report: dict[str, Any] = {
        "core": core, "buildRoot": build_root, "writes": False, "manifestPresent": present,
    }
    warn = [warning] if warning else []
    warn += [Issue("probe.no-manifest", "info", note)] if note else []
    if ambiguity:
        return _refuse(verb, Issue("probe.failed", "error", ambiguity), report)
    found = resolve_jlink(jlink_path, project_dir=project_dir)
    exe = found.path if found is not None else None
    report["jlink"] = {"binary": exe, "binarySource": found.source if found else None}
    if exe is None:
        return _refuse(verb, Issue("probe.failed", "error", fc._no_jlink_message(jlink_path, project_dir)), report)
    ctx = fc._Context(
        sku="", build_root=build_root, sdk_root="", dry_run=False, skip_missing_tools=False,
        force_confirm=False, capture=True, probe_serial=probe_serial,
        probe_usb_path=probe_usb_path, project_dir=project_dir, jlink_path=jlink_path,
        **({"enumerate_probes": enumerate_probes} if enumerate_probes is not None else {}),
    )
    try:
        flash_args, selection, snapshot = fc._flow_d_probe_selection(flash_args, ctx)
        echo = fc._probe_echo(selection, ctx)
        if selection is not None and selection.refusal_code is not None:
            data = {**report, **({"probe": echo} if echo else {})}
            issue = Issue(f"flash.probe-{selection.refusal_code}", "error", selection.refusal or "")
            return _refuse(verb, issue, data)
        guard = None
        if selection is not None and (selection.serial is not None or selection.visible is None):
            guard = fc._ProbeGuard(selection, snapshot, ctx.enumerate_probes, echo,
                                   script_prefix=_SCRIPT_PREFIX, jlink_source=found.source if found else None)
        ap_addr, report["apPin"] = _ap_pin((core or selected_id), (project_dir, sdk_root), part,
                                           present)
        pre, speed, expected = _attach_params(flash_args, report["jlink"], ap_addr)
    except (FlashPlanError, RamRunError, pp.PartConflict) as err:
        return _refuse(verb, _prepare_issue(err), report)
    if echo:
        report["probe"] = echo
    report["guard"] = {"script": _GUARD_SCRIPT, "runsBeforeEachSession": guard is not None,
                       "note": "the probe-pin verification, spawned before each session below"}
    argv = ("JLinkExe", "-device", report["jlink"]["device"], "-if", "SWD", "-speed", str(speed),
            "-NoGui", "1", "-CommanderScript")
    run = _Run(verb, core, build_root, exe, pre, argv, guard, echo, expected, selected_id, report)
    run.issues.extend(warn)
    return run


def _guard_mark(run: _Run) -> int:
    """Arm the guard's `ShowEmuList` recording; the number of listings so far."""
    if run.guard is None:
        return 0
    if run.guard.listings is None:
        run.guard.listings = []
    return len(run.guard.listings)


def _log_guard(run: _Run, label: str, start: int) -> None:
    """Each probe-pin verification spawned for this session goes into the transcript,
    ahead of the session itself (tan-cli#1606: the saved log used to omit them)."""
    for script, out in (run.guard.listings[start:] if run.guard is not None else []):
        run.log.append(f"## guard before {label}: ShowEmuList script (exactly as sent)\n"
                       f"{fc._DISABLE_FW_UPDATE + script}\n## stdout\n{out.stdout}\n"
                       f"## stderr\n{out.stderr}\n")


def _spawn(run: _Run, label: str, script: str, argv: tuple[str, ...] | None) -> tuple[Any, str]:
    """One JLinkExe spawn (behind the probe guard); the script and its output are logged."""
    start = _guard_mark(run)
    out = fc._execute(
        FlashPlan(argv=argv or run.argv, ok_message="", jlink_script=script),
        True, None, None, run.guard, jlink_exe=run.exe, script_prefix=_SCRIPT_PREFIX,
        timeout_s=run.timeout_s,
    )
    _log_guard(run, label, start)
    run.log.append(f"## {label} script (exactly as sent)\n{fc._DISABLE_FW_UPDATE + script}\n"
                   f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n")
    return out, f"{out.stdout}\n{out.stderr}"


def _session(run: _Run, label: str, script: str, argv: tuple[str, ...] | None = None
             ) -> tuple[str, str | None]:
    """Spawn one read-only session. `(transcript, problem)`; the text sent and the
    output go to the run's transcript. A J-Link fallback to connect-under-reset is
    reported as `probe.connect-under-reset`, never passed over."""
    sent = fc._DISABLE_FW_UPDATE + script
    run.report.setdefault("scripts", {})[label] = sent.splitlines()
    out, text = _spawn(run, label, script, argv)
    tripped = run.guard is not None and run.guard.tripped
    if not out.success and not tripped and pr.crashed_before_target(text):
        run.issues.append(Issue(
            "probe.jlink-retried", "info",
            f"JLinkExe {pr.abnormal_exit(text, out.returncode)} in the {label} session; "
            f"{pr.NO_TARGET_OUTPUT}. tan retried it once (the same script)"))
        out, text = _spawn(run, f"{label} (retry)", script, argv)
        if not out.success and pr.crashed_before_target(text):
            run.crashed = (label, pr.abnormal_exit(text, out.returncode))
    marker = attach_reset_marker(text)
    if marker:
        run.issues.append(Issue(
            "probe.connect-under-reset", "warning",
            f"the {label} session's CPU attach failed and J-Link fell back to connect under "
            f"reset, which can pulse nRESET: {marker!r}"))
    if run.guard is not None and run.guard.tripped:
        return text, run.guard.tripped
    problem = None if out.success else (fc._capture_tail(out) or "J-Link failed")
    return text, problem or check_session(text, loadbin=False)


def _cache_log_dir() -> str:
    """One stable directory for transcripts when there is no build root, so nothing
    accumulates in fresh temp dirs: `$XDG_CACHE_HOME/tan/probe-logs`, else
    `~/.cache/tan/probe-logs` (`_write_transcript` prunes the oldest)."""
    root = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(root, "tan", "probe-logs")


def _save_log(run: _Run) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    name = re.sub(r"[^A-Za-z0-9._-]", "_", f"probe-{run.verb}-{stamp}.log")
    base = os.path.join(run.build_root, "flash-logs") if os.path.isdir(run.build_root) else None
    try:
        directory = base or _cache_log_dir()
        run.report["transcriptPath"] = fc._write_transcript(
            os.path.join(directory, name), f"# tan probe {run.verb}\n" + "".join(run.log)
        )
    except OSError as err:
        run.report["transcriptPath"] = None
        run.report["transcriptError"] = str(err)


def _finish(run: _Run, rc: ExitCode, lines: list[str], *more: Issue) -> _Result:
    if run.echo is not None and "identity" in run.report:
        run.report["identity"]["isolation"] = run.echo.get("isolation")
    run.issues.extend(more)
    if run.log:
        _save_log(run)
    else:  # refused before any spawn: no guard ran and there is no transcript to point at
        run.report.pop("guard", None)
    return rc, _body(run.verb, run.report), run.issues, lines


def _fail(run: _Run, message: str, *, read: bool = False) -> _Result:
    issue = _problem_issue(run, message, read)
    return _finish(run, ExitCode.RUNTIME_FAILURE, [f"probe {run.verb}: {issue.message}"], issue)


def _problem_issue(run: _Run, message: str, read: bool) -> Issue:
    if run.guard is not None and run.guard.tripped:
        return Issue(f"flash.probe-{run.guard.tripped_code}", "error", run.guard.tripped)
    if run.crashed:
        label, how = run.crashed
        return Issue("probe.jlink-crashed", "error", (
            f"JLinkExe {how} in the {label} session, as on the first try; "
            f"{pr.NO_TARGET_OUTPUT} (see transcriptPath)"))
    return (Issue("probe.read-failed", "error", message) if read
            else Issue("probe.failed", "error", message))


def _dpidr_issue(state: str, expected: str | None, dpidr: str | None,
                 why: str = "manifest expect_dpidr") -> Issue:
    if state == "unread":
        return Issue("probe.dpidr-unread", "error",
                     "J-Link reported no SW-DP ID (nothing read, or 0x00000000/0xFFFFFFFF: "
                     "no SW-DP answered)")
    return Issue(
        "probe.dpidr-mismatch", "error",
        f"expected SW-DP IDR {expected} ({why}) but the probe reported "
        f"{dpidr}: a different board is attached",
    )


def _pin_source(run: _Run) -> str | None:
    return (run.report.get("apPin") or {}).get("source")


def _core_issue(run: _Run, message: str) -> Issue:
    """A core refusal; it names `--build-root` / `--sdk-root` when the AP pin rested on the
    core name or no pin was made for an unresolved part."""
    return Issue("probe.core-mismatch", "error", message + pp.pin_hint(_pin_source(run)))


def _gate_dpidr(run: _Run) -> str | None:
    """The SW-DP ID a gated run requires: the manifest's `expect_dpidr`, else the AEN's
    (`pp.needs_dp_gate`); `None` when the run is not gated."""
    claim = pp.claimed_core(run.core, run.selected_id)
    if not pp.needs_dp_gate(run.verb, claim, _pin_source(run)):
        return run.expected
    return run.expected or f"0x{pp.AEN_DPIDR:08X}"


def _gate_why(run: _Run) -> str:
    if run.expected:
        return "manifest expect_dpidr"
    return ("the Alif Ensemble SW-DP, required at DP level before a core-name or HP "
            "access-port pin attaches and before `regs` halts anything")


def _dp_gate(run: _Run) -> Issue | None:
    """A DP-level SW-DP read with no CPU attach (tan-cli#1642 review), run before any
    `connect` of a gated run: a different board, or no board, refuses with nothing attached."""
    text, problem = _session(run, "dpGate", pp.dp_script(run.pre), _DP_ARGV)
    if problem:
        return _problem_issue(run, f"the DP-level DPIDR read failed: {problem}", False)
    dpidr, want = pp.parse_dp_read(text), _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    run.report["dpGate"] = {"dpidr": dpidr, "required": want, "match": state is None}
    return _dpidr_issue(state, want, dpidr, _gate_why(run)) if state else None


def _identify(run: _Run) -> _Result:
    """Session 1 reads the DPIDR at DP level, attaching no CPU. Only `--attach` goes on to
    `connect` (and, for an HE attach, the ITCM corroboration), which can reset the target."""
    text, problem = _session(run, "dpidr", pp.dp_script(run.pre), _DP_ARGV)
    if problem:
        return _fail(run, f"the DPIDR read failed: {problem}")
    dpidr = pp.parse_dp_read(text)
    want = _gate_dpidr(run) if run.attach else run.expected  # an --attach pin is gated
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    ident = {
        "dpidr": dpidr, "expectedDpidr": want,
        "dpidrMatch": None if not want or dpidr is None else state is None,
        "apAddr": None, "cpuid": None, "core": "not-checked", "itcmVerdict": "not-checked",
        "apVerdict": "not-checked", "attached": None, "isolation": None,
        "mode": "attach" if run.attach else "dp-only", "mayReset": run.attach,
    }
    run.report["identity"] = ident
    if state:  # C: nothing else runs against a board that is not the expected one
        issue = _dpidr_issue(state, want, dpidr, _gate_why(run))
        return _finish(run, ExitCode.RUNTIME_FAILURE, [f"probe identify: {issue.message}"], issue)
    if not run.attach:
        return _dp_only_result(run, ident)
    text, problem = _session(run, "attach", pp.identity_script(run.pre))
    if problem:
        return _fail(run, f"the CPU attach failed: {problem}")
    return _attached_result(run, ident, attached_core(text))


def _manifest_note(run: _Run) -> list[Issue]:
    """The match was skipped only when the DPIDR was compared with nothing: a gated run
    compares it with the Ensemble's ID even without a manifest (tan-cli#1684)."""
    compared = run.report["identity"]["dpidrMatch"] is not None
    if compared or any(i.code == "probe.no-manifest" for i in run.issues):
        return []
    why = "no system-manifest.yaml" if not run.report["manifestPresent"] else "no expect_dpidr armed"
    return [Issue("probe.no-manifest", "info",
                  f"{why} for the selected core; the DPIDR match was skipped")]


def _dp_only_result(run: _Run, ident: dict[str, Any]) -> _Result:
    claim = pp.claimed_core(run.core, run.selected_id)
    note = Issue("probe.core-not-checked", "info",
                 "identify read the SW-DP only (no CPU attach, no reset), so the core"
                 + (f" (claimed {claim})" if claim else "") + " was not identified; pass --attach "
                 "to attach and identify it (J-Link may then connect under reset, pulsing nRESET)")
    line = f"probe identify: dpidr={ident['dpidr']} core=not-checked (DP-level read, no attach)"
    return _finish(run, ExitCode.SUCCESS, [line], note, *_manifest_note(run))


def _attached_result(run: _Run, ident: dict[str, Any], att: dict | None) -> _Result:
    verdict = ap_verdict(att)
    ident.update(apAddr=(att or {}).get("apAddr"), cpuid=(att or {}).get("cpuid"), core=verdict,
                 apVerdict=verdict, attached=att)
    if pp.itcm_check_allowed(pp.is_he_target(run.core, run.selected_id), verdict):
        text2, problem = _session(run, "coreCheck", pp.core_script(run.pre))
        if problem:
            return _fail(run, f"the core check failed: {problem}")
        verdict, evidence = core_check(text2)
        ident.update(core=verdict, itcmVerdict=evidence["itcmVerdict"],
                     apVerdict=evidence["apVerdict"], attached=evidence.get("ap") or att)
        ident["apAddr"] = (evidence.get("ap") or att or {}).get("apAddr")
        ident["cpuid"] = (evidence.get("ap") or att or {}).get("cpuid")
    extra: list[Issue] = []
    if ident["itcmVerdict"] == "not-checked":
        extra.append(Issue("probe.itcm-not-checked", "info",
                           "ITCM corroboration skipped: "
                           + pp.itcm_skip_reason(run.core, run.selected_id, verdict)))
    clash = pp.core_contradiction(pp.claimed_core(run.core, run.selected_id), verdict)
    if clash:
        extra.append(_core_issue(run, clash))
    extra.extend(_manifest_note(run))
    rc = ExitCode.RUNTIME_FAILURE if clash else ExitCode.SUCCESS
    line = (f"probe identify: dpidr={ident['dpidr']} core={verdict} ap={ident['apAddr']} "
            f"cpuid={ident['cpuid']}")
    return _finish(run, rc, [line], *extra)


def read_gate(run: _Run) -> Issue | None:
    """The DP-level SW-DP read ahead of a `read` or `dump` whose pin needs one."""
    claim = pp.claimed_core(run.core, run.selected_id)
    return _dp_gate(run) if pp.needs_dp_gate(run.verb, claim, _pin_source(run)) else None


def attach_issue(run: _Run, text: str) -> Issue | None:
    """Why a `read` or `dump` session's own banner is the wrong board or core, or `None`."""
    dpidr, att = _dp_id_value(text), attached_core(text)
    run.report["attached"] = {"dpidr": dpidr, "ap": att}
    want = _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr)
    if state:
        return _dpidr_issue(state, want, dpidr, _gate_why(run))
    clash = pp.core_contradiction(pp.claimed_core(run.core, run.selected_id), ap_verdict(att))
    return _core_issue(run, clash) if clash else None


def _read(run: _Run, addr: int, words: int) -> _Result:
    bad = read_gate(run)
    if bad:  # nothing attached
        return _stop(run, bad)
    text, problem = _session(run, "read", pp.read_script(run.pre, addr, words))
    if problem:
        return _fail(run, f"the read failed: {problem}", read=True)
    bad = attach_issue(run, text)
    if bad:  # the words may belong to another board or core: not returned
        return _stop(run, bad)
    got = parse_mem32(text, addr, words)
    if got is None:
        return _fail(run, f"J-Link returned no complete dump for {words} words at 0x{addr:08X}",
                     read=True)
    run.report["read"] = {
        "address": f"0x{addr:08X}", "words": words, "bytes": 4 * words,
        "data": [f"0x{w:08X}" for w in got], "attached": run.report["attached"]["ap"],
    }
    lines = [f"probe read: 0x{addr + 4 * i:08X} = 0x{w:08X}" for i, w in enumerate(got)]
    return _finish(run, ExitCode.SUCCESS, lines)


def _halt_gate(run: _Run, text: str, label: str, itcm: bool) -> Issue | None:
    """The `regs` identity check on one session's banner (`data.attached.<label>`): the
    SW-DP ID, CPUID `pp.M55_CPUID` and an attach CONFIRMED on the claimed core -- for the
    HE with `itcm` (session 1) the AP AND matching ITCM words (`core_check`), since a pinned
    AP's address is tan's own and cannot confirm the core by itself."""
    dpidr, att = _dp_id_value(text), attached_core(text)
    entry = run.report.setdefault("attached", {})[label] = {"dpidr": dpidr, "ap": att}
    want = _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    if state:
        return _dpidr_issue(state, want, dpidr, _gate_why(run))
    why = pr.cpuid_refusal((att or {}).get("cpuid"), pp.M55_CPUID)
    if why:
        return _core_issue(run, why)
    verdict = ap_verdict(att)
    if itcm:
        _combined, evidence = core_check(text)
        entry["itcmVerdict"] = evidence["itcmVerdict"]
        if evidence["itcmVerdict"] != "match":
            verdict = f"{verdict}, ITCM {evidence['itcmVerdict']}"
    why = pr.halt_refusal(pp.claimed_core(run.core, run.selected_id), verdict)
    return _core_issue(run, why) if why else None


def _regs_issues(res: pr.RegsResult) -> list[Issue]:
    out = []
    if res.halt_problem:
        out.append(Issue("probe.halt-failed", "error", res.halt_problem))
    if res.incomplete:
        out.append(Issue("probe.regs-incomplete", "error", res.incomplete))
    if res.resume_problem:
        out.append(Issue("probe.resume-unconfirmed", "warning", res.resume_problem))
    if res.left_halted:
        out.append(Issue("probe.left-halted", "info", "the core was already halted before tan "
                         "halted it, so tan sent no `go` and left it halted, as found"))
    return out


def _stop(run: _Run, *issues: Issue, rc: ExitCode = ExitCode.RUNTIME_FAILURE) -> _Result:
    return _finish(run, rc, [f"probe {run.verb}: {i.message}" for i in issues], *issues)


def _regs_precheck(run: _Run) -> _Result | None:
    """The refusals that spawn nothing: no claimed core, an HP claim with no manifest, or a
    manifest part tan could not resolve (no access port is assumed for it)."""
    claim = pp.claimed_core(run.core, run.selected_id)
    why = pr.halt_refusal(None, "unidentified") if claim is None else pr.hp_pin_refusal(
        claim, _pin_source(run))
    if why:
        issue = Issue("probe.bad-argument", "error", why)
        return _stop(run, issue, rc=ExitCode.VALIDATION_FAILURE)
    if _pin_source(run) == "part-unresolved":
        issue = Issue("probe.part-unresolved", "error",
                      "`tan probe regs` halts nothing on a part it cannot name" + pp.pin_hint(
                          "part-unresolved"))
        return _stop(run, issue, rc=ExitCode.VALIDATION_FAILURE)
    return None


def _regs_state(run: _Run) -> bool | _Result:
    """Session 1 (no halt): the identity gate, DHCSR twice and the reset checks. Returns
    whether session 2 resumes the core, or the refusal (nothing halted)."""
    he = pp.claimed_core(run.core, run.selected_id) == "m55_he"
    text, problem = _session(run, "state", pr.state_script(run.pre, he))
    if problem:
        return _fail(run, f"the state read failed: {problem}", read=True)
    bad = _halt_gate(run, text, "state", itcm=he)
    if bad:
        return _stop(run, bad)
    before = pr.dhcsr_samples(text)
    resume = pr.resume_after(before)
    run.report["state"] = {"dhcsr": [pr.decode_dhcsr(v) for v in before], "resume": resume}
    if attach_reset_marker(text) or pr.reset_seen(before):
        return _stop(run, Issue(
            "probe.regs-reset-detected", "error",
            "the no-halt session shows a reset (J-Link's connect-under-reset fallback, or "
            "S_RESET_ST in DHCSR): the core's state is not the one asked about, so nothing "
            "was halted"))
    if resume is None:
        return _fail(run, "DHCSR (0xE000EDF0) was not read twice; tan does not halt a core "
                     "whose run state is unknown", read=True)
    return resume


def _resume_issues(run: _Run, text: str, resume: bool) -> list[Issue]:
    if run.guard is not None and run.guard.tripped:  # the halt session never spawned
        return []
    if run.crashed:  # no target output seen, but it may have been lost: hedge
        hedge = Issue("probe.resume-unconfirmed", "warning", pr.crash_resume_note())
        return [hedge] if resume else []
    why = pr.resume_problem(text, resume)
    return [Issue("probe.resume-unconfirmed", "warning", why)] if why else []


def _regs(run: _Run) -> _Result:
    """tan-cli#1642: a DP-level SW-DP gate, session 1 (no halt, identity + DHCSR), then
    session 2 halts, reads the core and SCB registers and resumes only a running core."""
    refused = _regs_precheck(run)
    if refused:
        return refused
    bad = _dp_gate(run)
    if bad:  # nothing attached
        return _stop(run, bad)
    resume = _regs_state(run)
    if not isinstance(resume, bool):
        return resume
    text, problem = _session(run, "regs", pr.halt_script(run.pre, resume))
    if problem:  # the halt may have run: say whether the core was resumed
        issue = _problem_issue(run, f"the halt session failed: {problem}", True)
        return _stop(run, issue, *_resume_issues(run, text, resume))
    bad = _halt_gate(run, text, "regs", itcm=False)
    if bad:  # the dump may be another core's: not returned
        return _stop(run, bad, *_resume_issues(run, text, resume))
    return _regs_report(run, text, resume)


def _regs_report(run: _Run, text: str, resume: bool) -> _Result:
    res = pr.regs_result(text, resume)
    run.report["regs"] = res.report
    issues = _regs_issues(res)
    why = pr.halt_reset(text, attach_reset_marker(text))
    res.report["trusted"] = why is None
    if why:
        issues.insert(0, Issue("probe.regs-reset-detected", "error", why))
    rc = ExitCode.RUNTIME_FAILURE if any(i.severity == "error" for i in issues) else ExitCode.SUCCESS
    core = res.report.get("core", {})
    lines = [f"probe regs: {k} = {v}" for k, v in {**core, **res.report.get("scb", {})}.items()]
    if "exception" in res.report:
        lines.append(f"probe regs: IPSR = {res.report['ipsr']} ({res.report['exception']})")
    return _finish(run, rc, lines + [f"probe regs: {i.message}" for i in issues], *issues)


def _run(
    verb: str,
    address: str | None,
    count: str | None,
    core: str | None,
    build_root: str,
    probe_serial: str | None,
    probe_usb_path: str | None,
    jlink_path: str | None,
    project_dir: str,
    enumerate_probes: Callable[[], Any] | None = None,
    attach: bool = False,
    sdk_root: str | None = None,
    out: str | None = None,
    force: bool = False,
) -> _Result:
    bad = ExitCode.VALIDATION_FAILURE
    if verb not in VERBS:
        text = (f"unknown verb {verb!r}; use `tan probe identify`, `tan probe read <addr> "
                "[words]`, `tan probe dump <addr> <length> --out <file>` or `tan probe regs "
                "--core m55_he|m55_hp`")
        return _refuse(verb, Issue("probe.unknown-verb", "error", text), rc=bad)
    try:
        core = pp.normalise_core(core)
        if attach and verb != "identify":
            raise pp.ProbeArgError(pp.CODE_BAD_ARGUMENT, "--attach is an identify option; "
                                   f"`tan probe {verb}` always attaches")
        target = memory_target(verb, address, count, out, force)
    except pp.ProbeArgError as err:  # no J-Link spawned
        return _refuse(verb, _arg_issue(err), rc=bad)
    run = _prepare(verb, core, build_root, probe_serial, probe_usb_path, jlink_path,
                   project_dir, enumerate_probes, sdk_root)
    if not isinstance(run, _Run):
        return run
    run.attach = attach
    if isinstance(target, DumpRequest):
        from tan.commands.probe_dump import dump  # it imports this module

        return dump(run, target)
    if verb == "regs":
        return _regs(run)
    return _identify(run) if target is None else _read(run, *target)


def probe(
    ctx: typer.Context,
    verb: str = typer.Argument(..., metavar="VERB", help="`identify`, `read`, `dump` or `regs`."),
    address: str = typer.Argument(
        None, metavar="[ADDR]", help="read, dump: first address, plain hex (0x...) or decimal, "
        "4-byte aligned."),
    count: str = typer.Argument(
        None, metavar="[WORDS|LENGTH]", help="read: 32-bit words to read (default 4, at most "
        "256; more is probe.read-too-large). dump: length in BYTES, a multiple of 4, at most "
        "64 MiB."),
    out: str = typer.Option(
        None, "--out", metavar="FILE", help="dump only: the file to write. It is written only "
        "when the whole region was read; an existing file is refused (probe.out-exists)."),
    force: bool = typer.Option(False, "--force", help="dump only: overwrite an existing --out FILE."),
    project: str = typer.Option(None, "--project", metavar="PATH", help="Project root (defaults to '.')."),
    build_root: str = typer.Option(
        None, "--build-root", metavar="PATH",
        help="Build root, the same value `tan build`/`tan flash` take (manifest at "
        "<PATH>/build/system-manifest.yaml; <PATH>/system-manifest.yaml also works; default "
        "<project>/build). When present, its "
        "slice's flash_args supply expect_dpidr (compared by identify), jlink_serial/jlink_speed."),
    core: str = typer.Option(
        None, "--core", metavar="m55_he|m55_hp",
        help="The core you mean to probe; also picks the manifest slice. It pins that core's E8 "
        "access port (HE 0x00300000, HP 0x00200000) when the manifest's part is the E8, or when "
        "there is no manifest -- then only after a DP-level SW-DP read shows 0x4C013477. "
        "identify --attach checks "
        "the attach against it (probe.core-mismatch) and reads the ITCM windows only for m55_he. "
        "read and dump refuse 0x50000000-0x5FFFFFFF on EVERY core (probe.read-unsafe-region). "
        "regs needs it (or a one-slice manifest)."),
    sdk_root: str = typer.Option(
        None, "--sdk-root", metavar="PATH",
        help="The alp-sdk checkout whose metadata names the manifest SKU's part (otherwise the "
        "project's pin, the machine default, then a walk up)."),
    attach: bool = typer.Option(
        False, "--attach",
        help="identify only: after the DP-level DPIDR read, attach a CPU (`connect`) to report "
        "the access port, CPUID and core. MAY RESET THE TARGET: when the attach fails J-Link "
        "falls back on its own to connect under reset, which pulses nRESET "
        "(probe.connect-under-reset)."),
    probe_serial: str = typer.Option(None, "--probe-serial", metavar="SN", help="J-Link serial for this run."),
    probe_usb_path: str = typer.Option(
        None, "--probe-usb-path", metavar="BUS-PORT",
        help="Select the J-Link at this USB port path (e.g. 3-4.2); verified before every JLinkExe "
        "spawn exactly as `tan flash` does (TAN_PROBE_USB_PATH is exported for a masking wrapper)."),
    jlink: str = typer.Option(
        None, "--jlink", metavar="PATH",
        help=f"The J-Link Commander binary (otherwise {JLINK_ENV}, PATH, then a SEGGER install root; "
        "never the project .venv)."),
    output_format: OutputFormat = typer.Option(None, "--format", help=FORMAT_HELP),
) -> None:
    """J-Link probe: `identify` (the SW-DP ID, read at DP level with no CPU attach
    and no reset; `--attach` adds the access port, CPUID and core verdict),
    `read ADDR [WORDS]` (a bounded `mem32`), `dump ADDR LENGTH --out FILE` (save a region to
    a file that `tan flash --raw FILE@ADDR` can restore) and `regs` (halt the core, read PC, LR, SP,
    xPSR, CONTROL and the SCB fault registers, resume it if it was running). tan sends no
    write, erase, reset or load; only `regs` halts and resumes.
    `identify --attach`, `read`, `dump` and `regs` attach a CPU: if that attach fails, J-Link itself
    may fall back to connect under reset, which pulses nRESET (reported as
    probe.connect-under-reset).

    \b
    tan probe identify --probe-usb-path <bus-port> --format json
    tan probe identify --attach --probe-usb-path <bus-port> --core m55_he --format json
    tan probe read 0x80010000 4 --probe-usb-path <bus-port>
    tan probe dump 0x80010000 0x4000 --out he_slot0.bin --probe-usb-path <bus-port>
    tan probe regs --core m55_he --probe-usb-path <bus-port> --format json
    """
    json_mode = resolve_format(output_format, ctx.obj, choices=OutputFormat) == "json"
    probe_serial = probe_serial if isinstance(probe_serial, str) else None
    probe_usb_path = probe_usb_path if isinstance(probe_usb_path, str) else None
    if probe_usb_path is not None and not fc.is_valid_usb_path(probe_usb_path):
        raise typer.BadParameter(
            f"{probe_usb_path!r} is not a USB port path like 3-4.2 (<bus>-<port>[.<port>...])",
            param_hint="--probe-usb-path",
        )
    cwd = fc.workspace_root(project)
    project_obj = fc._resolve_project(cwd, None)
    root = build_root if isinstance(build_root, str) else fc._abs_join(cwd, "build")
    if isinstance(build_root, str) and not root.startswith("/"):
        root = fc._abs_join(cwd, root)
    try:
        exit_code, data, issues, lines = _run(
            verb, address, count, core if isinstance(core, str) else None, root,
            probe_serial, probe_usb_path, jlink if isinstance(jlink, str) else None, cwd,
            attach=attach is True, sdk_root=sdk_root if isinstance(sdk_root, str) else None,
            out=out if isinstance(out, str) else None, force=force is True,
        )
    except Exception as err:  # noqa: BLE001 -- a tan bug is reported as one, with an envelope
        exit_code = ExitCode.INTERNAL_FAILURE
        data = {"schemaVersion": _SCHEMA_VERSION, "verb": verb}
        issues = [Issue("probe.internal-failure", "error", f"{type(err).__name__}: {err}")]
        lines = ["probe: internal failure"]
    if json_mode:
        fc.emit(Envelope(COMMAND, project_obj, data, issues, exit_code))
    else:
        for line in lines:
            print(line, file=sys.stderr if exit_code else sys.stdout)
    raise typer.Exit(int(exit_code))


probe = accept_global_flags(probe)
