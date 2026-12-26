# SPDX-License-Identifier: Apache-2.0
"""`tan probe <identify|read|dump|boot-list|regs>` -- J-Link probes (tan-cli#1406, #1642,
#1670, #1696).

The AEN bench dogfood needed raw `JLinkExe` for two read-only questions; this is
that. The sessions run through `tan.commands.jlink_runner` (tan-cli#1693): the trusted
J-Link binary, the check of the selected probe before every session
(`--probe-usb-path` / `--probe-serial`, which the board-farm `JLINK_RUN_PLACE` shim
hooks), the time limits, the retries and the transcript. No verb writes or
resets, and `identify` / `read` / `dump` (`probe_dump`) / `boot-list` (`probe_boot_list`)
send no halt: see `tan.core.probe_plan` for the script rules. `identify` reads the DPIDR at DP level and attaches no CPU unless
`--attach` is given, because a failed attach makes J-Link fall back to connect
under reset on its own (tan-cli#1606).
`regs` (tan-cli#1642) is the one verb that halts: it gates the halt on a no-halt
session's banner, then halts, reads and resumes (`tan.core.probe_regs`).

Flat verb command (like `tan sdk`): an unknown verb gets a real coded envelope,
not a parser-level usage error.
"""
from __future__ import annotations

import contextlib
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

import typer

from tan.commands import flash_cmd as fc
from tan.commands import flash_ram as fr
from tan.commands import core_sizes, flash_stopped, jlink_ended
from tan.commands.build_output import resolve_metadata_sdk_root
from tan.commands.jlink_runner import (
    LISTING,
    STILL_RUNNING,
    JlinkRunner,
    Job,
    connection_data,
    find_jlink,
    no_jlink_words,
    refusal,
    selection_cause,
    selection_words,
    transcript_file,
)
from tan.core import jlink_session as js
from tan.core import probe_core
from tan.core import probe_plan as pp
from tan.core import probe_regs as pr
from tan.core.jlink_crash import last_start
from tan.core.jlink_output import JlinkFacts, session_problem
from tan.core.jlink_session import Cause, Kind, Outcome
from tan.core.probe_core import Taken
from tan.core.probe_dump import CODE_OUT_EXISTS, DumpRequest, memory_target
from tan.core.system_manifest import effective_build_root, find_manifest
from tan.core.flash_plan import (
    FlashPlanError,
    parse_system_manifest,
    fa_str,
    fa_str_checked,
    jlink_speed,
    validate_identifier,
)
from tan.core.global_flags import accept_global_flags
from tan.core.jlink_binary import ENV_OVERRIDE as JLINK_ENV
from tan.core.ram_run import HE_AP_ADDR, M55_CPUID, RamRunError, ap_verdict, core_check
from tan.envelope import Envelope, Issue
from tan.exit_codes import ExitCode
from tan.output_format import FORMAT_HELP, OutputFormat, resolve_format

COMMAND = "probe"
VERBS = ("identify", "read", "dump", "boot-list", "regs")
_SCHEMA_VERSION = fc._DATA_SCHEMA_VERSION  # the string "1", like every other command
_SCRIPT_PREFIX = "tan-probe-"
_GUARD_SCRIPT = js.full_script(LISTING).splitlines()
_Result = tuple[ExitCode, dict[str, Any], list[Issue], list[str]]


@dataclass
class _Run:
    """Everything one verb needs, resolved once by `_prepare`."""

    verb: str
    core: str | None
    build_root: str
    jlink: JlinkRunner
    pre: list[str]
    #: the J-Link options of an attaching session
    options: tuple[str, ...]
    echo: dict[str, Any] | None
    expected: str | None
    selected_id: str | None
    report: dict[str, Any]
    issues: list[Issue] = field(default_factory=list)
    attach: bool = False
    #: `(project dir, --sdk-root)`, and the manifest's `(sku, hw_info.silicon)`
    where: tuple[str, str | None] = (".", None)
    part: tuple[str, str | None] = ("", None)
    taken: Taken = Taken()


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
    speed = jlink_speed(flash_args)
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


def _no_jlink(verb: str, report: dict[str, Any], message: str) -> _Result:
    data = {**report, "jlink": {"binary": None, "binarySource": None},
            "connection": connection_data(Cause.JLINK_MISSING)}
    return _refuse(verb, Issue("probe.failed", "error", message), data)


def _select(verb, core, slices, build_root, present) -> tuple[str | None, Taken, tuple]:
    """`(core, taken, pp.select_slice)`. Without `--core`, `regs` takes one."""
    chosen = pp.select_slice(slices, core)
    if verb != "regs" or core or chosen[2]:  # [2]: the slices disagree on the probe or the chip
        return core, Taken(), chosen
    taken = probe_core.take(present, lambda: fc._read(find_manifest(build_root, fc._is_file)))
    return taken.core, taken, pp.select_slice(slices, taken.core)


def _prepare(
    verb, core, build_root, probe_serial, probe_usb_path, jlink_path, project_dir, enumerate_probes,
    sdk_root=None,
) -> _Run | _Result:
    slices, present, warning, part = _load_slices(build_root)
    build_root = effective_build_root(build_root, fc._is_file)
    core, taken, (flash_args, selected_id, ambiguity, note) = _select(verb, core, slices, build_root, present)
    report: dict[str, Any] = {
        "core": core, "buildRoot": build_root, "writes": False, "manifestPresent": present,
    }
    warn = [warning] if warning else []
    warn += [Issue("probe.no-manifest", "info", note)] if note else []
    if ambiguity:
        return _refuse(verb, Issue("probe.failed", "error", ambiguity), report)
    found = find_jlink(jlink_path, project_dir)
    if found is None:
        return _no_jlink(verb, report, no_jlink_words(jlink_path, project_dir))
    report["jlink"] = {"binary": found.path, "binarySource": found.source}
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
            data = {**report, **({"probe": echo} if echo else {}),
                    "connection": connection_data(selection_cause(selection))}
            issue = Issue(f"flash.probe-{selection.refusal_code}", "error",
                          selection_words(selection, snapshot))
            return _refuse(verb, issue, data)
        guard = None
        if selection is not None:  # `None`: a malformed serial, refused by `_attach_params`
            guard = fc._ProbeGuard(selection, snapshot, ctx.enumerate_probes, echo)
        ap_addr, report["apPin"] = _ap_pin((core or selected_id), (project_dir, sdk_root), part,
                                           present)
        pre, speed, expected = _attach_params(flash_args, report["jlink"], ap_addr)
    except (FlashPlanError, RamRunError, pp.PartConflict) as err:
        return _refuse(verb, _prepare_issue(err), report)
    if echo:
        report["probe"] = echo
    report["guard"] = {"script": _GUARD_SCRIPT, "runsBeforeEachSession": guard is not None,
                       "note": "the probe-pin verification, spawned before each session below"}
    options = ("-device", report["jlink"]["device"], "-if", "SWD", "-speed", str(speed))
    jlink = JlinkRunner(found, f"tan probe {verb}", transcript_file(f"probe-{verb}", build_root),
                        guard, script_prefix=_SCRIPT_PREFIX)
    return _Run(verb, core, build_root, jlink, pre, options, echo, expected, selected_id, report, warn,
                part=part, taken=taken)


def session(run: _Run, label: str, script: str, *, kind: Kind = Kind.READ, attach: bool = True,
            **job: Any) -> js.SessionResult:
    """Run one session that changes nothing on the board, except that `regs` halts and
    resumes. A retry and a J-Link fallback to connect-under-reset are reported, never passed
    over. `attach=False` sends no `-device`, `-if` or `-speed`, so that nothing on the command
    line can lead J-Link into a CPU attach (tan-cli#1606)."""
    run.report.setdefault("scripts", {})[label] = js.full_script(script).splitlines()
    options = job.pop("options", run.options if attach else ())
    res = run.jlink.run(Job(kind, label, script, options, check=session_problem,
                            expected_dpidr=_gate_dpidr(run), **job))
    if res.script is not None:  # the runner may have put the probe's serial in front
        run.report["scripts"][label] = res.script.splitlines()
    run.jlink.report_serial(run.report)
    retried = js.retries(res)
    if retried:
        run.issues.append(Issue("probe.jlink-retried", "info", retried))
    if res.ok and not res.stopped:
        run.issues.append(Issue("probe.jlink-not-stopped", "warning", js.MAY_STILL_RUN))
    if res.firmware_doubt is not None:
        doubt = Issue("probe.firmware-block-unconfirmed", "warning",
                      js.firmware_doubt_words(res.firmware_doubt))
        if doubt not in run.issues:  # once for the command, not once for each session
            run.issues.append(doubt)
    marker = next((f.reset_fallback for f in res.seen if f.reset_fallback), None)
    if marker:
        run.issues.append(Issue(
            "probe.connect-under-reset", "warning",
            f"the {label} session's CPU attach failed and J-Link fell back to connect under "
            f"reset, which pulses nRESET and so resets the board: {marker!r}"))
    return res


def _finish(run: _Run, rc: ExitCode, lines: list[str], *more: Issue) -> _Result:
    if run.echo is not None and "identity" in run.report:
        run.report["identity"]["isolation"] = run.echo.get("isolation")
    run.issues.extend(more)
    jlink = run.jlink
    if jlink.attempts:
        run.report["transcriptPath"] = jlink.transcript_path
        if jlink.transcript_error is not None:
            run.report["transcriptError"] = jlink.transcript_error
        run.report["connection"] = jlink.connection()
        if rc and jlink.transcript_path:
            lines = [*lines, f"probe {run.verb}: J-Link transcript: {jlink.transcript_path}"]
    else:  # refused before any spawn: no guard ran and there is no transcript to point at
        run.report.pop("guard", None)
    return rc, _body(run.verb, run.report), run.issues, lines


def fail(run: _Run, message: str, attached: dict | None = None) -> _Result:
    """J-Link ran to its end, but what was read is not usable. `attached`: the core whose memory
    could not be read."""
    return _stop(run, Issue("probe.read-failed", "error", with_stuck_port(message, attached)))


def with_stuck_port(message: str, attached: dict | None) -> str:
    """`message` of a read that failed; with an attached core it can have left the port stuck."""
    if attached is None:
        return message
    return f"{message.rstrip('.')}. {pp.PORT_MAY_BE_STUCK}"


def session_failed(run: _Run, res: js.SessionResult, what: str, *, read: bool = False) -> _Result:
    return _stop(run, session_issue(run, res, what, read))


def session_issue(run: _Run, res: js.SessionResult, what: str, read: bool) -> Issue:
    """The issue for a failed session: the cause and the next step when the cause has a
    name, else J-Link's own last words."""
    if res.refused:
        text = res.message() or res.problem or ""
        if refusal(run.jlink.guard) == STILL_RUNNING:
            return Issue("flash.jlink-still-running", "error", text)
        return Issue(f"flash.probe-{refusal(run.jlink.guard)}", "error", text)
    if res.outcome is Outcome.PROBE_CHANGED:
        return Issue("flash.probe-verify-failed", "error", res.message() or "")
    text = res.message() or f"{what}: {res.problem}"
    if no_target_output(res):
        return Issue("probe.jlink-crashed", "error", text)
    if read and run.verb != "regs":  # `regs` reads registers of the core, not the bus
        text = with_stuck_port(text, res.facts.attached)
    return (Issue("probe.read-failed", "error", text) if read
            else Issue("probe.failed", "error", text))


def no_target_output(res: js.SessionResult) -> bool:
    """J-Link started but ended early, and no target command's output was seen. Decided from
    MISSING output, so it says nothing certain; it picks `probe.jlink-crashed` and never a
    retry."""
    named = (Outcome.JLINK_NOT_STARTED, Outcome.PROBE_BUSY, Outcome.FIRMWARE_BLOCK_FAILED)
    return (res.returncode != 0 and res.outcome not in named and not res.facts.probe_error
            and not res.facts.completed and not res.facts.reached_target)


def _dpidr_issue(run: _Run, state: str, expected: str | None, facts: JlinkFacts,
                 why: str = "manifest expect_dpidr") -> Issue:
    if state != "unread":
        run.jlink.cause = Cause.WRONG_CHIP
        return Issue(
            "probe.dpidr-mismatch", "error",
            f"expected SW-DP IDR {expected} ({why}) but the probe reported "
            f"{facts.dpidr}: a different board is attached. Choose the right board with "
            "--probe-usb-path or --probe-serial and run the command again.")
    run.jlink.cause, words = js.no_id(facts, run.jlink.transcript_path)
    return Issue("probe.dpidr-unread", "error", words)


def _pin_source(run: _Run) -> str | None:
    return (run.report.get("apPin") or {}).get("source")


def _checked_core(run: _Run, res: js.SessionResult) -> tuple[str, dict[str, Any]]:
    """`core_check` of one session that ended well, with the full proof when tan gave J-Link the
    port of the HE. An earlier start that never reached the target does not count (`last_start`)."""
    given = (run.report.get("apPin") or {}).get("address")
    out = res.outputs[-1]
    return core_check(last_start(out.stdout, out.stderr), given == f"0x{HE_AP_ADDR:08X}")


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
    if run.verb == "boot-list":
        return "the ID of every E1M AEN board, and only those have this boot list"
    return ("the Alif Ensemble SW-DP, required at DP level before a core-name or HP "
            "access-port pin attaches and before `regs` halts anything")


def _dp_gate(run: _Run) -> Issue | None:
    """A DP-level SW-DP read with no CPU attach (tan-cli#1642 review), run before any
    `connect` of a gated run: a different board, or no board, refuses with nothing attached."""
    res = session(run, "dpGate", pp.dp_script(run.pre), kind=Kind.IDENTIFY, attach=False)
    if not res.ok:
        return session_issue(run, res, "the DP-level DPIDR read failed", False)
    dpidr, want = res.facts.dpidr, _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    run.report["dpGate"] = {"dpidr": dpidr, "required": want, "match": state is None}
    return _dpidr_issue(run, state, want, res.facts, _gate_why(run)) if state else None


def _identify(run: _Run) -> _Result:
    """Session 1 reads the DPIDR at DP level, attaching no CPU. Only `--attach` goes on to
    `connect`, once, which can reset the target."""
    res = session(run, "dpidr", pp.dp_script(run.pre), kind=Kind.IDENTIFY, attach=False)
    if not res.ok:
        return session_failed(run, res, "the DPIDR read failed")
    dpidr = res.facts.dpidr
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
        return _stop(run, _dpidr_issue(run, state, want, res.facts, _gate_why(run)))
    if not run.attach:
        return _dp_only_result(run, ident)
    res = session(run, "attach", pp.identity_script(run.pre), kind=Kind.ATTACH)
    if not res.ok:
        return session_failed(run, res, "the CPU attach failed")
    return _attached_result(run, ident, res)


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


def _attached_result(run: _Run, ident: dict[str, Any], res: js.SessionResult) -> _Result:
    att = res.facts.attached
    verdict, evidence = _checked_core(run, res)
    problem = evidence.get("problem")
    ident.update(apAddr=(att or {}).get("apAddr"), cpuid=(att or {}).get("cpuid"), core=verdict,
                 apVerdict=evidence["apVerdict"], attached=att)
    extra = [Issue("probe.itcm-not-checked", "info", pp.itcm_note(verdict, problem))]
    clash = pp.core_contradiction(pp.claimed_core(run.core, run.selected_id), verdict)
    if clash:
        extra.append(_core_issue(run, (f"{problem}. " if problem else "") + clash))
    extra.extend(_manifest_note(run))
    rc = ExitCode.RUNTIME_FAILURE if clash else ExitCode.SUCCESS
    line = (f"probe identify: dpidr={ident['dpidr']} core={verdict} ap={ident['apAddr']} "
            f"cpuid={ident['cpuid']}")
    return _finish(run, rc, [line], *extra)


def read_gate(run: _Run) -> Issue | None:
    """The DP-level SW-DP read ahead of a `read` or `dump` whose pin needs one."""
    claim = pp.claimed_core(run.core, run.selected_id)
    return _dp_gate(run) if pp.needs_dp_gate(run.verb, claim, _pin_source(run)) else None


def attach_issue(run: _Run, facts: JlinkFacts) -> Issue | None:
    """Why a `read` or `dump` session's own banner is the wrong board or core, or `None`."""
    dpidr, att = facts.dpidr, facts.attached
    run.report["attached"] = {"dpidr": dpidr, "ap": att}
    want = _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr)
    if state:
        return _dpidr_issue(run, state, want, facts, _gate_why(run))
    clash = pp.core_contradiction(pp.claimed_core(run.core, run.selected_id), ap_verdict(att))
    return _core_issue(run, clash) if clash else None


def _read(run: _Run, addr: int, words: int) -> _Result:
    bad = read_gate(run)
    if bad:  # nothing attached
        return _stop(run, bad)
    res = session(run, "read", pp.read_script(run.pre, addr, words))
    if not res.ok:
        return session_failed(run, res, "the read failed", read=True)
    bad = attach_issue(run, res.facts)
    if bad:  # the words may belong to another board or core: not returned
        return _stop(run, bad)
    got = res.facts.words(addr, words)
    if got is None:
        return fail(run, f"J-Link returned no complete dump for {words} words at 0x{addr:08X}",
                    res.facts.attached)
    run.report["read"] = {
        "address": f"0x{addr:08X}", "words": words, "bytes": 4 * words,
        "data": [f"0x{w:08X}" for w in got], "attached": run.report["attached"]["ap"],
    }
    lines = [f"probe read: 0x{addr + 4 * i:08X} = 0x{w:08X}" for i, w in enumerate(got)]
    return _finish(run, ExitCode.SUCCESS, lines)


def _halt_gate(run: _Run, res: js.SessionResult, label: str) -> Issue | None:
    """The `regs` identity check on one session's banner (`data.attached.<label>`): the
    SW-DP ID, CPUID `M55_CPUID` and an attach CONFIRMED on the claimed core (`core_check`)."""
    facts = res.facts
    dpidr, att = facts.dpidr, facts.attached
    entry = run.report.setdefault("attached", {})[label] = {"dpidr": dpidr, "ap": att}
    want = _gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    if state:
        return _dpidr_issue(run, state, want, facts, _gate_why(run))
    why = pr.cpuid_refusal((att or {}).get("cpuid"), M55_CPUID)
    if why:
        return _core_issue(run, why)
    verdict, evidence = _checked_core(run, res)
    if label == "state":
        entry["itcmVerdict"] = evidence["itcmVerdict"]
    if evidence.get("problem"):
        verdict = f"{verdict}: {evidence['problem']}"
    claim = pp.claimed_core(run.core, run.selected_id)
    why = pr.halt_refusal(claim, verdict, taken=run.taken.core is not None)
    if label == "regs" and not why:  # behind the halt (tan-cli#1756)
        entry["coreProof"], why = core_sizes.of_probe(run, res.outputs[-1], claim)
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
    why = run.taken.refusal or pr.halt_refusal(None, "unidentified") if claim is None else (
        pr.hp_pin_refusal(claim, _pin_source(run)))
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
    res = session(run, "state", pr.state_script(run.pre))
    if not res.ok:
        return session_failed(run, res, "the state read failed", read=True)
    bad = _halt_gate(run, res, "state")
    if bad:
        return _stop(run, bad)
    before = pr.dhcsr_samples(res.facts.text)
    resume = pr.resume_after(before)
    run.report["state"] = {"dhcsr": [pr.decode_dhcsr(v) for v in before], "resume": resume}
    # A reset by an attempt that then crashed counts too.
    if any(f.reset_fallback for f in res.seen) or pr.reset_seen(before):
        return _stop(run, Issue("probe.regs-reset-detected", "error", pr.SESSION_ONE_RESET))
    if resume is None:
        return fail(run, "DHCSR (0xE000EDF0) was not read twice; tan does not halt a core "
                    "whose run state is unknown")
    return resume


def _resume_issues(res: js.SessionResult, resume: bool) -> list[Issue]:
    if not res.seen:  # the halt session never spawned
        return []
    if no_target_output(res):  # no target output seen, but it may have been lost: hedge
        hedge = Issue("probe.resume-unconfirmed", "warning", pr.crash_resume_note())
        return [hedge] if resume else []
    why = pr.resume_problem(res.facts.text, resume)
    return [Issue("probe.resume-unconfirmed", "warning", why)] if why else []


def _regs(run: _Run) -> _Result:
    """tan-cli#1642: a DP-level SW-DP gate, session 1 (no halt, identity + DHCSR), then
    session 2 halts, reads the core and SCB registers and resumes only a running core."""
    refused = _regs_precheck(run)
    if refused:
        return refused
    if run.taken.line:  # now, before J-Link starts, and with `--format json` too
        flash_stopped.say(f"probe regs: {run.taken.line}")
    bad = _dp_gate(run)
    if bad:  # nothing attached
        return _stop(run, bad)
    resume = _regs_state(run)
    if not isinstance(resume, bool):
        return resume
    res = session(run, "regs", pr.halt_script(run.pre, resume))
    if not res.ok:  # the halt may have run: say whether the core was resumed
        issue = session_issue(run, res, "the halt session failed", True)
        return _stop(run, issue, *_resume_issues(res, resume))
    bad = _halt_gate(run, res, "regs")
    if bad:  # the dump may be another core's: not returned
        return _stop(run, bad, *_resume_issues(res, resume))
    return _regs_report(run, res.facts, resume)


def _regs_report(run: _Run, facts: JlinkFacts, resume: bool) -> _Result:
    res = pr.regs_result(facts.text, resume)
    run.report["regs"] = res.report
    issues = _regs_issues(res)
    why = pr.halt_reset(facts.text, bool(facts.reset_fallback))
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
                "[words]`, `tan probe dump <addr> <length> --out <file>`, `tan probe boot-list` or "
                "`tan probe regs [--core m55_he|m55_hp]`")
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
    run.attach, run.where = attach, (project_dir, sdk_root)
    with contextlib.closing(run.jlink):
        return _verb(run, target)


def _verb(run: _Run, target: Any) -> _Result:
    if isinstance(target, DumpRequest):
        from tan.commands.probe_dump import dump  # it imports this module

        return dump(run, target)
    if run.verb == "boot-list":
        from tan.commands.probe_boot_list import boot_list  # it imports this module

        return boot_list(run)
    if run.verb == "regs":
        return _regs(run)
    return _identify(run) if target is None else _read(run, *target)


def probe(
    ctx: typer.Context,
    verb: str = typer.Argument(..., metavar="VERB", help="`identify`, `read`, `dump`, `boot-list` or `regs`."),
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
        "the attach against it (probe.core-mismatch) by the access port. "
        "read and dump refuse 0x50000000-0x5FFFFFFF on EVERY core (probe.read-unsafe-region). "
        "regs without it takes the build's only M55 core and says so; without a build it needs --core."),
    sdk_root: str = typer.Option(
        None, "--sdk-root", metavar="PATH",
        help="The alp-sdk checkout whose metadata names the manifest SKU's part and, for boot-list, "
        "says where the list is (otherwise the project's pin, the machine default, then a walk up)."),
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
    ended: list[str] = jlink_ended.OPTION,
    output_format: OutputFormat = typer.Option(None, "--format", help=FORMAT_HELP),
) -> None:
    """J-Link probe: `identify` (the SW-DP ID, read at DP level with no CPU attach
    and no reset; `--attach` adds the access port, CPUID and core verdict),
    `read ADDR [WORDS]` (a bounded `mem32`), `dump ADDR LENGTH --out FILE` (save a region to
    a file that `tan flash --raw FILE@ADDR` can restore) and `regs` (halt the core, read PC, LR,
    SP, xPSR, CONTROL and the SCB fault registers, resume it if it was running). `boot-list`: It
    can restart a board whose M55 cores are off. It shows which programs an E1M-AEN board starts.
    tan sends no write, erase, reset or load; only `regs` halts and resumes.
    `identify --attach`, `read`, `dump`, `boot-list` and `regs` attach a CPU: if that attach fails, J-Link itself
    may fall back to connect under reset, which pulses nRESET (reported as
    probe.connect-under-reset).

    \b
    tan probe identify --probe-usb-path <bus-port> --format json
    tan probe identify --attach --probe-usb-path <bus-port> --core m55_he --format json
    tan probe read 0x80010000 4 --probe-usb-path <bus-port>
    tan probe dump 0x80010000 0x4000 --out he_slot0.bin --probe-usb-path <bus-port>
    tan probe boot-list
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
        exit_code, data, issues, lines = jlink_ended.before(ended, verb, jlink, cwd, lambda: _run(
            verb, address, count, core if isinstance(core, str) else None, root,
            probe_serial, probe_usb_path, jlink if isinstance(jlink, str) else None, cwd,
            attach=attach is True, sdk_root=sdk_root if isinstance(sdk_root, str) else None,
            out=out if isinstance(out, str) else None, force=force is True))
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
