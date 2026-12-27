# SPDX-License-Identifier: Apache-2.0
"""`tan probe regs` (tan-cli#1642): halt a core, read its core and fault registers, resume it.
`tan.core.probe_regs` has the scripts and the judgement. The checks in front of the halt and the
proof that the core runs again also serve `tan probe dump --halt` (`probe_dump`)."""
from __future__ import annotations

from tan.commands import core_sizes, flash_stopped
from tan.commands import probe_cmd as pc
from tan.core import jlink_session as js
from tan.core import probe_plan as pp
from tan.core import probe_regs as pr
from tan.core.jlink_output import JlinkFacts
from tan.core.ram_run import M55_CPUID
from tan.envelope import Issue
from tan.exit_codes import ExitCode


def halt_gate(run: pc._Run, res: js.SessionResult, label: str) -> Issue | None:
    """The identity check of `regs` and `dump --halt` on one session's banner
    (`data.attached.<label>`): the SW-DP ID, CPUID `M55_CPUID` and an attach
    CONFIRMED on the claimed core (`core_check`)."""
    facts = res.facts
    dpidr, att = facts.dpidr, facts.attached
    entry = run.report.setdefault("attached", {})[label] = {"dpidr": dpidr, "ap": att}
    want = pc._gate_dpidr(run)
    state = pp.dpidr_state(want, dpidr) or ("unread" if dpidr is None else None)
    if state:
        return pc._dpidr_issue(run, state, want, facts, pc._gate_why(run))
    why = pr.cpuid_refusal((att or {}).get("cpuid"), M55_CPUID)
    if why:
        return pc._core_issue(run, why)
    verdict, evidence = pc._checked_core(run, res)
    if label == "state":
        entry["itcmVerdict"] = evidence["itcmVerdict"]
    if evidence.get("problem"):
        verdict = f"{verdict}: {evidence['problem']}"
    claim = pp.claimed_core(run.core, run.selected_id)
    why = pr.halt_refusal(claim, verdict, taken=run.taken.core is not None)
    if label == "regs" and not why:  # behind the halt (tan-cli#1756)
        entry["coreProof"], why = core_sizes.of_probe(run, res.outputs[-1], claim)
    return pc._core_issue(run, why) if why else None


def left_halted(run: pc._Run) -> Issue:
    now = ("sent no `go`, but this J-Link version may let it run on" if run.lets_run
           else "sent no `go` and left it halted, as found")
    return Issue("probe.left-halted", "info",
                 f"the core was already halted before tan halted it, so tan {now}")


def _regs_issues(run: pc._Run, res: pr.RegsResult) -> list[Issue]:
    out = []
    if res.halt_problem:
        out.append(Issue("probe.halt-failed", "error", res.halt_problem))
    if res.incomplete:
        out.append(Issue("probe.regs-incomplete", "error", res.incomplete))
    if res.resume_problem:
        out.append(Issue("probe.resume-unconfirmed", "warning", res.resume_problem))
    if res.left_halted:
        out.append(left_halted(run))
    return out


def halt_precheck(run: pc._Run) -> pc._Result | None:
    """The refusals that spawn nothing: no claimed core, an HP claim with no manifest, or a
    manifest part tan could not resolve (no access port is assumed for it)."""
    claim = pp.claimed_core(run.core, run.selected_id)
    why = run.taken.refusal or pr.halt_refusal(None, "unidentified") if claim is None else (
        pr.hp_pin_refusal(claim, pc._pin_source(run), run.command))
    if why:
        issue = Issue("probe.bad-argument", "error", why)
        return pc._stop(run, issue, rc=ExitCode.VALIDATION_FAILURE)
    if pc._pin_source(run) == "part-unresolved":
        issue = Issue("probe.part-unresolved", "error",
                      f"`{run.command}` halts nothing on a part it cannot name" + pp.pin_hint(
                          "part-unresolved"))
        return pc._stop(run, issue, rc=ExitCode.VALIDATION_FAILURE)
    return None


def _regs_state(run: pc._Run) -> bool | pc._Result:
    """Session 1 (no halt): the identity gate, DHCSR twice and the reset checks. Returns
    whether session 2 resumes the core, or the refusal (nothing halted)."""
    res = pc.session(run, "state", pr.state_script(run.pre))
    if not res.ok:
        return pc.session_failed(run, res, "the state read failed", read=True)
    bad = halt_gate(run, res, "state")
    if bad:
        return pc._stop(run, bad)
    before = pr.dhcsr_samples(res.facts.text)
    resume = pr.resume_after(before)
    run.report["state"] = {"dhcsr": [pr.decode_dhcsr(v) for v in before], "resume": resume}
    # A reset by an attempt that then crashed counts too.
    if any(f.reset_fallback for f in res.seen) or pr.reset_seen(before):
        return pc._stop(run, Issue("probe.regs-reset-detected", "error", pr.SESSION_ONE_RESET))
    if resume is None:
        return pc.fail(run, "DHCSR (0xE000EDF0) was not read twice; tan does not halt a core "
                    "whose run state is unknown")
    return resume


def resume_issues(res: js.SessionResult, resume: bool, reads: int = 1) -> list[Issue]:
    if not res.seen:  # the halt session never spawned
        return []
    if pc.no_target_output(res):  # no target output seen, but it may have been lost: hedge
        hedge = Issue("probe.resume-unconfirmed", "warning", pr.crash_resume_note())
        return [hedge] if resume else []
    why = pr.resume_problem(res.facts.text, resume, reads)
    return [Issue("probe.resume-unconfirmed", "warning", why)] if why else []


def regs(run: pc._Run) -> pc._Result:
    """tan-cli#1642: a DP-level SW-DP gate, session 1 (no halt, identity + DHCSR), then
    session 2 halts, reads the core and SCB registers and resumes only a running core."""
    refused = halt_precheck(run)
    if refused:
        return refused
    if run.taken.line:  # now, before J-Link starts, and with `--format json` too
        flash_stopped.say(f"probe regs: {run.taken.line}")
    bad = pc._dp_gate(run)
    if bad:  # nothing attached
        return pc._stop(run, bad)
    resume = _regs_state(run)
    if not isinstance(resume, bool):
        return resume
    res = pc.session(run, "regs", pr.halt_script(run.pre, resume))
    if not res.ok:  # the halt may have run: say whether the core was resumed
        issue = pc.session_issue(run, res, "the halt session failed", True)
        return pc._stop(run, issue, *resume_issues(res, resume))
    bad = halt_gate(run, res, "regs")
    if bad:  # the dump may be another core's: not returned
        return pc._stop(run, bad, *resume_issues(res, resume))
    return _regs_report(run, res.facts, resume)


def _regs_report(run: pc._Run, facts: JlinkFacts, resume: bool) -> pc._Result:
    res = pr.regs_result(facts.text, resume)
    run.report["regs"] = res.report
    issues = _regs_issues(run, res)
    why = pr.halt_reset(facts.text, bool(facts.reset_fallback))
    res.report["trusted"] = why is None
    if why:
        issues.insert(0, Issue("probe.regs-reset-detected", "error", why))
    rc = ExitCode.RUNTIME_FAILURE if any(i.severity == "error" for i in issues) else ExitCode.SUCCESS
    core = res.report.get("core", {})
    lines = [f"probe regs: {k} = {v}" for k, v in {**core, **res.report.get("scb", {})}.items()]
    if "exception" in res.report:
        lines.append(f"probe regs: IPSR = {res.report['ipsr']} ({res.report['exception']})")
    return pc._finish(run, rc, lines + [f"probe regs: {i.message}" for i in issues], *issues)
