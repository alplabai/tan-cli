#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The board repeat test: run `tan` many times against one real board (tan-cli#1693).

A person runs this before every tan release. How to run it and what a failure means is in
docs/board-repeat-test.md. Standard library only.

It uses `tan` as a customer does and starts no J-Link program itself. A run is judged by the
`--format json` output and the exit code alone. The J-Link version and the probe firmware are in
no JSON field, so they are read from the transcript files whose paths the JSON names.

Three rules the code below keeps:

* A value that is not known is never written as 0 and never counts as a pass.
* A flash that failed is not repeated, and a flash is never killed: it may be writing.
* `summary.md` is made for a public issue. Only text that passes the patterns in
  "what may appear in the public summary" goes into it.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

STAGES = ("connections", "ram", "flash")
#: The counts the release test asks for (point 3 of tan-cli#1693).
RELEASE_RUNS = {"connections": 300, "ram": 50, "flash": 20}
#: Seconds before a run counts as hanging.
LIMITS = {"connections": 120.0, "ram": 300.0, "flash": 300.0}
#: How long to go on waiting for a flash after its limit before leaving it alone.
FLASH_GRACE_S = 3600.0
#: At most this share of runs may contain a retry the user did not see: 1 in 100.
RUNS_PER_RETRY = 100

EXIT_PASS, EXIT_FAIL, EXIT_INCOMPLETE = 0, 1, 2

#: The first tan whose `probe identify` always reports its retry (`probe.jlink-retried`).
#: An older one retried without saying so, or not at all.
PROBE_RETRY_SINCE = (0, 9, 0, 3)
#: Set when a wrapper sits between tan and JLinkExe. It can retry where tan cannot see it.
WRAPPER_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE")
#: Environment settings that change how tan connects or whether it writes.
NOTED_ENV = (*WRAPPER_ENV, "TAN_JLINK", "ALP_FLASH_FORCE")

#: tan refused because an option is missing: what to add.
NEEDS_OPTION = {
    "flash.confirm-required": "--confirm",
    "flash.probe-ambiguous": "--probe-usb-path or --probe-serial",
    "flash.atoc-replacement-unacknowledged": "--flash-arg=--atoc-unqueryable",
}
#: tan refused because the project or the command line does not fit the test.
SETUP_CODES = {
    "cli.parse-error", "flash.manifest-not-found", "flash.manifest-invalid",
    "flash.slice-not-built", "flash.nothing-matched", "flash.sdk-root-not-found",
    "flash.ram-image-not-ram-linked", "flash.ram-run-only-project", "flash.ram-core-unsupported",
    "flash.mram-image-not-mram-linked",
}

OK, FAILED, MISMATCH = "ok", "failed", "read-back mismatch"
TIMEOUT, UNKNOWN, STOPPED = "time limit", "state unknown", "stopped by the user"
SETUP = "could not run"
#: Results that say nothing about the board.
NOT_COUNTED = {STOPPED, SETUP}


class CannotRun(Exception):
    """The test cannot start or go on. `args[0]` is public; `detail` stays on this machine."""

    def __init__(self, public: str, detail: str = "") -> None:
        super().__init__(public)
        self.detail = detail


# ── reading what tan reported ───────────────────────────────────────────────


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def parse_envelope(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) and "exitCode" in value else None


def issue_codes(envelope: dict[str, Any] | None) -> list[str]:
    return [str(i.get("code")) for i in _dicts(_dict(envelope).get("issues"))]


def entries_of(envelope: dict[str, Any] | None) -> list[dict[str, Any]]:
    return _dicts(_dict(_dict(envelope).get("data")).get("entries"))


def judge(stage: str, returncode: int, envelope: dict[str, Any] | None) -> tuple[str, str]:
    """`(result, reason)` for a run that ended by itself. Success must be shown, not assumed."""
    if envelope is None:
        return FAILED, "tan printed no JSON result"
    if "flash.readback-mismatch" in issue_codes(envelope):
        return MISMATCH, "the board does not hold the image that was written"
    if returncode != 0 or envelope.get("ok") is not True or envelope.get("exitCode") != 0:
        return FAILED, "tan reported an error"
    if stage == "connections":
        identity = _dict(_dict(envelope.get("data")).get("identity"))
        if isinstance(identity.get("dpidr"), str):
            return OK, ""
        return FAILED, "tan reported success but no chip ID"
    done = [e for e in entries_of(envelope) if e.get("status") != "skipped"]
    if not done or any(e.get("status") != "ok" for e in done):
        return FAILED, "tan reported success but nothing was started or written"
    if stage == "ram":
        if all(_dict(e.get("ram")).get("loaded") is True for e in done):
            return OK, ""
        return FAILED, "tan reported success but no program loaded into RAM"
    return _judge_readback(done)


def _judge_readback(entries: list[dict[str, Any]]) -> tuple[str, str]:
    """Every written region must be read back in a new J-Link session and match. A match inside
    the write session is not enough: J-Link may answer that one from its cache."""
    for entry in entries:
        jlink = _dict(entry.get("jlink"))
        readback = _dict(jlink.get("readback"))
        regions = _dicts(readback.get("regions"))
        if any(r.get("match") is False for r in regions):
            return MISMATCH, "the board does not hold the image that was written"
        if _dict(jlink.get("freshReadback")).get("state") == "differs":
            return MISMATCH, "a second read-back after the reset gave different data"
        written = {w.get("address") for w in _dicts(_dict(entry.get("plan")).get("writes"))}
        matched = {r.get("address") for r in regions if r.get("match") is True}
        if readback.get("ok") is not True or not written or not written <= matched:
            return FAILED, "the flash was not read back"
        if jlink.get("verification") != "readback-verified":
            return FAILED, "the flash was not confirmed by a read-back in a new session"
    return OK, ""


def version_key(version: str | None) -> tuple[int, ...] | None:
    """`0.9.0-rc3.dev0` -> `(0, 9, 0, 2)`: a `.devN` build comes before its release."""
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-rc(\d+))?(\.dev\d+|-dev)?", version or "")
    if match is None:
        return None
    major, minor, patch = (int(match.group(n)) for n in (1, 2, 3))
    rc = int(match.group(4)) if match.group(4) else 9999
    return major, minor, patch, rc - 1 if match.group(5) else rc


def hidden_retries(
    stage: str, envelope: dict[str, Any] | None, tan_version: str | None, wrapped: bool = False
) -> int | None:
    """How often tan repeated a J-Link session in this run, or `None` when this tan does not say.

    Newer versions list every attempt in `data.connection`. Before that `probe` reported a retry
    as an issue, `flash --ram` listed its failed sessions, and `flash` reported nothing."""
    if envelope is None or wrapped:
        return None
    data = _dict(envelope.get("data"))
    attempts = _dict(data.get("connection")).get("attempts")
    if isinstance(attempts, list):
        numbers = [_dict(a).get("attempt") for a in attempts]
        if not all(isinstance(n, int) for n in numbers):
            return None
        return sum(1 for n in numbers if n > 1)
    if stage == "connections":
        known = version_key(tan_version)
        if known is None or known < PROBE_RETRY_SINCE:
            return None
        return issue_codes(envelope).count("probe.jlink-retried")
    if stage == "ram":
        total = 0
        for entry in entries_of(envelope):
            jlink = _dict(entry.get("jlink"))
            if "preflightAttempts" not in jlink or jlink.get("wrapperInUse") is not False:
                return None
            total += sum(
                1 for s in _dicts(jlink.get("failedSessions"))
                if int(s.get("attempt") or 0) < int(s.get("attempts") or 0)
            )
        return total if entries_of(envelope) else None
    return None


def transcript_paths(value: Any) -> Iterator[str]:
    """Every transcript file the JSON names, in order."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("transcriptPath", "transcript") and isinstance(item, str):
                yield item
            else:
                yield from transcript_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from transcript_paths(item)


def jlink_facts(text: str) -> tuple[set[str], set[str]]:
    """`(versions, firmware strings)` in one transcript."""
    versions = re.findall(r"^(?:SEGGER J-Link Commander|DLL version) (V\d+\.\d+[a-z]?)\b", text, re.M)
    firmware = re.findall(r"^Firmware: (.+?)\s*$", text, re.M)
    return set(versions), set(firmware)


# ── running tan ─────────────────────────────────────────────────────────────


class StopRequests:
    """Counts Ctrl-C (and a request to end) instead of being interrupted by it."""

    def __init__(self) -> None:
        self.count = 0

    def _handle(self, _signum: int, _frame: Any) -> None:
        self.count += 1

    def install(self) -> None:
        for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self._handle)


@dataclass
class Ended:
    seconds: float
    returncode: int | None = None  # None: did not end by itself
    timed_out: bool = False
    stopped: bool = False  # by a second Ctrl-C
    cleaned: bool = True  # False: something tan started may still be running
    pid: int = 0


def run_program(
    argv: list[str], out: Path, err: Path, limit: float, stop: StopRequests, *,
    writes: bool = False, say: Callable[[str], None] = print,
) -> Ended:
    """Run `argv` for at most `limit` seconds. With `writes` it is never killed: at the limit this
    waits on, and after `FLASH_GRACE_S` or another Ctrl-C it leaves the program running.

    Output goes to files, not pipes: a surviving child cannot block this program, and a flash
    that is left alone can still print its result."""
    own_group: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
        else {"start_new_session": True}  # so Ctrl-C reaches this program only
    )
    started = time.monotonic()
    with out.open("wb") as out_file, err.open("wb") as err_file:
        proc = subprocess.Popen(  # noqa: S603 -- the tan the user named
            argv, stdin=subprocess.DEVNULL, stdout=out_file, stderr=err_file, **own_group)
    late_since: int | None = None  # the Ctrl-C count when a flash passed its limit
    while True:
        try:
            code = proc.wait(timeout=0.1)
            return Ended(time.monotonic() - started, code, late_since is not None, pid=proc.pid)
        except subprocess.TimeoutExpired:
            pass
        seconds = time.monotonic() - started
        if writes:
            if late_since is None and seconds > limit:
                late_since = stop.count
                say("The flash passed its time limit. STATE UNKNOWN: it may still be writing, so it "
                    "is not stopped. Do not unplug or reset the board. Waiting for tan to end; "
                    "Ctrl-C now leaves tan running and ends this test.")
            elif late_since is not None and (
                    stop.count > late_since or seconds > limit + FLASH_GRACE_S):
                return Ended(seconds, None, timed_out=True, cleaned=False, pid=proc.pid)
        elif seconds > limit or stop.count >= 2:
            cleaned = kill_tree(proc)
            return Ended(seconds, None, timed_out=seconds > limit, stopped=seconds <= limit,
                         cleaned=cleaned, pid=proc.pid)


def kill_tree(proc: subprocess.Popen) -> bool:
    """Stop `proc` and everything below it; whether all of it is gone."""
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            done = subprocess.run(  # noqa: S603
                [str(taskkill), "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                timeout=30, check=False)
            proc.wait(timeout=10)
            return done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            proc.kill()  # reaches tan only, not what it started
            return False
    # tan can start J-Link in a process group of its own, so killing tan's group is not enough.
    # Each process is stopped before its children are listed, so that none starts another.
    family: list[int] = []
    waiting = [proc.pid]
    while waiting:
        for pid in waiting:
            _send(pid, signal.SIGSTOP)
        family += waiting
        parents = _parents()
        waiting = [p for p, parent in parents.items() if parent in family and p not in family]
    for pid in reversed(family):
        _send(pid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        return False
    end = time.monotonic() + 5
    while any(_alive(pid) for pid in family[1:]):
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def _send(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except OSError:
        pass  # already gone; `_alive` finds one that is not


def _stat(pid: int | str) -> list[str]:
    """`[state, parent, ...]` from Linux's /proc; the program name before it may hold spaces."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()
    except OSError:
        return []


def _alive(pid: int) -> bool:
    if Path("/proc/self/stat").exists():
        return (_stat(pid) or ["X"])[0] not in ("Z", "X")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


def _parents() -> dict[int, int]:
    """`{process: its parent}`, looked up once per call and only to stop our own children."""
    if Path("/proc/self/stat").exists():
        rows = ((name, _stat(name)) for name in os.listdir("/proc") if name.isdigit())
        return {int(name): int(stat[1]) for name, stat in rows if len(stat) > 1}
    try:  # macOS
        listing = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
                                 timeout=10, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {int(a): int(b) for a, b in (line.split() for line in listing.splitlines() if line)}


# ── the record and the verdict ──────────────────────────────────────────────


@dataclass
class Report:
    """Everything the test knows. `runs` holds one dict per tan run, in order."""

    planned: dict[str, int]
    tan_version: str | None = None
    system: str = "unknown"
    som: str | None = None
    options: list[str] = field(default_factory=list)
    environment: list[str] = field(default_factory=list)
    will_write: list[dict[str, Any]] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # public text: why it is incomplete
    details: list[str] = field(default_factory=list)  # private text, for the JSON file only
    current: dict[str, Any] | None = None  # the run in progress
    finished: bool = False

    def of(self, stage: str) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["stage"] == stage and r["result"] not in NOT_COUNTED]

    def counted(self) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["result"] not in NOT_COUNTED]

    def check(self, when: str, key: str) -> str | None:
        """The one J-Link version or firmware string the check before / after the test saw."""
        for run in self.runs:
            if run["stage"] == when and len(run[key]) == 1:
                return run[key][0]
        return None

    def seen(self, key: str) -> list[str]:
        return sorted({value for run in self.runs for value in run[key]})


def verdict(report: Report) -> tuple[int, list[str]]:
    """`(exit code, reasons)`. A proven failure wins over a missing value."""
    failures: list[str] = []
    missing = list(report.problems)
    counted = report.counted()
    for stage in ("before", *STAGES, "after"):
        bad = [r for r in report.of(stage) if r["result"] != OK]
        if bad:
            name = stage if stage in STAGES else f"check {stage} the test"
            failures.append(f"{name}: {len(bad)} of {len(report.of(stage))} runs failed")
    known = sum(r["retries"] or 0 for r in counted)
    if known * RUNS_PER_RETRY > len(counted):
        failures.append(f"too many hidden retries: {known} in {len(counted)} runs, "
                        f"at most 1 in {RUNS_PER_RETRY} is allowed")
    blind = [name for name, stages in (*((s, (s,)) for s in STAGES),
                                       ("the checks before and after", ("before", "after")))
             if any(r["retries"] is None for s in stages for r in report.of(s))]
    if blind:
        missing.append(f"hidden retries are not visible in: {', '.join(blind)}")
    for key, name in (("jlink", "J-Link version"), ("firmware", "probe firmware")):
        if len(report.seen(key)) > 1:
            failures.append(f"the {name} changed during the test")
        elif report.check("before", key) is None or report.check("after", key) is None:
            missing.append(f"the {name} is not known both before and after the test")
    for stage, planned in report.planned.items():
        if len(report.of(stage)) < planned:
            missing.append(f"{stage}: only {len(report.of(stage))} of {planned} runs were done")
    if failures:
        return EXIT_FAIL, failures + missing
    return (EXIT_INCOMPLETE if missing or not report.finished else EXIT_PASS), missing


def full_release_test(report: Report) -> bool:
    return all(report.planned.get(s, 0) >= n for s, n in RELEASE_RUNS.items())


# ── what may appear in the public summary ───────────────────────────────────

_PUBLIC = {
    "tan": r"\d+\.\d+\.\d+[0-9a-z.\-]{0,20}",
    "jlink": r"V\d+\.\d+[a-z]?",
    "firmware": r"J-(?:Link|Trace)[A-Za-z0-9 .\-]{0,40} compiled [A-Z][a-z]{2} +\d{1,2} \d{4} \d\d:\d\d:\d\d",
    "system": r"(?:Linux|Windows|macOS)[A-Za-z0-9 .,()/_\-]{0,60}",
    "som": r"E1M[A-Z0-9\-]{1,30}",
    "code": r"[a-z][a-z0-9]*(?:\.[a-z0-9\-]{1,60}){1,2}",
}


def public(kind: str, value: str | None) -> str:
    if not value:
        return "not known"
    if re.fullmatch(_PUBLIC[kind], value):
        return value
    return "not shown (unexpected text, see the JSON file)"


def _before_after(report: Report, key: str) -> str:
    before, after = report.check("before", key), report.check("after", key)
    if len(report.seen(key)) > 1:
        return "CHANGED: " + ", ".join(public(key, v) for v in report.seen(key))
    if before and before == after:
        return f"{public(key, before)} (the same before and after)"
    return f"before: {public(key, before)}; after: {public(key, after)}"


def _retries_text(runs: list[dict[str, Any]]) -> str:
    blind = sum(1 for r in runs if r["retries"] is None)
    known = sum(r["retries"] or 0 for r in runs)
    if not runs:
        return "-"
    if blind == len(runs):
        return "not visible"
    return str(known) if not blind else f"at least {known} (not visible in {blind} runs)"


def summary(report: Report) -> str:
    code, reasons = verdict(report)
    word = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_INCOMPLETE: "INCOMPLETE"}[code]
    if code == EXIT_FAIL and not report.finished:
        word = "FAIL (incomplete)"
    lines = [f"## Board repeat test: {word}", ""]
    if full_release_test(report):
        lines.append("Counts: the full release test.")
    else:
        lines.append("Counts: only part of the release test, which needs "
                     + ", ".join(f"{n} {s}" for s, n in RELEASE_RUNS.items()) + ".")
    given = [f"`{o}`" for o in (*report.options, *report.environment)]
    lines += [
        "", "| | |", "|---|---|",
        f"| tan | {public('tan', report.tan_version)} |",
        f"| J-Link | {_before_after(report, 'jlink')} |",
        f"| Probe firmware | {_before_after(report, 'firmware')} |",
        f"| Operating system | {public('system', report.system)} |",
        f"| SoM type | {public('som', report.som)} |",
        f"| Extra options and settings | {', '.join(given) or 'none'} |",
        "", "| Stage | Runs | Failures | Hidden retries | Median | Slowest |",
        "|---|---|---|---|---|---|",
    ]
    for stage in (*STAGES, "before and after"):
        runs = report.of(stage) if stage in STAGES else report.of("before") + report.of("after")
        planned = report.planned.get(stage, 0) if stage in STAGES else 2
        if not planned:
            lines.append(f"| {stage} | not selected | - | - | - | - |")
            continue
        times = [r["seconds"] for r in runs]
        timing = (f"{statistics.median(times):.1f} s | {max(times):.1f} s" if times else "- | -")
        lines.append(
            f"| {stage} | {len(runs)} of {planned} | "
            f"{sum(1 for r in runs if r['result'] != OK)} | {_retries_text(runs)} | {timing} |")
    if reasons:
        lines += ["", "Why it is not a pass:", "", *(f"- {r}" for r in reasons)]
    if given:
        lines += ["", "Options were given, so this run does not show that one board works with none."]
    bad = [r for r in report.runs if r["result"] != OK]
    if bad:
        lines += ["", "| Run | Result | Issue codes |", "|---|---|---|"]
        for run in bad[:20]:
            codes = ", ".join(f"`{public('code', c)}`" for c in run["errorCodes"]) or "-"
            reason = f": {run['reason']}" if run["reason"] else ""
            lines.append(f"| {run['stage']} {run['number']} | {run['result']}{reason} | {codes} |")
        if len(bad) > 20:
            lines.append(f"| {len(bad) - 20} more | see the JSON file | |")
    return "\n".join(lines) + "\n"


# ── the test ────────────────────────────────────────────────────────────────


class Test:
    __test__ = False  # not a pytest class

    def __init__(self, args: argparse.Namespace, tan: str, output: Path, stop: StopRequests):
        self.args, self.tan, self.output, self.stop = args, tan, output, stop
        self.report = Report(planned={s: getattr(args, s) for s in args.stage})
        self.wrapped = any(os.environ.get(key) for key in WRAPPER_ENV)
        self.report.environment = [key for key in NOTED_ENV if os.environ.get(key)]
        self.board_left_alone = False  # a flash may still be writing: touch nothing
        self.started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # -- command lines --

    def _options(self, stage: str) -> list[str]:
        args, out = self.args, []
        for flag in ("core", "probe_usb_path", "probe_serial"):
            if getattr(args, flag) is not None:
                out += ["--" + flag.replace("_", "-"), getattr(args, flag)]
        if stage in ("ram", "flash") and args.confirm:
            out.append("--confirm")
        return out + getattr(args, f"{stage}_arg")

    def command(self, stage: str) -> list[str]:
        base = {
            "connections": ["probe", "identify"],
            "ram": ["flash", self.args.ram_project, "--ram"],
            "flash": ["flash", self.args.flash_project, "--readback"],
        }[stage]
        return [*base, *self._options(stage), "--format", "json"]

    def note_options(self) -> None:
        """The names of the options given, never their values: those can identify a bench."""
        given: list[str] = []
        for stage in self.report.planned:
            given += [o.split("=")[0] for o in self._options(stage) if o.startswith("--")]
        self.report.options = [o for o in dict.fromkeys(given)
                               if re.fullmatch(r"--[a-z][a-z\-]{1,40}", o)]

    # -- files --

    def save(self) -> None:
        code, reasons = verdict(self.report)
        body = {
            "schemaVersion": 1, "startedAt": self.started,
            "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "complete": self.report.finished, "exitCode": code, "reasons": reasons,
            "note": "This file can hold serial numbers, paths and user names. Do not publish it.",
            "tan": self.tan, "arguments": sys.argv[1:],
            "fullReleaseTest": full_release_test(self.report), **vars(self.report),
        }
        self._replace("results.json", json.dumps(body, indent=1) + "\n")

    def _replace(self, name: str, text: str) -> None:
        """Write a whole new file, then rename it: an interruption leaves the old or the new one."""
        target, temporary = self.output / name, self.output / f".{name}.tmp"
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for last in (False, False, False, True):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:  # Windows: a virus scanner or an editor has it open
                if last:
                    raise
                time.sleep(0.5)

    # -- one run --

    def tan_run(self, stage: str, number: int, command: list[str], *, kind: str) -> dict[str, Any]:
        """Run tan once and record it. `kind` is the stage whose rules apply."""
        self.report.current = {"stage": stage, "number": number, "mayWrite": kind == "flash"}
        self.save()
        stem = self.output / "runs" / f"{stage}-{number:04d}"
        out, err = Path(f"{stem}.json"), Path(f"{stem}.stderr.txt")
        ended = run_program(self._argv(command), out, err, getattr(self.args, f"{kind}_limit"),
                            self.stop, writes=kind == "flash", say=say)
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        if ended.timed_out and kind == "flash":
            result, reason = UNKNOWN, "the flash passed its time limit and was not stopped"
            self.board_left_alone = True
        elif ended.timed_out:
            result, reason = TIMEOUT, "tan passed its time limit and was stopped"
        elif ended.stopped:
            result, reason = STOPPED, ""
        else:
            result, reason = judge(kind, ended.returncode or 0, envelope)
        errors = [str(i.get("code")) for i in _dicts(_dict(envelope).get("issues"))
                  if i.get("severity") == "error"]
        if number == 1 and result == FAILED and stage != "after":
            if set(issue_codes(envelope)) & (set(NEEDS_OPTION) | SETUP_CODES):
                result = SETUP
        copies, versions, firmware = self._keep_transcripts(envelope, stem)
        run = {
            "stage": stage, "number": number, "result": result, "reason": reason,
            "seconds": round(ended.seconds, 3), "exitCode": ended.returncode,
            "issueCodes": issue_codes(envelope), "errorCodes": errors,
            "retries": hidden_retries(kind, envelope, self.report.tan_version, self.wrapped),
            "transcripts": copies, "jlink": sorted(versions), "firmware": sorted(firmware),
            "output": str(out),
        }
        if ended.returncode is None and kind == "flash":
            run["leftRunningPid"] = ended.pid
        self.report.runs.append(run)
        self.report.current = None
        self.save()
        if not ended.cleaned and kind != "flash":
            raise CannotRun("a program that tan started could not be stopped, "
                            "so the probe may still be in use", f"process {ended.pid}")
        return run

    def _argv(self, command: list[str]) -> list[str]:
        if self.tan.lower().endswith((".cmd", ".bat")) and any(
                set(part) & set('&|<>^%"!') for part in (self.tan, *command)):
            raise CannotRun("an argument holds a character that a Windows .cmd program misreads",
                            "one of & | < > ^ % \" ! in the tan path, a project path or an option")
        return [self.tan, *command]

    def _keep_transcripts(self, envelope: Any, stem: Path) -> tuple[list[str], set[str], set[str]]:
        """Copy this run's transcripts: tan keeps only the newest 10."""
        copies: list[str] = []
        versions: set[str] = set()
        firmware: set[str] = set()
        paths = dict.fromkeys(transcript_paths(_dict(envelope).get("data")))
        for index, source in enumerate(paths, 1):
            target = Path(f"{stem}.transcript-{index}.log")
            try:
                shutil.copyfile(source, target)
                text = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            copies.append(str(target))
            found = jlink_facts(text)
            versions |= found[0]
            firmware |= found[1]
        return copies, versions, firmware

    # -- the parts --

    def prepare(self) -> None:
        """Everything that can be refused before the board is touched."""
        ended = run_program(self._argv(["--version"]), self.output / "runs" / "version.txt",
                            self.output / "runs" / "version.stderr.txt", 120, self.stop)
        text = (self.output / "runs" / "version.txt").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^tan (\S+)\s*$", text, re.M)
        if ended.returncode != 0 or match is None:
            raise CannotRun("`tan --version` did not answer", f"program: {self.tan}")
        self.report.tan_version = match.group(1)
        self.report.som = self._som()
        self.note_options()
        if "flash" in self.report.planned:
            self._announce_writes()

    def _som(self) -> str | None:
        """`--som`, else the SoM type the build was made for."""
        found = {self.args.som} if self.args.som else set()
        for stage in ("ram", "flash"):
            project = getattr(self.args, f"{stage}_project")
            manifest = Path(project or ".", "build", "system-manifest.yaml")
            if project and stage in self.report.planned and manifest.is_file():
                text = manifest.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"\bsku:\s*[\"']?(E1M[A-Za-z0-9\-]+)", text)
                found |= {match.group(1)} if match else set()
        if len(found) > 1:
            raise CannotRun("--som and the builds name different SoM types", ", ".join(sorted(found)))
        return next(iter(found), None)

    def _announce_writes(self) -> None:
        """Ask tan what the flash would write (`--dry-run` starts no J-Link) and print it."""
        out = self.output / "runs" / "flash-preview.json"
        run_program(self._argv([*self.command("flash"), "--dry-run"]), out,
                    self.output / "runs" / "flash-preview.stderr.txt", 300, self.stop)
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        codes = [c for c in issue_codes(envelope) if re.fullmatch(_PUBLIC["code"], c)]
        entries = [e for e in entries_of(envelope) if e.get("status") != "skipped"]
        writes = [_dicts(_dict(e.get("plan")).get("writes")) for e in entries]
        if _dict(envelope).get("ok") is not True or not entries or not all(writes):
            raise CannotRun(
                "tan did not say what the flash would write, or this kind of flash cannot be read "
                "back" + (f" ({', '.join(codes)})" if codes else ""), f"see {out}")
        self.report.will_write = [w for group in writes for w in group]
        say(f"THE FLASH STAGE WRITES THE BOARD'S FLASH MEMORY, {self.report.planned['flash']} times:")
        for write in self.report.will_write:
            size = write.get("size")
            say(f"  {write.get('name')}: {f'{size} bytes' if size else 'size not known yet'} "
                f"at {write.get('address')}, from {write.get('path')}")
        say("  tan can replace the board's boot list too. The old content is not saved.")

    def check(self, when: str) -> bool:
        """One connection before or after the test, for the J-Link version and probe firmware."""
        run = self.tan_run(when, 1, self.command("connections"), kind="connections")
        if when == "before" and run["result"] not in (OK, STOPPED):
            run["result"] = SETUP  # nothing was tested, so this is no failure rate
            self._explain_setup(run)
            raise CannotRun("the first connection failed, so the test did not start",
                            f"see {run['output']}")
        return run["result"] == OK

    def _explain_setup(self, run: dict[str, Any]) -> None:
        """Say which option tan asked for: with one board it should need none."""
        for code in run["issueCodes"]:
            if code in NEEDS_OPTION:
                raise CannotRun(f"tan needs an option for this bench: {NEEDS_OPTION[code]} (`{code}`)")
        if set(run["issueCodes"]) & SETUP_CODES:
            raise CannotRun(f"tan refused the first {run['stage']} run",
                            f"see {run['output']}")

    def stage(self, stage: str) -> None:
        planned, failures = self.report.planned[stage], 0
        for number in range(1, planned + 1):
            if self.stop.count:
                return
            run = self.tan_run(stage, number, self.command(stage), kind=stage)
            if run["result"] == SETUP:
                self._explain_setup(run)
            if run["result"] != OK:
                failures += run["result"] != STOPPED
                say(f"{stage} {number}/{planned}: {run['result'].upper()} {run['reason']} "
                    f"{' '.join(run['errorCodes'])}\n  see {run['output']}")
                if stage == "flash":
                    self.report.problems.append(
                        "flash: stopped at the first failure; a flash is never repeated")
                    return
                if failures >= self.args.max_failures:
                    self.report.problems.append(f"{stage}: stopped after {failures} failures")
                    return
            elif number % 10 == 0 or stage == "flash" or number == planned:
                say(f"{stage} {number}/{planned}: ok, {run['seconds']:.1f} s, failures: {failures}")

    def run(self) -> int:
        self.report.system = system_name()
        try:
            self.prepare()
            if not self.stop.count:
                self.check("before")
            for name in self.report.planned:
                if name == "flash" and any(r["result"] != OK for r in self.report.runs):
                    self.report.problems.append("flash: not started, because an earlier run failed")
                    break
                self.stage(name)
                if self.stop.count:
                    break
            if not self.stop.count and not self.board_left_alone:
                self.check("after")
            self.report.finished = not self.stop.count and not self.board_left_alone
        except CannotRun as err:
            self.report.problems.append(str(err))
            self.report.details.append(err.detail)
            say(f"Cannot go on: {err}" + (f"\n  {err.detail}" if err.detail else ""))
        if self.stop.count:
            self.report.problems.insert(0, "interrupted by the user")
        self.report.current = None
        self.save()
        text = summary(self.report)
        self._replace("summary.md", text)
        say(f"\n{text}\nFor a public issue: {self.output / 'summary.md'}\n"
            f"Private, do not publish: {self.output / 'results.json'} and {self.output / 'runs'}")
        return verdict(self.report)[0]


def system_name() -> str:
    machine = platform.machine()
    if sys.platform == "win32":
        # Windows 11 still calls itself 10; build 22000 is its first.
        build = sys.getwindowsversion().build
        return f"Windows {'11' if build >= 22000 else platform.release()} (build {build}, {machine})"
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]} ({machine})"
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    wsl = ", WSL" if "microsoft" in platform.release().lower() else ""
    name = f"{release.get('NAME', '')} {release.get('VERSION_ID', '')}".strip()
    return f"Linux {name} ({machine}{wsl})"


def say(text: str) -> None:
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        pass  # the terminal is gone; the files still get written


def _positive(kind: Callable[[str], Any]) -> Callable[[str], Any]:
    def parse(text: str) -> Any:
        value = kind(text)
        if not 0 < value < 1_000_000:
            raise argparse.ArgumentTypeError("must be a number above 0")
        return value
    return parse


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run tan many times against one real board and say whether it is reliable.",
        epilog="Exit code: 0 pass, 1 fail, 2 could not run or incomplete. "
               "See docs/board-repeat-test.md.", allow_abbrev=False)
    p.add_argument("--tan", default="tan", help="the tan program to test (default: tan)")
    p.add_argument("--stage", action="append", choices=STAGES,
                   help="run only this stage; repeatable (default: connections and ram, "
                        "and flash with --write-flash)")
    p.add_argument("--write-flash", action="store_true",
                   help="allow the flash stage, which WRITES the board's flash memory")
    for name, what in (("connections", "tan probe identify"), ("ram", "tan flash --ram"),
                       ("flash", "tan flash --readback")):
        p.add_argument(f"--{name}", type=_positive(int), default=RELEASE_RUNS[name], metavar="N",
                       help=f"how often to run `{what}` (default: {RELEASE_RUNS[name]})")
        p.add_argument(f"--{name}-limit", type=_positive(float), default=LIMITS[name],
                       metavar="SECONDS", help=f"time limit per run (default: {LIMITS[name]:.0f})")
        p.add_argument(f"--{name}-arg", action="append", default=[], metavar="ARG",
                       help=f"another argument for `{what}`; write --{name}-arg=--option")
    p.add_argument("--ram-project", metavar="DIR", help="a built project that runs from RAM")
    p.add_argument("--flash-project", metavar="DIR", help="a built project for the flash memory")
    p.add_argument("--core", help="passed to tan")
    p.add_argument("--probe-usb-path", help="passed to tan, for a bench with several probes")
    p.add_argument("--probe-serial", help="passed to tan, for a bench with several probes")
    p.add_argument("--confirm", action="store_true", help="passed to `tan flash`")
    p.add_argument("--som", help="SoM type for the summary (default: read from the build)")
    p.add_argument("--max-failures", type=_positive(int), default=10, metavar="N",
                   help="end the connections or ram stage after N failures (default: 10)")
    p.add_argument("--output", metavar="DIR",
                   help="new folder for the results (default: board-repeat-test-<time>)")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a path the console cannot show
    p = parser()
    args = p.parse_args(argv)
    chosen = set(args.stage or (STAGES if args.write_flash else STAGES[:2]))
    args.stage = [s for s in STAGES if s in chosen]
    if "flash" in chosen and not args.write_flash:
        p.error("the flash stage writes the board's flash memory: add --write-flash to allow it")
    for stage in ("ram", "flash"):
        if stage in chosen and not args.__dict__[f"{stage}_project"]:
            p.error(f"the {stage} stage needs --{stage}-project")
    tan = shutil.which(args.tan)
    if tan is None:
        p.error(f"no program named {args.tan!r} was found")
    output = Path(args.output or time.strftime("board-repeat-test-%Y%m%dT%H%M%SZ", time.gmtime()))
    output = output.resolve()
    stop = StopRequests()
    stop.install()
    try:
        if output.exists() and any(output.iterdir()):
            p.error("the --output folder is not empty")
        (output / "runs").mkdir(parents=True, exist_ok=True)
        return Test(args, os.path.abspath(tan), output, stop).run()
    except OSError as err:
        say(f"Cannot go on: {err}")
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
