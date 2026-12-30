# SPDX-License-Identifier: Apache-2.0
"""The J-Link sessions of `tan flash --ram`: the board check (the SW-DP ID), the core check,
for an image outside the TCM the two reads of the boot list (`flash_ram_memory`,
tan-cli#1699), the halt check (`flash_ram_halt`, tan-cli#1743), the load and the console read, in
that order (tan-cli#1693).

`tan.commands.jlink_runner` runs them, and its policy (`tan.core.jlink_session`) decides what
is repeated. This module builds the jobs and puts what they show into the entry's `jlink`
block: every failed attempt (`failedSessions[]`, tan-cli#1639), every reset J-Link did on its
own (`resetFallbacks`, tan-cli#1610) and the SW-DP ID. All sessions of a run are in one
transcript, `<build>/flash-logs/ram_run-<core>-<UTC>.log`."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from tan.commands import flash_cmd as fc
from tan.commands import jlink_runner as jr
from tan.commands.flash_read_session import tail
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core import probe_plan as pp
from tan.core import dhcsr, ram_cache
from tan.core import jlink_stop_messages as stops
from tan.core.core_proof import only_this_failed
from tan.core.jlink_crash import (
    BEFORE_TARGET,
    crash_refusal,
    crash_stage,
    last_attempt_crashed,
    last_start,
    touched_no_target,
)
from tan.core.jlink_ending import refused_start, session_end
from tan.core.jlink_output import (
    JlinkFacts, commands, may_hang, only_memory_failed, printed_version, reached, read,
    session_problem, version_text,
)
from tan.core.jlink_read_script import Only
from tan.core.jlink_session import Cause, Kind, Outcome
from tan.core.ram_fault import read_fault
from tan.core.ram_load_check import (
    halt_problem, image_may_run, keep_halted_problem, reset_fallbacks, stayed_halted_problem,
)
from tan.core.ram_preflight import PreflightWording, ram_run_wording, wrapper_in_use
from tan.core.ram_run import (
    FAULT_LINES,
    HE_AP_ADDR,
    RamImage,
    ap_verdict,
    ap_pin_lines,
    attached_core,
    core_check,
    core_check_script,
    halt_script,
    release_script,
    trouble_markers,
)
from tan.core.ram_start import check_session
from tan.envelope import Issue

#: The sessions that write nothing on the target.
_READ_ONLY = ("preflight", "coreCheck", "trailer", "bootList", "bootListHalted", "consoleRead")
#: `RamSessions.halted`
CHECKED, HP_CORE, OTHER_CORE, OTHER_BOARD = "checked", "hp-core", "other-core", "other-board"
#: tan-cli#1639: J-Link crashed in the last attempt of the board check.
CODE_JLINK_CRASHED = "flash.jlink-crashed"
_NOT_LOADED = "Nothing was loaded."


def with_cache_reset(image: RamImage, staged: str) -> RamImage:
    """`image` with the cache reset (`ram_cache`) and its files in the folder of the `staged` image."""
    folder = os.path.dirname(staged)
    for name, data in ram_cache.FILES.items():
        Path(folder, name).write_bytes(data)
    return replace(image, reset_caches=True, cache_folder=folder)


def record_reset_fallbacks(report: dict[str, Any], label: str, text: str) -> None:
    """Add the reset fallbacks a transcript of a `label` session shows to
    `jlink.resetFallbacks` (tan-cli#1610); `ram_warnings` turns them into
    `flash.ram-reset-fallback`."""
    total = report["jlink"].setdefault(
        "resetFallbacks", {"resetPin": 0, "connectUnderReset": 0, "sessions": []}
    )
    found = reset_fallbacks(text)
    for key, count in found.items():
        total[key] += count
    if any(found.values()):
        total["sessions"].append(label)


def _did_reset(out: Any) -> bool:
    return any(reset_fallbacks(out.text).values())


def unproven_core(facts: JlinkFacts) -> str | None:
    """Why the output does not prove that J-Link was attached to the right core to the end, or
    `None`. An exit status of 0 proves nothing: J-Link also gives it without a probe or a core."""
    problem = session_problem(facts)
    if problem is not None:
        return problem
    if facts.core_error or facts.attached is None:
        return "J-Link found no core"
    return "J-Link attached to the M55-HP core" if ap_verdict(facts.attached) == "hp" else None


def judged(out: Any) -> Any:
    """`out` with only the part of J-Link's own output that proves something (`last_start`). The
    core check, the halt check and the load session are all judged on it."""
    return replace(out, stdout=last_start(out.stdout, out.stderr))


def _never_at_the_target(out: Any) -> bool:
    """It is proven that nothing reached the target. By the rule of `js.classify` the output is no
    proof when tan ended J-Link while the probe was in use: J-Link can go on until the stop."""
    return ((out.idle if out.hung else not out.timed_out)
            and touched_no_target(out.stdout, out.stderr))


def _may_stay_halted(out: Any) -> bool:
    """For a session that halts the core. Without the last line of J-Link the output can be cut, so
    only a proof that nothing reached the target counts. J-Link V10.16 stops at a failed `halt` and
    the core runs on. When it came to the next command the core was halted. Measured with a healthy
    program (tan-cli#1749): when J-Link then ends at a command that it rejects itself, before
    `exec SetRestartOnClose = 0`, the core runs again (V10.16 and V9.74, 3 of 3 each). Not measured:
    an error from the target, such as a failed read, and a program that crashes. So it counts as
    halted: a `release` too many does no harm. V9.74 goes on after a failed halt, and then the core
    can still halt later. When a wrapper started J-Link twice, the last start does not show what the
    first one did."""
    if _never_at_the_target(out):
        return False
    facts = read(judged(out).text)
    return not facts.completed or facts.starts > 1 or "halt" in commands(out.text)[:-1]


def _added(places: list[str], place: str) -> list[str]:
    """`RamSessions.halted` with `place` as the last one."""
    return [*(p for p in places if p != place), place]


def _changed_nothing(out: Any, script: str) -> bool:
    """For the load session with `script`: it is proven that J-Link ended before the first write to the
    core or the memory. Before it, tan only switches off the watchdog (`ram_run.load_script`), and the
    old program can go on without that (tan-cli#1754)."""
    if not out.started or _never_at_the_target(out):
        return True
    lines = script.splitlines()
    first = next((n for n, line in enumerate(lines) if line.startswith("WReg ")), 0)
    return read(out.text).completed and not any(
        c.split()[:1] in (["WReg"], ["w4"], ["loadbin"]) and c not in lines[:first]
        for c in commands(out.text))


@dataclass(frozen=True)
class Refusal:
    """Why the run ends here. `probe`: the end of the `flash.probe-*` code when the probe is
    the reason; `code`: another issue code, `None` for `flash.entry-failed`."""

    text: str
    code: str | None = None
    probe: str | None = None
    #: `flash_ram_halt.let_run` also says that the core is no longer halted, when that is proven
    tell_released: bool = False


@dataclass
class RamSessions:
    """The sessions of one `--ram` run. `expected`: the SW-DP ID the board must show; `None`
    until the board check has read it, for a part tan does not know."""

    report: dict[str, Any]
    runner: jr.JlinkRunner
    options: tuple[str, ...]
    pre: list[str]
    wording: PreflightWording
    expected: str | None = None
    #: where `expected` comes from (`ram_preflight.expected_dpidr`)
    source: str = "measured"
    #: the DTCM of both cores (`core_proof.sizes`)
    dtcm_kb: dict[str, float] = field(default_factory=dict)
    #: warnings and notes about J-Link itself, for `ram_warnings`
    notes: list[Issue] = field(default_factory=list)
    #: warnings about the image; left out when the load session provably never reached the target
    load_notes: list[Issue] = field(default_factory=list)
    #: the core check showed the data cache that the load session can reset (`ram_cache`)
    resets_caches: bool = False
    #: what tan may have left halted, and nothing shows that it runs again: `CHECKED`, `HP_CORE`,
    #: `OTHER_CORE` or `OTHER_BOARD`
    halted: list[str] = field(default_factory=list)
    #: a later session reached another core or board, or tan refused to start it
    astray: bool = False
    #: it is not proven that the load session changed nothing
    changed: bool = False
    #: the load session proved that the RAM console was empty before the start (`ram_console_clear`),
    #: and J-Link did not reset the board when it read the console
    console_is_new: bool = False
    #: it did, or may have: the program in the flash memory ran before the read
    console_after_reset: bool = False
    _board_ok: bool = False
    #: `--assume-he` replaced evidence that the core check did not find
    assumed: bool = False
    #: the core check named the M55-HE's access port, so every other one is another core
    _named_he: bool = False

    def _run(self, label: str, job: jr.Job) -> js.SessionResult:
        """Run `job` and report it as session `label` (`preflight`, `coreCheck`, `trailer`,
        `bootList`, `haltCheck`, `bootListHalted`, `load`, `release` or `consoleRead`)."""
        res = self.runner.run(job)
        jlink = self.report["jlink"]
        for out in res.outputs:
            if label in ("coreCheck", "trailer", "bootList", "bootListHalted", "load"):
                jlink["resetFailures"] = list(dict.fromkeys(
                    [*jlink.get("resetFailures", ()), *trouble_markers(out.text)]))
            record_reset_fallbacks(self.report, label, out.text)
        self._keep_failures(label, res)
        self._note(res)
        return res

    def _keep_failures(self, label: str, res: js.SessionResult) -> None:
        """The failed attempts, for `jlink.failedSessions[]`. A load or console read with one
        attempt is reported by the entry itself, and a failed halt by `flash_ram_halt`."""
        jlink, total = self.report["jlink"], len(res.outputs)
        if total == 1 and label in ("haltCheck", "load", "consoleRead"):
            return
        for n, out in enumerate(res.outputs, 1):
            if n == total and res.ok:
                break
            stage = crash_stage(out.stdout, out.returncode, out.stderr)
            row = {"session": label, "attempt": n, "attempts": total, "crashStage": stage,
                   "rc": out.returncode, "transcriptTail": fc.transcript_tail(out.text),
                   "transcriptPath": self.runner.transcript_path}
            if self.runner.transcript_error is not None:
                row["transcriptError"] = self.runner.transcript_error
            jlink.setdefault("failedSessions", []).append(row)
            if stage == BEFORE_TARGET and n < total:
                jlink.setdefault("preTargetCrashRetries", []).append(
                    {"session": label, "attempt": n, "rc": out.returncode})
            if res.tried[n - 1] is Outcome.HUNG_BEFORE_TARGET and n < total:
                version = res.seen[n - 1].version
                jlink.setdefault("preTargetHangRetries", []).append(
                    {"session": label, "attempt": n,
                     "jlinkVersion": version_text(version) if version else None})
        if total > 1 and res.ok:
            self.retried(label)

    def retried(self, label: str) -> None:
        """`label` passed only on another try."""
        jlink = self.report["jlink"]
        jlink["retriedSessions"] = list(dict.fromkeys([*jlink.get("retriedSessions", ()), label]))

    def _note(self, res: js.SessionResult) -> None:
        """What the user cannot see otherwise. `flash.ram-session-retried` reports a repeated
        session, so only the other repeats (the probe check's, a wrapper's) are told here."""
        retried = js.retries(res) if len(res.outputs) < 2 else None
        if retried is not None:
            self.notes.append(Issue("probe.jlink-retried", "info", retried))
        if not res.stopped:
            self.notes.append(Issue("probe.jlink-not-stopped", "warning", js.MAY_STILL_RUN))
        doubt = res.firmware_doubt
        if doubt is not None and all(
                n.code != "probe.firmware-block-unconfirmed" for n in self.notes):
            self.notes.append(Issue("probe.firmware-block-unconfirmed", "warning",
                                    js.firmware_doubt_words(doubt)))

    def finish(self) -> None:
        """Put what holds for the whole run into the report; may be called more than once."""
        jlink, runner = self.report["jlink"], self.runner
        if not runner.attempts:
            return
        jlink["transcriptPath"] = runner.transcript_path
        if runner.transcript_error is not None:
            jlink["transcriptError"] = runner.transcript_error
        self.report["connection"] = runner.connection()

    def probe_refusal(self, res: js.SessionResult) -> Refusal | None:
        """The refusal when tan did not start the session, or another probe answered."""
        if res.refused:
            words, end = res.message() or res.problem or "", jr.refusal(self.runner.guard)
            if end == jr.STILL_RUNNING:
                return Refusal(words, "flash.jlink-still-running")
            if end == jr.EARLIER_OPEN:
                return Refusal(words, "flash.earlier-flash-open")
            if end == "busy":  # nothing is wrong with the probe
                return Refusal(words, "flash.probe-busy")
            loads = any(a.kind is Kind.RAM_LOAD for a in self.runner.attempts)
            if stops.is_early(words) and not loads:
                words += f" {_NOT_LOADED}"
            return Refusal(words, probe=end)
        if res.outcome is Outcome.PROBE_CHANGED:
            return Refusal(res.message() or "", probe="verify-failed")
        return None

    # -- the board check --

    def check_board(self) -> Refusal | None:
        """Read the SW-DP ID without `connect`, so without a possible reset, and compare it
        with the expected one. Without an expected one, the load must show the ID read here."""
        jlink = self.report["jlink"]
        res = self._run("preflight", jr.Job(
            Kind.IDENTIFY, "preflight", pp.dp_script(self.pre), check=self._board_problem,
            expected_dpidr=self.expected))
        jlink.update(preflightAttempts=len(res.outputs), crashRetriesBy="tan",
                     wrapperInUse=wrapper_in_use(os.environ), dpidr=res.facts.dpidr,
                     dpidrSource="preflight" if res.facts.dpidr else "none")
        refusal = self.probe_refusal(res)
        if refusal is not None:
            return refusal
        if not res.ok:
            return self._board_refusal(res)
        self.expected, self._board_ok = self.expected or res.facts.dpidr, True
        jlink["expectedDpidr"], jlink["expectedDpidrSource"] = self.expected, self.source
        return None

    def _board_problem(self, facts: JlinkFacts) -> str | None:
        state = pp.dpidr_state(self.expected, facts.dpidr)
        if facts.dpidr is None or state is not None:
            return self._id_words(facts)
        return session_problem(facts)

    def _id_words(self, facts: JlinkFacts) -> str:
        wanted = f"expected SW-DP IDR {self.expected} was not reported" if self.expected else (
            "no SW-DP ID was reported, so tan cannot tell which board is connected")
        if facts.dpidr is None:
            refused = facts.probe_refusal or facts.connect_error
            return wanted + (f" (J-Link reported `{refused}`)" if refused else "")
        return f"{wanted} -- the probe reported {facts.dpidr} instead"

    def _board_refusal(self, res: js.SessionResult) -> Refusal:
        note = transcript_note(self.report, "preflight")
        if res.cause is Cause.WRONG_CHIP:
            # A wrapper can start J-Link twice, and only one start met the other board.
            found = next((i for i in res.facts.dp_ids if pp.dpidr_state(self.expected, i)),
                         res.facts.dpidr)
            said = messages.wrong_chip(str(self.expected), str(found))
            return Refusal(f"{said[0].upper()}{said[1:]} {_NOT_LOADED}{note}")
        crash = self._crash("preflight", res)
        if crash is not None:
            return crash
        if res.words is not None or res.cause not in (None, Cause.CORE_UNREACHABLE):
            return Refusal(f"{res.message()} {_NOT_LOADED}{note}")
        if res.facts.completed and res.facts.dpidr is None:
            self.runner.cause, words = js.no_id(res.facts)  # `note` names the transcript
            return Refusal(f"{words} {_NOT_LOADED}{note}")
        return Refusal(f"{res.problem}. Refusing to {self.wording.onto} an unidentified board. "
                       f"{self.wording.selection}{note}")

    def _crash(self, label: str, res: js.SessionResult) -> Refusal | None:
        """The `flash.jlink-crashed` refusal when the last attempt crashed; its facts go to
        `jlink.crash`."""
        if not res.outputs or res.outcome is Outcome.TIMED_OUT or not last_attempt_crashed(
                res.outputs[-1].returncode):
            return None
        out, tries, path = res.outputs[-1], len(res.outputs), self.runner.transcript_path
        stage = crash_stage(out.stdout, out.returncode, out.stderr)
        self.report["jlink"]["crash"] = {
            "session": label, "rc": out.returncode, "stage": stage, "attempts": tries,
            "transcriptPath": path,
        }
        return Refusal(crash_refusal(label, out.returncode, stage, tries, path, before_load=True),
                       CODE_JLINK_CRASHED)

    # -- the sessions that connect --

    def check_core(self) -> js.SessionResult:
        """The core check (`ram_run.core_check_script`). J-Link also prints the size of the caches
        when it connects, which decides about the cache reset (tan-cli#1698)."""
        res = self._run("coreCheck", self._read_job("coreCheck", core_check_script(self.pre)))
        self._named_he = ap_verdict(res.facts.attached) == "he"
        self._judge_caches(res)
        return res

    @property
    def pinned(self) -> bool:
        """tan gives J-Link the access port of the M55-HE (always, since tan-cli#1753)."""
        return set(ap_pin_lines(HE_AP_ADDR)) <= set(self.pre)

    def unproven(self, res: js.SessionResult) -> str | None:
        """Why the halt check or the load session does not prove the core, or `None`: by the same
        rule as the core check, on J-Link's own output (a wrapper can print an old log to stderr).
        `--assume-he` covers here what it covered there, but not a second start of J-Link, unless
        the first one never reached the target (`judged`)."""
        why = unproven_core(res.facts)
        if why is not None or not res.outputs:
            return why
        out = judged(res.outputs[-1]).stdout
        verdict, evidence = core_check(out, self.pinned)
        if self.assumed and verdict != "conflict" and read(out).starts == 1:
            return None
        return evidence.get("problem") or (
            None if verdict == "he" else "J-Link did not name the core that tan checked")

    def _judge_caches(self, res: js.SessionResult) -> None:
        """One answer with the right size is enough: J-Link can misread the sizes of the caches
        when the program crashes all the time (tan-cli#1749)."""
        self.resets_caches = self.resets_caches or ram_cache.known(res.facts.text)
        self.load_notes = [n for n in self.load_notes if n.code != "flash.ram-caches-not-reset"]
        if not self.resets_caches:
            self.load_notes.append(Issue(
                "flash.ram-caches-not-reset", "warning", ram_cache.not_reset(res.facts.text)))

    def read_memory(self, label: str, script: str, **job: Any) -> js.SessionResult:
        """One read of `boot_list_reader`; `job`: fields of `jlink_runner.Job`."""
        return self._run(label, replace(self._read_job(label, script), **job))

    def read_console(self, script: str, text_read: Callable[[str], bool]) -> js.SessionResult:
        """`text_read`: the output holds the whole console. With `-ExitOnError 1` J-Link can end
        with an error when the core cannot answer the reads behind it (`ram_run.FAULT_LINES`);
        the console still counts then. Every other failure stays one."""
        def enough(out: Any) -> bool:
            # 128 and more, and below 0, is a signal, a crash or a Windows status.
            return (0 < out.returncode < 128 and not last_attempt_crashed(out.returncode)
                    and not _did_reset(out) and only_memory_failed(read(out.text), FAULT_LINES[0])
                    and text_read(out.stdout))

        job = self._read_job("read", script)
        return self._run("consoleRead", replace(job, enough=enough))

    def core_after_start(
        self, res: js.SessionResult, console: Callable[[str], str]
    ) -> tuple[dict[str, Any] | None, bool]:
        """`(ram.coreAtConsoleRead, J-Link reset the board)` of a console read; `console`: the text
        in an output. After a reset the core runs what is in the flash memory, so there is no
        state then. A text that can be from another program proves no crash. Of a session that failed
        only a proven crash counts, and only when the right probe and chip answered."""
        if not res.outputs or any(_did_reset(out) for out in res.outputs):
            return None, bool(res.outputs)
        transcript = res.outputs[-1].stdout
        core = read_fault(transcript, console(transcript) if self.console_is_new else "")
        if res.ok or core is None:
            return core, False
        proven = (core["crashed"] and reached(res.facts, FAULT_LINES[0])
                  and js.identity_in(res.facts, self.expected) is None)
        return core if proven else None, False

    def _read_job(self, label: str, script: str) -> jr.Job:
        return jr.Job(Kind.READ, label, script, self.options, check=self._read_problem,
                      expected_dpidr=self.expected)

    def _read_problem(self, facts: JlinkFacts) -> str | None:
        if js.identity_in(facts, self.expected) is js.Identity.WRONG_CHIP:
            return "another SW-DP ID than the expected one answered"
        return check_session(facts.text, loadbin=False)

    def check_halt(self) -> js.SessionResult:
        """One try to halt the core and leave it halted (`flash_ram_halt`)."""
        before, self.halted = self.halted, [CHECKED]  # until the output is known
        tried = sum(a.session == "haltCheck" for a in self.runner.attempts)
        res = self._run("haltCheck", replace(
            self._read_job("haltCheck", halt_script(self.pre)), check_output=self._halt_problem,
            first_try=tried + 1,
            # The proof of the core may stay unread (tan-cli#1756).
            enough=lambda out: only_this_failed(out) and self._halt_problem(out) is None))
        place = self._place(res)
        # One assignment: a signal can end tan between two lines, and must find the core in it.
        self.halted = (_added(before, place) if any(map(_may_stay_halted, res.outputs))
                       else before)
        self._judge_caches(res)
        return res

    def read_halted(self, label: str, script: str, **job: Any) -> js.SessionResult:
        """One read of `boot_list_reader` after `check_halt`, which left the core halted. DHCSR must prove
        the halt in front of the reads and behind them, and no reset may show in between."""
        def problem(out: Any) -> str | None:
            return self._halt_problem(out) or stayed_halted_problem(judged(out).stdout)

        def once(_tries: int) -> js.SessionResult:
            return self._run(label, replace(
                self._read_job(label, script), check_output=problem, **job))

        # No repeat: `tried` only refuses here every script that does more than halt and read.
        res = jr.tried(Only.HALTS, once, lambda _res: None)
        place = self._place(res)
        if any(map(_may_stay_halted, res.outputs)):
            self.halted = _added(self.halted, place)
        return res

    def _halt_problem(self, out: Any) -> str | None:
        out = judged(out)
        facts = read(out.text)
        return (self._read_problem(facts) or halt_problem(facts.text)
                or keep_halted_problem(out.stdout))

    def _place(self, res: js.SessionResult) -> str:
        """What a session after the checks reached (`halted`)."""
        wrong = js.identity_in(res.facts, self.expected)
        if res.outcome is Outcome.PROBE_CHANGED or wrong is js.Identity.WRONG_CHIP:
            place = OTHER_BOARD
        elif wrong is not None:
            place = HP_CORE
        else:  # `attached` is `None` when the output names no core at all
            other = self._named_he and res.facts.attached is not None and (
                ap_verdict(res.facts.attached) != "he")
            conflict = core_check(res.facts.text, self.pinned)[0] == "conflict"
            place = OTHER_CORE if other or conflict else CHECKED
        self.astray = self.astray or res.refused or place != CHECKED
        return place

    def release(self) -> None:
        """Let the core run again, when it is the only thing that may be halted and the load
        provably changed nothing. After a session at another core or board tan sends no `go`: it
        could reach that one again. Without `-ExitOnError`: `go` is an error when the core runs
        already. The reason of the failure before it stays the one in `data.connection`."""
        if self.halted != [CHECKED] or self.astray or self.changed:
            return
        cause = self.runner.cause
        options = self.options[: self.options.index("-ExitOnError")]
        res = self._run("release", replace(
            self._read_job("release", release_script(self.pre)), options=options))
        self.runner.cause = cause
        values = dhcsr.samples(res.facts.text)
        place = self._place(res)
        # `dhcsr.NO_ANSWER` has `S_HALT` too.
        if (res.ok and place == CHECKED and unproven_core(res.facts) is None and values
                and values[-1] & (dhcsr.C_DEBUGEN | dhcsr.S_HALT) == dhcsr.C_DEBUGEN):
            self.halted = []

    def load(
        self, script: str, timeout_s: float | None, problem: Callable[[Any], str | None]
    ) -> js.SessionResult:
        """Load and start the image. Never cut short, and run again only after a crash proven
        to have ended before the target. The output must name the probe and the SW-DP ID."""
        res = self._run("load", jr.Job(
            Kind.RAM_LOAD, "ram-load", script, self.options,
            check_output=lambda out: problem(judged(out)),
            expected_dpidr=self.expected, timeout_s=timeout_s, identify=lambda: self._board_ok))
        if res.script is not None:  # the runner may have put the probe's serial in front
            self.report["plan"]["jlinkScript"] = res.script.splitlines()
        # A crash can lose the echo of `loadbin`, so only a proof that nothing ran counts.
        if any(o.started and not touched_no_target(o.stdout, o.stderr) for o in res.outputs):
            self.notes += self.load_notes
        # A load that came to `go` started the core, and J-Link can do that too. One that was cut off
        # before leaves it halted, also when nothing was written yet.
        place, self.changed = self._place(res), not all(
            _changed_nothing(out, script) for out in res.outputs)
        if any("go" in commands(o.text) or image_may_run(o.stdout) for o in res.outputs):
            self.halted = [p for p in self.halted if p != place]
        elif self.changed:
            self.halted = _added(self.halted, place)
        return res


def probe_wording(ctx: Any, target: Any) -> PreflightWording:
    """The RAM-run refusal wording for the selector in use: the CLI's, else the
    manifest's own `jlink_serial` (not the one `--probe-usb-path` resolved to)."""
    serial = target.flash_args.get("jlink_serial") if isinstance(target.flash_args, dict) else None
    return ram_run_wording(
        probe_usb_path=ctx.probe_usb_path, probe_serial=ctx.probe_serial,
        manifest_serial=serial if isinstance(serial, str) else None,
    )


def transcript_note(report: dict[str, Any], label: str) -> str:
    """` [<label>: N failed attempt(s) of M, last rc=R; J-Link transcript: PATH]` for a
    refusal message, or "" when no attempt of `label` failed."""
    kept = [s for s in report.get("jlink", {}).get("failedSessions", ()) if s["session"] == label]
    if not kept:
        return ""
    last = kept[-1]
    where = last.get("transcriptPath") or f"not saved ({last.get('transcriptError')})"
    return (
        f" [{label}: {len(kept)} failed attempt(s) of {last['attempts']}, last rc={last['rc']}; "
        f"J-Link transcript: {where}]"
    )


def retry_note(report: dict[str, Any], label: str) -> str:
    """` (after a retried pre-target JLinkExe crash)`, or `hang`, for a refusal of `label` when
    tan retried one in it, else ""."""
    jlink = report.get("jlink") or {}
    for key, what in (("preTargetCrashRetries", "crash"), ("preTargetHangRetries", "hang")):
        if any(r["session"] == label for r in jlink.get(key, ())):
            return f" (after a retried pre-target JLinkExe {what})"
    return ""


def retried_warning(entry_id: str, report: dict[str, Any]) -> str | None:
    """The `flash.ram-session-retried` text when a session passed only on a retry, else
    `None`."""
    jlink = report.get("jlink") or {}
    retried = jlink.get("retriedSessions") or []
    if not retried:
        return None
    early = sorted({r["session"] for r in jlink.get("preTargetCrashRetries", ())})
    parts = []
    read_only_retried = [s for s in retried if s in _READ_ONLY]
    if read_only_retried:
        one = len(read_only_retried) == 1
        parts.append(
            f"{', '.join(read_only_retried)} {'writes' if one else 'write'} nothing, so "
            f"{'its retry' if one else 'their retries'} cannot change the board"
        )
    halts = len(jlink.get("sessionRetries", ())) if "haltCheck" in retried else 0
    if halts:
        first = "try" if halts == 1 else f"{halts} tries"
        parts.append(f"the core did not halt at the first {first}, and haltCheck loads nothing")
    if early:
        parts.append(
            f"JLinkExe crashed in {', '.join(early)} while opening the emulator, before "
            "any target command, so the failed attempt touched nothing"
        )
    hung = jlink.get("preTargetHangRetries", ())
    if hung:
        version = next((r["jlinkVersion"] for r in hung if r["jlinkVersion"]), None)
        parts.append(
            f"J-Link{f' {version}' if version else ''} hung in "
            f"{', '.join(sorted({r['session'] for r in hung}))} before it reached the board, so "
            "the failed attempt loaded and read nothing; tan stopped it, so the board may have "
            "been reset"
            + ("; update the J-Link software"
               if may_hang(printed_version(f"DLL version {version}")) else "")
        )
    return (
        f"{entry_id}: the {', '.join(retried)} session failed and passed on a retry "
        f"({'; '.join(parts)}); the J-Link transcript with every attempt: "
        f"{jlink.get('transcriptPath') or 'not saved'}"
    )


def _own_words(out: Any) -> str:
    """What J-Link said about a failure. It prints to stdout, and a wrapper adds its own lines to
    stderr, so stderr counts only when stdout is empty: then J-Link did not run."""
    if stops.refused_without_reason(out.stdout, out.stderr):
        return "the J-Link wrapper refused to start J-Link and gave no reason"
    if not out.stdout.strip():
        return tail(out) or "J-Link failed"
    return (session_problem(read(out.stdout)) or fc._capture_tail(replace(out, stderr=""))
            or "J-Link failed")


def wrapper_failure(res: js.SessionResult) -> str | None:
    """Why the load session failed, when no J-Link shows in its output. That nothing was loaded is said only
    when J-Link certainly did not start."""
    out = res.outputs[-1]
    line = read(out.text).foreign_line
    if refused_start(out.stdout, out.stderr):
        said = res.message()
        if said is None:  # the exit status of the wrapper is 0
            said = (stops.stopped_early(res.program, out.returncode, line, False) if line else
                    stops.no_reason(res.program or "JLinkExe", out.returncode))
        return f"{said} {_NOT_LOADED}"
    if line is None or out.success or res.cause is not None:
        return None
    if session_end(out.stdout, out.stderr, out.returncode, started=out.started).started:
        # The lines of a wrapper are on stderr.
        return stops.failed(res.program, out.returncode, read(out.stderr).foreign_line or line)
    return f"{stops.stopped_early(res.program, out.returncode, line, False)} {_NOT_LOADED}"


def check_summary(
    res: js.SessionResult, pinned: bool
) -> tuple[str, dict[str, Any], str | None, str, list[dict[str, Any]]]:
    """`(verdict, evidence, session error or None, transcript, attempts)` of the core
    check: the last attempt decides, except that an HP access port named by ANY attempt
    (a crashed one included) makes it `hp`, which `--assume-he` never overrides.
    `attempts` is every attempt's rc, verdict, access port, session error and crash stage
    (`before-target`, `after-target`, or `None` when it did not crash). `pinned`: see
    `core_check`."""
    rows, attempts = [], []
    for n, out in enumerate(res.outputs, 1):
        text = out.text
        bad = None if out.success else _own_words(out)
        bad = bad or check_session(text, loadbin=False)
        verdict, evidence = ("unreadable", {}) if bad else core_check(judged(out).stdout, pinned)
        rows.append((verdict, evidence, bad, text))
        attempts.append({"attempt": n, "rc": out.returncode, "verdict": verdict,
                         "apAddr": (attached_core(text) or {}).get("apAddr"), "sessionError": bad,
                         "crashStage": crash_stage(out.stdout, out.returncode, out.stderr)})
    if not rows:  # J-Link did not start
        return "unreadable", {}, res.message() or res.problem, "", []
    verdict, evidence, bad, text = rows[-1]
    hp = [r[3] for r in rows if ap_verdict(attached_core(r[3])) == "hp"]
    if hp and verdict != "hp":
        # The evidence is the attempt that named the HP port, not a later one.
        verdict, evidence = "hp", core_check(hp[0], pinned)[1]
    return verdict, evidence, bad, text, attempts
