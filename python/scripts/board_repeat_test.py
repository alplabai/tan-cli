#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The board repeat test: run `tan` many times against one real board (tan-cli#1693).

How to run it and what a failure means is in docs/board-repeat-test.md. Standard library only,
Linux and Windows.

It uses `tan` as a customer does and starts no J-Link program itself. A run is judged by the
`--format json` output and the exit code. The J-Link version and the probe firmware are in no
JSON field, so they are read from the transcript files whose paths the JSON names. The part that
decides whether a run was good is board_repeat_judge.py.

Rules the code below keeps:

* A value that is missing, or not of the expected type, is "not known" and never counts as good.
* A flash that failed is not repeated, and a flash is never killed: it may be writing. After a
  flash that is not good nothing else is started, because tan can end while its J-Link still writes.
* A program is loaded into RAM only when all of it lies in the core's own memory (tan-cli#1699).
* `summary.md` is made for a public issue. Only text that passes `public()` goes into it.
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
import traceback
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(REPOSITORY / "python")]
from board_repeat_judge import (  # noqa: E402
    FAILED, OK, WRAPPER_STARTS, Image, RamImage, _dict, _match, _rows, board_ids, elf_sections,
    ended_properly, file_sha256, hidden_retries, issue_codes, jlink_facts, jlink_is_native,
    jlink_left_running, judge, lists_both_cores, other_core_states, other_core_tested, parse_envelope,
    read_image, read_ram_image, second_reads, session_transcripts, transcript_paths, without_serials,
    wrapper_repeats)
from tan.core.jlink_session import Kind, command_limit_s, time_limit_s  # noqa: E402
from tan.core.open_flash_question import TEST  # noqa: E402
from tan.core.open_flash_record import find  # noqa: E402
from tan.core.ram_run import PROVEN_PORTS, apertures_for  # noqa: E402
from tan.core.size import resolve_variant, sram_banks  # noqa: E402

if os.name == "nt":
    import msvcrt
else:
    import fcntl

#: This test itself: what decides whether a run was good.
SCRIPT_FILES = ("python/scripts/board_repeat_test.py", "python/scripts/board_repeat_judge.py")
#: `tan_source` of one commit without local changes. Only such a result can be stored for a release.
CLEAN_SOURCE = re.compile(r"an install from source, not the released file; commit ([0-9a-f]{40})")
#: How often to read a source again that seems to differ at the end, and the seconds before each time.
SOURCE_READS, SOURCE_PAUSE_S = 3, 5.0
STAGES = ("connections", "ram", "flash")
#: The counts the release test asks for (point 3 of tan-cli#1693).
RELEASE_RUNS = {"connections": 300, "ram": 50, "flash": 20}


#: The longest that tan itself lets one command run, in seconds, by the limits of this checkout (not
#: of the program given with `--tan`). tan starts a RAM load also shortly before the end of the
#: command's time, and then lets it finish.
TAN_LIMITS = {
    "connections": command_limit_s(time_limit_s(Kind.IDENTIFY)),
    "ram": command_limit_s(time_limit_s(Kind.RAM_LOAD)) + time_limit_s(Kind.RAM_LOAD)}
#: Seconds before a run counts as hanging. For the two stages whose runs are stopped then, this is
#: a minute more than tan's own limit: tan must be the first to handle a hanging J-Link. A flash is
#: never stopped, so its limit only says when a flash is late.
LIMITS = {**{stage: limit + 60 for stage, limit in TAN_LIMITS.items()}, "flash": 300.0}
#: A flash that takes longer than this is never a good one for the test, although tan itself waits as
#: long as J-Link needs. `--flash-limit` must not be longer.
TAN_FLASH_LIMIT_S = time_limit_s(Kind.MRAM_WRITE)
#: A flash that failed after this long can have failed at tan's limit.
FLASH_LATE_S = TAN_FLASH_LIMIT_S - 100
#: What to do while a J-Link may still be at work.
WAIT = ("Do not stop tan or J-Link, and do not unplug or reset the board. Look at the list of running "
        "programs and wait until no tan and no JLinkExe (JLink.exe on Windows) is left.")
#: How long to go on waiting for a flash after its limit before leaving it alone.
FLASH_GRACE_S = 3600.0
#: A connections or RAM stage ends after this many failures.
MAX_FAILURES = 10
CONFIRM = "--confirm"
#: Goes on when the flash stage tests nothing about the other Cortex-M55. Such a result is never a release test.
ANYWAY = "--without-other-core"
TWO_CORES = ("use two flash projects whose boot list starts both Cortex-M55 cores (see "
             "docs/board-repeat-test.md)")
#: The most hidden retries allowed, in the whole test and in single stages.
MAX_RETRIES = 3
MAX_STAGE_RETRIES = {"ram": 1, "flash": 0}

EXIT_PASS, EXIT_FAIL, EXIT_INCOMPLETE, EXIT_PARTIAL = 0, 1, 2, 3

#: Environment settings that change how tan connects or whether it writes.
NOTED_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE", "JLINK_RUN_MAX_ATTEMPTS", "TAN_JLINK",
             "ALP_FLASH_FORCE")

#: tan refused because an option is missing: what to add.
NEEDS_OPTION = {
    "flash.confirm-required": "--confirm (for the flash stage: --flash-arg=--confirm)",
    "flash.probe-ambiguous": "--probe-usb-path or --probe-serial",
    "flash.atoc-replacement-unacknowledged": "--flash-arg=--atoc-unqueryable",
}
#: tan refused because the bench, the project or the command line does not fit the test.
SETUP_CODES = {
    "flash.probe-not-found", "cli.parse-error", "flash.manifest-not-found",
    "flash.manifest-invalid", "flash.slice-not-built", "flash.nothing-matched",
    "flash.sdk-root-not-found", "flash.ram-image-not-ram-linked", "flash.ram-run-only-project",
    "flash.ram-core-unsupported", "flash.mram-image-not-mram-linked",
    "flash.image-cannot-start",
}
#: The same as `data.connection.cause`.
SETUP_CAUSES = {"no-probe", "several-probes", "jlink-missing"}

TIMEOUT, UNKNOWN, STOPPED = "time limit", "state unknown", "stopped by the user"
CHANGED, SETUP = "another board or probe", "could not run"
#: Results that say nothing about the board.
NOT_COUNTED = {STOPPED, SETUP}

#: The only memory a RAM program may use: the HE core's ITCM, at both of its addresses, and its
#: DTCM. Linux can run from SRAM0, and a RAM program there has damaged a board (tan-cli#1699).
OWN_MEMORY = (0x0, 0x58000000, 0x20000000)


class CannotRun(Exception):
    """The test cannot start or go on. `args[0]` is public; `detail` stays on this machine."""

    def __init__(self, public_text: str, detail: str = "") -> None:
        super().__init__(public_text)
        self.detail = detail


# ── processes ───────────────────────────────────────────────────────────────


def _stat(pid: int | str) -> list[str]:
    """`[state, parent, ...]` from Linux's /proc; the program name before it may hold spaces."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()
    except OSError:
        return []


class TestLock:
    """One board repeat test at a time for this user. The operating system holds the lock and
    drops it when this script ends, however it ends. Programs this script starts do not get it."""

    __test__ = False  # not a pytest class

    def __init__(self) -> None:
        self.path = Path.home() / ".cache" / "tan" / "board-repeat-test.lock"
        self.handle: Any = None

    def take(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a")
        try:
            if os.name == "nt":
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.drop()
            raise CannotRun("another board repeat test is running", f"{self.path}: {error}") from None

    def drop(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None


class FlashRecord:
    """The file that exists while a flash runs, with its process number. It is removed only when
    tan has ended the flash itself. So it outlives this script, and stops the next one, whenever a
    J-Link may still be writing. No process number can show that: tan can end before its J-Link."""

    def __init__(self) -> None:
        self.path = Path.home() / ".cache" / "tan" / "board-repeat-test-flash.json"
        self.advice = f"A flash may still be writing. {WAIT} Only then delete {self.path}"

    def check(self) -> None:
        if os.path.lexists(self.path):
            raise CannotRun("a flash from an earlier test may still be running", self.advice)

    def reserve(self) -> None:
        """Before the flash starts, so that a file that cannot be written stops the test first."""
        self.check()
        with self.path.open("x", encoding="utf-8") as handle:
            handle.write("{}")

    def name(self, pid: int) -> None:
        self.path.write_text(json.dumps({"pid": pid}), encoding="utf-8")

    def release(self) -> None:
        self.path.unlink(missing_ok=True)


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
    writes: bool = False, on_start: Callable[[int], None] = lambda pid: None,
) -> Ended:
    """Run `argv` for at most `limit` seconds. With `writes` it is never killed: at the limit this
    waits on, and after `FLASH_GRACE_S` or another Ctrl-C it leaves the program running.

    Output goes to files, not pipes: a surviving child cannot block this program, and a flash
    that is left alone can still print its result."""
    apart: dict[str, Any] = (  # neither Ctrl-C nor a closed window reaches the program
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
        if os.name == "nt" else {"start_new_session": True})
    started = time.monotonic()
    with out.open("wb") as out_file, err.open("wb") as err_file:
        proc = subprocess.Popen(  # noqa: S603 -- the tan the user named
            argv, stdin=subprocess.DEVNULL, stdout=out_file, stderr=err_file, **apart)
    on_start(proc.pid)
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
        parents = {int(name): _stat(name) for name in os.listdir("/proc") if name.isdigit()}
        waiting = [p for p, stat in parents.items()
                   if len(stat) > 1 and int(stat[1]) in family and p not in family]
    for pid in reversed(family):
        _send(pid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        return False
    end = time.monotonic() + 5
    while any((_stat(pid) or ["X"])[0] not in ("Z", "X") for pid in family[1:]):
        if time.monotonic() > end:
            return False
        time.sleep(0.05)
    return True


def _send(pid: int, signum: int) -> None:
    try:
        os.kill(pid, signum)
    except OSError:
        pass  # already gone; the check at the end of `kill_tree` finds one that is not


# ── which tan is tested ─────────────────────────────────────────────────────


def _answer(argv: list[str]) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            stdin=subprocess.DEVNULL, check=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def tan_package(tan: str) -> Path | None:
    """The folder with the Python source `tan` runs from, asked of the Python that starts it.
    `None` for a released file, which has no Python beside it."""
    if os.name == "nt":
        python = Path(tan).with_name("python.exe") if tan.lower().endswith(".exe") else None
    else:
        try:
            with open(tan, "rb") as handle:
                first = handle.readline(500).decode("utf-8", "replace")
        except OSError:
            return None
        python = Path(first[2:].strip()) if re.match(r"#!/\S*python", first) else None
    if python is None or not python.is_file():
        return None
    # -P: a folder named `tan` in the current directory is not the one that runs
    found = _answer([str(python), "-P", "-c", "import tan; print(tan.__file__)"])
    return Path(found).parent if found else None


def _same_source(a: Path, b: Path) -> bool:
    def files(root: Path) -> dict[str, str | None]:
        return {p.relative_to(root).as_posix(): file_sha256(p) for p in root.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}
    found = files(a)
    return bool(found) and None not in found.values() and found == files(b)


def script_differs(commit: str) -> bool | None:
    """Whether this test is another one than in `commit`. `None`: not known."""
    git = shutil.which("git")
    changed = git and _answer(
        [git, "-C", str(REPOSITORY), "diff", "--name-only", commit, "--", *SCRIPT_FILES])
    return None if changed is None else bool(changed)


def tan_source(tan: str) -> str:
    """One public sentence about the source of the tested tan."""
    package, git = tan_package(tan), shutil.which("git")
    if package is None:
        return "commit not known: this tan is not a source install the script recognises"
    ours = REPOSITORY / "python" / "tan"
    if "site-packages" in package.parts and _same_source(package, ours):
        package = ours  # a copy of this checkout
    commit = git and _answer([git, "-C", str(package), "rev-parse", "HEAD"])
    changes = git and _answer([git, "-C", str(package), "status", "--porcelain", "--", ".",
                               "../pyproject.toml"])
    tracked = git and _answer([git, "-C", str(package), "ls-files", "--", "__init__.py"])
    text = "an install from source, not the released file"
    if not _match(r"[0-9a-f]{40}", commit) or not tracked or changes is None:
        return f"{text}; commit not known"
    edited = git and _answer([git, "-C", str(REPOSITORY), "status", "--porcelain", "--", *SCRIPT_FILES])
    if changes or edited:
        return f"{text}; commit {commit} WITH LOCAL CHANGES"
    same = edited is not None and script_differs(str(commit)) is False
    return f"{text}; commit {commit}" + ("" if same else "; this test is not known to be from that commit")


def commit_of(source: str) -> tuple[str, str] | None:
    """`(commit, mark for local changes)` in a text of `tan_source`. `None`: it does not say."""
    found = re.search(r"; commit ([0-9a-f]{40})( WITH LOCAL CHANGES|)", source)
    return (found[1], found[2]) if found else None


def not_for_release(source: str) -> str:
    """What to tell the user when a result with this `tan_source` cannot be stored. Empty: it can."""
    if CLEAN_SOURCE.fullmatch(source):
        return ""
    commit = commit_of(source)
    if commit is None:
        why = ("The commit of the tested tan is not known. Install tan from a clean checkout of the commit "
               "to release, and start the script of that checkout.")
    elif commit[1]:
        why = ("`git status` shows local changes in the source of tan or of this test. Commit or undo them. "
               "If `git status --short` shows a file with ` M` and `git diff` shows nothing for it, only its "
               "line endings differ: run `git add` with that file.")
    else:
        why = ("This test script is not known to be the one of the tested commit. Start the script of the "
               "checkout that tan was installed from.")
    return (f"THE RESULT OF THIS TEST CANNOT BE STORED FOR A RELEASE.\n  {why}\n"
            "  Press Ctrl-C now to stop and correct this. For a test only, let it go on.")


# ── what alp-sdk says about the chip ────────────────────────────────────────


def chip_of(sdk_root: Any, sku: str | None) -> dict[str, str]:
    preset = Path(sdk_root, "metadata", "e1m_modules", f"{sku}.yaml").read_text(encoding="utf-8")
    return dict(re.findall(r"^(silicon|silicon_variant):[ \t]*([\w:.\-]+)", preset, re.M))


def can_hold_other_core(sdk_root: Any, sku: str | None) -> bool:
    """Whether tan can hold a second Cortex-M55 of this module (tan-cli#1825). Also when that is not known: then
    tan must show it."""
    try:
        return chip_of(sdk_root, sku)["silicon"].lower() in PROVEN_PORTS  # as `size_measured` in tan
    except (OSError, ValueError, KeyError, TypeError):
        return True


def own_memory(sdk_root: Any, sku: str | None, core: str) -> list[tuple[int, int]]:
    """`(address, bytes)` of the core's own ITCM and DTCM. The sizes are those that `tan flash
    --ram` uses: alp-sdk's data about the chip, read with tan's own functions."""
    try:
        chip = chip_of(sdk_root, sku)
        vendor, family, part = chip["silicon"].split(":")
        path = Path(sdk_root, "metadata", "socs", vendor, family, f"{part}.json")
        variants = _rows(_dict(json.loads(path.read_text(encoding="utf-8"))).get("variants")) or []
        variant = resolve_variant(chip.get("silicon_variant"), sku, variants)
        found = apertures_for(core, sram_banks(variant)) if variant else None
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        found = None
    if found is None:
        raise CannotRun("the size of the core's own memory is not known, so a RAM program cannot be "
                        "checked", f"alp-sdk: {sdk_root}, module: {sku}, core: {core}")
    return [(base, size) for base, size in (*found.code, *found.data) if base in OWN_MEMORY]


def check_ram_image(image: RamImage, memory: list[tuple[int, int]]) -> None:
    """Refuse a program with any part outside `memory`, also one that only gets cleared."""
    try:
        sections = elf_sections(Path(image.files["elf"]).read_bytes())
    except (OSError, ValueError):
        sections = None
    if sections is None:
        raise CannotRun("the ELF file of a RAM project cannot be read", image.files["elf"])
    parts = [*sections, ("the loaded image", *image.load), ("the console text", *image.console)]
    outside = [f"{name}: {size} bytes at 0x{address:08X}" for name, address, size in parts
               if not any(base <= address and address + size <= base + room for base, room in memory)]
    if outside:
        raise CannotRun("a RAM project uses memory outside the core's own ITCM and DTCM. On a board "
                        "that runs Linux, loading it can damage the board (tan-cli#1699)",
                        f"{image.project}: " + "; ".join(outside))


# ── the record and the verdict ──────────────────────────────────────────────


@dataclass
class Report:
    """Everything the test knows. `runs` holds one dict per tan run, in order."""

    planned: dict[str, int]
    tan_version: str | None = None
    tan_source: str = "commit not known"
    system: str = "unknown"
    som: str | None = None
    options: list[str] = field(default_factory=list)
    other_arguments: int = 0
    test_options: list[str] = field(default_factory=list)  # those that change the test, not tan's
    changed_limits: list[str] = field(default_factory=list)
    environment: list[str] = field(default_factory=list)
    will_write: list[dict[str, Any]] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # public text: why it is incomplete
    details: list[str] = field(default_factory=list)  # private text, for the JSON file only
    current: dict[str, Any] | None = None  # the run in progress
    finished: bool = False

    def of(self, stage: str) -> list[dict[str, Any]]:
        return [r for r in self.counted() if r["stage"] == stage]

    def counted(self) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["result"] not in NOT_COUNTED]

    def retries(self, kind: str | None = None) -> int:
        return sum(r["retries"] or 0 for r in self.counted() if kind in (None, r["kind"]))

    def seen(self, key: str) -> list[str]:
        return sorted({value for run in self.runs for value in run[key]})


def full_release_test(report: Report) -> bool:
    return ANYWAY not in report.test_options and all(
        report.planned.get(s, 0) >= n for s, n in RELEASE_RUNS.items())


def not_tested(report: Report) -> str:
    """Why the good flashes do not show that tan can hold the other Cortex-M55. Empty: they do, the module has
    none that tan can hold, or the record is older than this rule. The first flash, which is not counted, says it
    when no other one followed."""
    runs = [r for r in report.of("flash") or report.of("warm-up") if r["result"] == OK]
    missed = sum(r.get("otherCoreTested") is False for r in runs)
    return "" if not missed else (
        f"flash: not tested, because in {missed} of {len(runs)} flashes tan did not both hold the other Cortex-M55 "
        f"and let it run again: {TWO_CORES}")


def probe_known(report: Report) -> list[str]:
    """What names the probe in every run, so that a change would be seen."""
    runs = report.counted()
    return [name for key, name in (("sameSerial", "serial number"), ("usbPath", "USB path"))
            if runs and all(r["board"][key] is not None for r in runs)]


def verdict(report: Report) -> tuple[int, list[str]]:
    """`(exit code, reasons)`. A proven failure wins over a missing value."""
    failures: list[str] = []
    missing = list(report.problems)
    counted = report.counted()
    for stage in ("before", "ram-warm-up", *STAGES, "warm-up", "after"):
        bad = [r for r in report.of(stage) if r["result"] != OK]
        if bad:
            name = {"before": "first connection", "after": "last connection",
                    "ram-warm-up": "first RAM run", "warm-up": "first flash"}.get(stage, stage)
            failures.append(f"{name}: {len(bad)} of {len(report.of(stage))} runs failed")
    if report.retries() > MAX_RETRIES:
        failures.append(f"too many hidden retries: {report.retries()} in {len(counted)} runs, "
                        f"at most {MAX_RETRIES} are allowed")
    for kind, most in MAX_STAGE_RETRIES.items():
        if report.retries(kind) > most:
            failures.append(f"too many hidden retries in the {kind} runs: {report.retries(kind)}, "
                            f"at most {most} allowed")
    blind = [k for k in STAGES if any(r["retries"] is None for r in counted if r["kind"] == k)]
    if blind:
        missing.append(f"hidden retries are not known in: {', '.join(blind)}")
    for key, name in (("jlink", "J-Link version"), ("firmware", "probe firmware")):
        if len(report.seen(key)) > 1:
            failures.append(f"the {name} changed during the test")
        unknown = sum(1 for r in counted if not r[key])
        if unknown:
            missing.append(f"the {name} is not known in {unknown} of {len(counted)} runs")
    if counted and not probe_known(report):
        missing.append("the probe is not known in every run")
    if text := not_tested(report):
        missing.append(text)
    for stage, planned in report.planned.items():
        if len(report.of(stage)) < planned:
            missing.append(f"{stage}: only {len(report.of(stage))} of {planned} runs were done")
    if failures:
        return EXIT_FAIL, failures + missing
    if missing or not report.finished or not counted:
        return EXIT_INCOMPLETE, missing
    return (EXIT_PASS if full_release_test(report) else EXIT_PARTIAL), []


# ── what may appear in the public summary ───────────────────────────────────

_PUBLIC = {
    "tan": r"\d+\.\d+\.\d+[0-9a-z.\-]{0,20}",
    "jlink": r"V\d+\.\d+[a-z]?",
    "firmware": r"J-(?:Link|Trace)[A-Za-z0-9 .\-]{0,40} compiled [A-Z][a-z]{2} +\d{1,2} \d{4} \d\d:\d\d:\d\d",
    "system": r"(?:Linux|Windows)[A-Za-z0-9 .,()/_\-]{0,60}",
    "som": r"E1M[A-Z0-9\-]{1,30}",
}


def public(kind: str, value: str | None) -> str:
    if not value:
        return "not known"
    return value if _match(_PUBLIC[kind], value) else "not shown (unexpected text, see the JSON file)"


def known_codes() -> set[str]:
    try:
        text = (REPOSITORY / "contract" / "issue-codes.json").read_text(encoding="utf-8")
        return {str(row.get("code")) for row in _rows(json.loads(text)["issueCodes"]) or []}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def public_codes(codes: list[str]) -> str:
    known = known_codes()
    shown = dict.fromkeys(f"`{c}`" if c in known else "unknown code" for c in codes)
    return ", ".join(shown) or "-"


def _same(report: Report, key: str) -> str:
    seen = report.seen(key)
    if len(seen) > 1:
        return "CHANGED: " + ", ".join(public(key, v) for v in seen)
    if not seen:
        return "not known"
    unknown = sum(1 for r in report.counted() if not r[key])
    return public(key, seen[0]) + (f" (not known in {unknown} runs)" if unknown
                                   else " (the same in every run)")


def _probe_text(report: Report) -> str:
    boards = [r["board"] for r in report.counted()]
    if (any(b["sameSerial"] is False for b in boards)
            or len({b["usbPath"] for b in boards} - {None}) > 1):
        return "CHANGED"
    known = probe_known(report)
    return (f"the same {' and the same '.join(known)} in every run" if known
            else "probe identity not known")


def _warnings_text(report: Report) -> str:
    """Every warning code with the number of runs that had it."""
    known = known_codes()
    counts = Counter(name for run in report.counted()
                     for name in {f"`{c}`" if c in known else "unknown code" for c in run["warningCodes"]})
    return ", ".join(f"{name} ({n} runs)" for name, n in sorted(counts.items())) or "none"


def _retries_text(runs: list[dict[str, Any]], key: str = "retries") -> str:
    blind = sum(1 for r in runs if r[key] is None)
    known = sum(r[key] or 0 for r in runs)
    if not runs:
        return "-"
    if blind == len(runs):
        return "not known"
    return str(known) if not blind else f"at least {known} (not known in {blind} runs)"


def _other_core_text(runs: list[dict[str, Any]]) -> str:
    """What tan did with the Cortex-M55 that J-Link does not halt for the write (tan-cli#1825)."""
    counts = Counter(name for run in runs for name in run["otherCore"])
    return ", ".join(f"{name}: {n}" for name, n in sorted(counts.items())) or "-"


def _given_text(report: Report, given: list[str]) -> str:
    """What the options mean for the result. `--confirm` picks no board: it only allows the RAM runs."""
    if given != [f"`{CONFIRM}`"]:
        return "Options were given, so this run does not show that one board works with none."
    said = f"The only option passed to tan was `{CONFIRM}`, which allows the RAM runs."
    own = [*(f"`{o}`" for o in report.test_options), *report.changed_limits]
    native = bool(report.runs) and all(r.get("native") is True for r in report.runs)
    if native and not own:
        return f"{said} Nothing named a probe, a serial number, a USB path, a core or a port."
    if own:
        said += f" The test itself was changed with: {', '.join(own)}."
    if not native:
        said += (" It is not known in every run that tan started J-Link itself: a wrapper script on PATH "
                 "may have chosen the probe.")
    return said


def summary(report: Report) -> str:
    code, reasons = verdict(report)
    flashes = [r for r in report.counted() if r["kind"] == "flash"]
    partial = "PARTIAL, not a release test"
    title = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_INCOMPLETE: "INCOMPLETE",
             EXIT_PARTIAL: partial}[code]
    if code == EXIT_FAIL and not report.finished:
        title = "FAIL (incomplete)"
    if code != EXIT_PARTIAL and not full_release_test(report):
        title += f" ({partial})"
    given = [*(f"`{o}`" for o in report.options), *(f"`{e}`" for e in report.environment)]
    if report.other_arguments:
        given.append(f"other arguments: {report.other_arguments}")
    lines = [
        f"## Board repeat test: {title}", "", "| | |", "|---|---|",
        f"| tan | {public('tan', report.tan_version)} |",
        f"| Tested tan | {report.tan_source} |",
        f"| J-Link | {_same(report, 'jlink')} |",
        f"| Probe firmware | {_same(report, 'firmware')} |",
        f"| Probe | {_probe_text(report)} |",
        f"| Operating system | {public('system', report.system)} |",
        f"| SoM type | {public('som', report.som)} |",
        f"| Extra options and settings | {', '.join(given) or 'none'} |",
        f"| Changed limits | {', '.join(report.changed_limits) or 'none'} |",
        f"| Warnings from tan | {_warnings_text(report)} |",
        f"| The other Cortex-M55 during a flash | {_other_core_text(flashes)} |",
        f"| Flashes read back a second time (hidden retries) | {_retries_text(flashes, 'secondReads')} |",
        "", "| Stage | Runs | Failures | Hidden retries | Median | Slowest |",
        "|---|---|---|---|---|---|",
    ]
    rows = [(s, report.of(s), report.planned.get(s, 0)) for s in STAGES]
    rows.append(("not counted: first and last", [r for r in report.counted() if r["stage"] not in STAGES],
                 2 + len({"ram", "flash"} & set(report.planned))))
    for name, runs, planned in rows:
        if not planned:
            lines.append(f"| {name} | not selected, the release test needs {RELEASE_RUNS[name]} "
                         "| - | - | - | - |")
            continue
        times = [r["seconds"] for r in runs]
        timing = (f"{statistics.median(times):.1f} s | {max(times):.1f} s" if times else "- | -")
        short = RELEASE_RUNS.get(name, 0) > planned
        lines.append(
            f"| {name} | {len(runs)} of {planned}"
            + (f", the release test needs {RELEASE_RUNS[name]}" if short else "")
            + (", not tested" if name == "flash" and not_tested(report) else "")
            + f" | {sum(1 for r in runs if r['result'] != OK)} | {_retries_text(runs)} | {timing} |")
    if reasons:
        lines += ["", "Why it is not a pass:", "", *(f"- {r}" for r in reasons)]
    if given:
        lines += ["", _given_text(report, given)]
    bad = [r for r in report.runs if r["result"] != OK]
    if bad:
        lines += ["", "| Run | Result | Issue codes |", "|---|---|---|"]
        for run in bad[:20]:
            reason = f": {run['reason']}" if run["reason"] else ""
            lines.append(f"| {run['stage']} {run['number']} | {run['result']}{reason} | "
                         f"{public_codes(run['errorCodes'])} |")
        if len(bad) > 20:
            lines.append(f"| {len(bad) - 20} more | see the JSON file | |")
    return "\n".join(lines) + "\n"


# ── the test ────────────────────────────────────────────────────────────────


class Test:
    __test__ = False  # not a pytest class

    def __init__(self, args: argparse.Namespace, tan: str, output: Path, stop: StopRequests):
        self.args, self.tan, self.output, self.stop = args, tan, output, stop
        self.report = Report(planned={s: getattr(args, s) for s in args.stage})
        self.report.environment = [key for key in NOTED_ENV if os.environ.get(key)]
        self.lock, self.flash = TestLock(), FlashRecord()
        self.images: dict[str, list[Any]] = {"ram": [], "flash": []}  # two of each, used in turn
        self.ram_files: dict[str, str | None] = {}  # path -> SHA-256 when it was checked
        self.held: dict[int, str] = {}  # address -> what the last flash left there
        self.board: dict[str, str | None] = {}  # the first known chip ID and USB path
        self.serial: str | None = None  # the first known probe; never printed or saved
        self.needs_core = False  # each flash must hold the other Cortex-M55 and let it run again
        self.both_listed: bool | None = None  # the previews name programs for both cores
        self.source: str | None = None  # `tan_source` before the first run
        self.hands_off = False  # a J-Link may still be at work on the board: start nothing more
        self.started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # -- command lines --

    def _options(self, kind: str) -> list[str]:
        args, out = self.args, []
        for flag in ("core", "probe_usb_path", "probe_serial"):
            if getattr(args, flag) is not None:
                out += ["--" + flag.replace("_", "-"), getattr(args, flag)]
        if kind == "ram" and args.confirm:  # a flash of MRAM needs no option (tan-cli#1712)
            out.append("--confirm")
        return out + getattr(args, f"{kind}_arg")

    def command(self, kind: str, project: str) -> list[str]:
        base = {
            "connections": ["probe", "identify", "--project", project],
            "ram": ["flash", project, "--ram", "--ram-console"],
            "flash": ["flash", project, "--readback"],
        }[kind]
        return [*base, *self._options(kind), "--format", "json"]

    def note_options(self) -> None:
        """The names of the options given, never their values: those can identify a bench."""
        args = self.args
        given = [f"--{flag.replace('_', '-')}" for flag in ("core", "probe_usb_path", "probe_serial")
                 if getattr(args, flag) is not None] + [CONFIRM] * args.confirm
        for kind in STAGES:
            for part in getattr(args, f"{kind}_arg"):
                name, _, value = part.partition("=")
                shown = _match(r"--[a-z][a-z\-]{1,40}", name)
                # `--confirm` alone means the one for the RAM stage.
                given += [f"--{kind}-arg={name}" if name == CONFIRM else name] if shown else []
                self.report.other_arguments += bool(value) if shown else 1
            limit = getattr(args, f"{kind}_limit")
            if limit != LIMITS[kind]:
                own = TAN_LIMITS.get(kind, 0)  # none for a flash, which is never stopped
                self.report.changed_limits.append(f"`--{kind}-limit` {limit:g} s" + (
                    f" (shorter than tan's own limit, {own:g} s)" if limit <= own else ""))
        self.report.options = list(dict.fromkeys(given))
        planned = self.report.planned
        self.report.test_options = [
            *["--tan"] * (args.tan != "tan"),
            *["--stage"] * any(a.split("=")[0] == "--stage" for a in args.given),
            *[ANYWAY] * args.without_other_core,
            *(f"--{stage}" for stage, runs in planned.items() if runs != RELEASE_RUNS[stage])]

    # -- what board_boot_list_test.py decides in another way --

    def verdict(self) -> tuple[int, list[str]]:
        return verdict(self.report)

    def summary(self) -> str:
        return summary(self.report)

    def judge(self, kind: str, code: int, envelope: Any, image: Any) -> tuple[str, str, dict[int, str]]:
        other = next((i.name for i in self.images["ram"] if i is not image), "")
        return judge(kind, code, envelope, image, self.held, other)

    def retries(self, kind: str, envelope: Any, by_wrapper: int) -> int | None:
        return hidden_retries(kind, envelope, by_wrapper)

    # -- files --

    def save(self) -> None:
        code, reasons = self.verdict()
        body = {
            "schemaVersion": 1, "startedAt": self.started,
            "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "complete": self.report.finished, "exitCode": code, "reasons": reasons,
            "note": "This file can hold paths and user names. Do not publish it.",
            "tan": self.tan, "arguments": self._arguments(),
            "fullReleaseTest": full_release_test(self.report), **vars(self.report),
        }
        self._replace("results.json", json.dumps(body, indent=1) + "\n")

    def _arguments(self) -> list[str]:
        """This program's arguments without the serial number of a probe."""
        out: list[str] = []
        for part in self.args.given:
            if out and out[-1].endswith("--probe-serial"):
                part = re.sub(r"[^=]+$", "<number>", part)  # also in `--ram-arg=<value>`
            out.append(without_serials(re.sub(r"(--probe-serial=).+", r"\1<number>", part)))
        return out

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

    def tan_run(self, stage: str, number: int, project: str, *, kind: str,
                image: Image | RamImage | None = None) -> dict[str, Any]:
        """Run tan once and record it. `kind` is the stage whose rules apply."""
        writes = kind == "flash"
        self.report.current = {"stage": stage, "number": number, "mayWrite": writes}
        self.save()
        stem = self.output / "runs" / f"{stage}-{number:04d}"
        out, err = Path(f"{stem}.json"), Path(f"{stem}.stderr.txt")
        argv = self._argv(self.command(kind, project))
        unsaved: list[Exception] = []

        def started(pid: int) -> None:
            try:  # a full disk must not end the watch over a running flash
                if writes:
                    self.flash.name(pid)
                self.report.current = {**(self.report.current or {}), "pid": pid}
                self.save()
            except Exception as error:  # noqa: BLE001 -- raised once tan has ended
                unsaved.append(error)

        if writes:
            self.flash.reserve()
        since = time.time()
        try:
            ended = run_program(argv, out, err, getattr(self.args, f"{kind}_limit"), self.stop,
                                writes=writes, on_start=started)
        except OSError:  # tan did not start
            if writes:
                self.flash.release()
            raise
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        # The record goes only when nothing can still be writing: tan ended by itself within our
        # limit, and the flash was ok or failed long before tan's own limit.
        if (writes and ended_properly(ended.returncode, envelope) and not ended.timed_out
                and (ended.returncode == 0 or ended.seconds < FLASH_LATE_S)):
            self.flash.release()
        elif writes:
            self.hands_off = True
            self.report.problems.append(f"a flash may still be writing. {WAIT} Only then delete the file "
                                        "that the script named")
            say(f"STATE UNKNOWN. {self.flash.advice}")
        elif jlink_left_running(envelope):
            self.hands_off = True
            self.report.problems.append(f"a J-Link may still use the board. {WAIT}")
            say(f"STATE UNKNOWN. A J-Link may still use the board. {WAIT}")
        held: dict[int, str] = {}
        if ended.timed_out and writes:
            result, reason = UNKNOWN, "the flash passed its time limit and was not stopped"
        elif ended.timed_out:
            result, reason = TIMEOUT, "tan passed its time limit and was stopped"
        elif ended.stopped:
            result, reason = STOPPED, ""
        else:
            code = -1 if ended.returncode is None else ended.returncode
            result, reason, held = self.judge(kind, code, envelope, image)
        copies, texts = self._keep_transcripts(envelope, stem, since)
        facts = [jlink_facts(text) for text in texts]
        versions, firmware, serials = (set().union(*(f[n] for f in facts)) for n in range(3))
        # A wrapper around JLinkExe can repeat a session where tan cannot see it.
        native = jlink_is_native(envelope)
        if native and not any(WRAPPER_STARTS in text for text in texts):
            by_wrapper: int | None = 0
        else:
            by_wrapper = None if native is None else wrapper_repeats(texts, envelope)
        board: dict[str, Any] = board_ids(kind, envelope)
        same_serial = self._same_serial(board.pop("serial"), serials)
        changed = same_serial is False
        if result == OK:
            # A value one command leaves out is not known, which is no change.
            self.board = {key: self.board.get(key) or value for key, value in board.items()}
            changed |= any(value not in (None, self.board[key]) for key, value in board.items())
        if changed and result in (OK, FAILED):
            result, reason = CHANGED, "the chip ID or the probe is not the one the test began with"
        elif result == FAILED and self._is_setup(stage, envelope):
            result = SETUP
        board["sameSerial"] = same_serial  # not the number itself
        if writes:
            self.held = held
            self.hands_off |= result != OK
        run = {
            "stage": stage, "number": number, "kind": kind, "result": result, "reason": reason,
            "seconds": round(ended.seconds, 3), "exitCode": ended.returncode, "project": project,
            "issueCodes": issue_codes(envelope), "errorCodes": issue_codes(envelope, "error"),
            "warningCodes": issue_codes(envelope, "warning"),
            "retries": None if by_wrapper is None else self.retries(kind, envelope, by_wrapper),
            "otherCore": other_core_states(envelope),
            "otherCoreTested": other_core_tested(envelope) if writes and self.needs_core else None,
            "native": native, "wrapperRepeats": by_wrapper, "secondReads": second_reads(envelope),
            "board": board, "held": {f"0x{a:08X}": h for a, h in held.items()},
            "transcripts": copies, "jlink": sorted(versions), "firmware": sorted(firmware),
            "output": str(out),
        }
        self.report.runs.append(run)
        if not (writes and ended.returncode is None):  # else the record keeps naming that process
            self.report.current = None
        self.save()
        if unsaved:
            raise unsaved[0]
        if not ended.cleaned and not writes:
            raise CannotRun("a program that tan started could not be stopped, "
                            "so the probe may still be in use", f"process {ended.pid}")
        return run

    def _same_serial(self, from_tan: str | None, from_transcripts: set[str]) -> bool | None:
        """Whether every serial number of this run is the first one seen, `None` when neither tan
        nor a transcript names one. USB pads the number with zeros, J-Link Commander may not."""
        found = {serial.strip().lstrip("0") for serial in (from_tan or "", *from_transcripts)} - {""}
        if not found:
            return None
        self.serial = self.serial or min(found)
        return found == {self.serial}

    def _is_setup(self, stage: str, envelope: Any) -> bool:
        """Whether tan refused because of the bench or the command line. Only the uncounted runs
        that come first can show that: what worked once is no setup problem later. A warning is
        no refusal, except that tan says "add --confirm" with one."""
        if stage not in ("before", "ram-warm-up", "warm-up"):
            return False
        cause = _dict(_dict(_dict(envelope).get("data")).get("connection")).get("cause")
        codes = set(issue_codes(envelope, "error"))
        codes |= {"flash.confirm-required"} & set(issue_codes(envelope))
        if stage != "before":
            codes -= {"flash.probe-ambiguous", "flash.probe-not-found"}
            cause = None
        return bool(codes & (set(NEEDS_OPTION) | SETUP_CODES)) or (
            isinstance(cause, str) and cause in SETUP_CAUSES)

    def _argv(self, command: list[str]) -> list[str]:
        if self.tan.lower().endswith((".cmd", ".bat")) and any(
                set(part) & set('&|<>^%"!') for part in (self.tan, *command)):
            raise CannotRun("an argument holds a character that a Windows .cmd program misreads",
                            "one of & | < > ^ % \" ! in the tan path, a project path or an option")
        return [self.tan, *command]

    def _keep_transcripts(
        self, envelope: Any, stem: Path, since: float
    ) -> tuple[list[str], list[str]]:
        """Copy this run's transcripts, because tan keeps only the newest 10: `(copies, texts)`. One
        that is missing or older than the run leaves no text, so the whole run is "not known"."""
        copies: list[str] = []
        texts: list[str] = []
        usable = True
        for index, source in enumerate(dict.fromkeys(transcript_paths(_dict(envelope).get("data"))), 1):
            target = Path(f"{stem}.transcript-{index}.log")
            try:
                # The clock of a file system can be a few milliseconds behind.
                usable &= os.stat(source).st_mtime >= since - 0.1
                shutil.copyfile(source, target)
                if source in session_transcripts(envelope):
                    texts.append(target.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                usable = False
                continue
            copies.append(str(target))
        return copies, texts if usable else []

    # -- the parts --

    def prepare(self) -> None:
        """Everything that can be refused before the board is touched."""
        self.lock.take()
        self.flash.check()
        out = self.output / "runs" / "version.txt"
        ended = run_program(self._argv(["--version"]), out, out.with_suffix(".stderr.txt"), 120, self.stop)
        match = re.search(r"^tan (\S+)\s*$", out.read_text(encoding="utf-8", errors="replace"), re.M)
        if ended.returncode != 0 or match is None:
            raise CannotRun("`tan --version` did not answer", f"program: {self.tan}")
        self.report.tan_version = match.group(1)
        self.report.tan_source = self.source = tan_source(self.tan)
        say(f"Tested tan: {self.source}")
        self.report.som = self._som()
        if "ram" in self.report.planned:
            self._check_ram()
        if "flash" in self.report.planned:
            self._preview()

    def _projects(self) -> list[str]:
        return self.args.ram_project + self.args.flash_project

    def _som(self) -> str | None:
        """The SoM type the builds were made for."""
        found = set()
        for project in self._projects():
            manifest = Path(project, "build", "system-manifest.yaml")
            if manifest.is_file():
                text = manifest.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"\bsku:\s*[\"']?(E1M[A-Za-z0-9\-]+)", text)
                found |= {match.group(1)} if match else set()
        if len(found) > 1:
            raise CannotRun("the projects are built for different SoM types", ", ".join(sorted(found)))
        return next(iter(found), None)

    def _dry_run(self, kind: str, index: int, project: str) -> tuple[Any, Path]:
        """Ask tan what it would do (`--dry-run` starts no J-Link)."""
        out = self.output / "runs" / f"{kind}-preview-{'AB'[index]}.json"
        ended = run_program(self._argv([*self.command(kind, project), "--dry-run"]), out,
                            out.with_suffix(".stderr.txt"), 300, self.stop)
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        return (envelope if ended.returncode == 0 else {**(envelope or {}), "ok": False}), out

    def _check_ram(self) -> None:
        """Refuse RAM programs that could damage the board or could not prove that they ran."""
        images, programs = self.images["ram"], []
        for index, project in enumerate(self.args.ram_project):
            envelope, out = self._dry_run("ram", index, project)
            image = read_ram_image(project, envelope)
            if image is None:
                raise CannotRun("tan did not say completely what it would load into RAM, or the program "
                                f"keeps no text there ({public_codes(issue_codes(envelope))})", f"see {out}")
            files = {path: file_sha256(path) for path in image.files.values()}
            check_ram_image(image, own_memory(_dict(envelope.get("sdk")).get("root"), self.report.som,
                                              image.entry))
            programs.append(Path(image.files["binary"]).read_bytes())
            images.append(image)
            self.ram_files |= files
        names = [image.name.encode() for image in images]
        if any((name in program) != (mine == its) for mine, name in enumerate(names)
               for its, program in enumerate(programs)):
            raise CannotRun("each RAM project must print the name of its own folder, and not that of the "
                            "other one", ", ".join(i.name for i in images))
        if images[0].console != images[1].console:
            raise CannotRun("the two RAM projects do not keep their text at the same address, so old text "
                            "could pass for new")

    def _ram_unchanged(self) -> None:
        if None in self.ram_files.values() or any(
                file_sha256(path) != digest for path, digest in self.ram_files.items()):
            raise CannotRun("a RAM project changed after it was checked. Start the test again")

    def _preview(self) -> None:
        """Print what each flash will write."""
        listed = []
        for index, project in enumerate(self.args.flash_project):
            envelope, out = self._dry_run("flash", index, project)
            image = read_image(project, envelope)
            if image is None:
                raise CannotRun("tan did not say completely what the flash would write, or this kind "
                                f"of flash cannot be read back ({public_codes(issue_codes(envelope))})",
                                f"see {out}")
            self.images["flash"].append(image)
            listed.append(lists_both_cores(envelope))
            self.needs_core |= can_hold_other_core(_dict(envelope.get("sdk")).get("root"), self.report.som)
        self.both_listed = False if False in listed else None if None in listed else True
        first, second = self.images["flash"]
        if first.sizes.keys() != second.sizes.keys() or first.statuses != second.statuses:
            raise CannotRun("the two flash projects do not write the same addresses")
        both = first.hashes.keys() & second.hashes.keys()
        if not both or any(first.hashes[a] == second.hashes[a] for a in both):
            raise CannotRun("the two flash projects write the same data, so a flash would prove nothing")
        self.report.will_write = [r for image in (first, second) for r in image.rows]
        say(f"THE FLASH STAGE WRITES THE BOARD'S FLASH MEMORY {self.report.planned['flash'] + 1} times, "
            "with two images in turn:")
        for image in (first, second):
            for row in image.rows:
                say(f"  {row.get('name')}: {row['size']} bytes at {row['address']}, from {row.get('path')}")
        say("  tan can replace the board's boot list too. The old content is not saved.")
        if self.needs_core and self.both_listed is False and not self.args.without_other_core:
            say("THE FLASH STAGE WILL END AS \"NOT TESTED\", so this test cannot pass.\n  The boot list of a flash "
                f"project does not start both Cortex-M55 cores: {TWO_CORES}.\n"
                "  Press Ctrl-C now to stop and correct this. For a test only, let it go on.")

    def check(self, when: str) -> None:
        """One connection before or after the test."""
        run = self.tan_run(when, 1, self._projects()[0], kind="connections")
        self._explain_setup(run)
        if when == "before" and run["result"] not in (OK, STOPPED):
            raise CannotRun("the first connection failed, so the test did not go on",
                            f"see {run['output']}")

    def _explain_setup(self, run: dict[str, Any]) -> None:
        """Say which option tan asked for: with one board it should need none."""
        if run["result"] != SETUP:
            return
        for code in run["issueCodes"]:
            if code in NEEDS_OPTION and (code in run["errorCodes"] or code == "flash.confirm-required"):
                raise CannotRun(f"tan needs an option for this bench: {NEEDS_OPTION[code]} (`{code}`)")
        raise CannotRun("tan refused to start: check the probe, the J-Link software and the projects "
                        f"({public_codes(run['issueCodes'])})", f"see {run['output']}")

    def _tests_nothing(self, run: dict[str, Any]) -> bool:
        """Whether more flashes are of no use after this good one, because the other Cortex-M55 has no program
        that tan could hold. Before the first flash the board can have been without one, and that flash has now
        put it there. When the previews do not say it, the next flash does."""
        if run["otherCoreTested"] is not False or self.args.without_other_core:
            return False
        return run["stage"] != "warm-up" or "held" in run["otherCore"] or self.both_listed is False

    def check_open_flash(self, why: str) -> None:
        """Refuse while an earlier flash of this board may be incomplete. tan can stop then, because this test
        cannot answer its question, and not always in the first run: the flash stage asks only when it comes
        to a sector that has lost data, and that can be in the second project, after a write."""
        serial = self.serial or self.args.probe_serial
        found = find(TEST, serial, self.board.get("usbPath") or self.args.probe_usb_path)
        if found is not None:
            raise CannotRun(f"an earlier `tan flash` of this board may be incomplete, so {why}. This test wrote "
                            "nothing to the flash memory", found[0])

    def stage(self, stage: str) -> None:
        planned, failures = self.report.planned[stage], 0
        steps = [(stage, number) for number in range(1, planned + 1)]
        first = {"ram": "ram-warm-up", "flash": "warm-up"}.get(stage)
        if first:
            self.check_open_flash(f"tan can stop the {stage} stage with a question")
            # Not counted: after it the board holds the other image, so that the first counted run
            # has to change it.
            steps.insert(0, (first, 1))
        for name, number in steps:
            if self.stop.count:
                return
            image = self.images[stage][number % 2 == 0 or name == first] if first else None
            if stage == "ram":
                self._ram_unchanged()
            run = self.tan_run(name, number, image.project if image else self._projects()[0],
                               kind=stage, image=image)
            self._explain_setup(run)
            if run["result"] != OK:
                failures += run["result"] != STOPPED
                say(f"{name} {number}/{planned}: {run['result'].upper()} {run['reason']} "
                    f"{' '.join(run['errorCodes'])}\n  see {run['output']}")
                if stage == "flash":
                    self.report.problems.append(
                        "flash: stopped at the first failure; a flash is never repeated")
                    return
                if run["result"] == CHANGED or self.hands_off or failures >= MAX_FAILURES:
                    self.report.problems.append(f"{stage}: stopped after {failures} failures")
                    return
            elif number % 10 == 0 or stage == "flash" or number == planned:
                say(f"{name} {number}/{planned}: ok, {run['seconds']:.1f} s, failures: {failures}")
            if self._tests_nothing(run):
                say(f"The flash stage ends here. {not_tested(self.report)}")
                return

    def _go(self) -> None:
        try:
            self._all_stages()
        finally:
            self._source_again()

    def _source_again(self) -> None:
        """The checkout must hold the same tan and the same test until the end."""
        began = commit_of(self.source or "")
        if began is None:  # nothing to compare with, and the summary says so
            return
        now = changed = ""
        for number in range(1 + SOURCE_READS):  # one slow or failed read must not cost a whole test
            if number == 1:
                say("The runs are done. Reading the source again, please wait and do not press Ctrl-C.")
            if number:
                time.sleep(SOURCE_PAUSE_S)
            try:
                now = tan_source(self.tan)
            except OSError as error:
                now = f"commit not known: {error}"
            if now == self.source:
                return
            if commit_of(now) not in (None, began):
                changed = now  # a later read that fails does not undo this
        if not changed:
            what = "the source could not be read again at the end of the test"
            text = (f"{what}, so it is not known whether it stayed the same. Leave the checkout as "
                    "it is, close programs that use it, and start the test again")
        else:
            what = "the source changed during the test"
            text = ("the source of tan or of this test changed during the test, so it is not known what was "
                    "tested. Start the test again, and leave the checkout as it is until the test ends")
        self.report.tan_source = f"commit not known: {what}, which began with commit {''.join(began)}"
        self.report.details.append(f"source at the start: {self.source}\nsource at the end: {changed or now}")
        self.report.finished = False
        self.report.problems.append(text)

    def _all_stages(self) -> None:
        self.note_options()
        self.report.system = system_name()
        self.prepare()
        if warning := not_for_release(self.source or ""):
            say(warning)
        if not self.stop.count:
            self.check("before")
        for name in self.report.planned:
            if self.stop.count:
                break
            if name == "flash" and any(r["result"] != OK for r in self.report.runs):
                self.report.problems.append("flash: not started, because an earlier run failed")
                break
            self.stage(name)
            if self.hands_off or any(r["result"] == CHANGED for r in self.report.runs):
                return
        if not self.stop.count:
            self.check("after")
        self.report.finished = not self.stop.count and not self.hands_off

    def run(self) -> int:
        try:
            self._go()
        except CannotRun as err:
            self.report.problems.append(str(err))
            self.report.details.append(err.detail)
            say(f"Cannot go on: {err}" + (f"\n  {err.detail}" if err.detail else ""))
        except Exception as err:  # noqa: BLE001 -- the runs so far must still be reported
            self.report.problems.append(f"an unexpected error ended the test ({type(err).__name__})")
            text = without_serials(traceback.format_exc())
            self.report.details.append(text)
            say(text)
        finally:
            self.lock.drop()
        if self.stop.count:
            self.report.problems.insert(0, "interrupted by the user")
        self.save()
        text = self.summary()
        self._replace("summary.md", text)
        say(f"\n{text}\nFor a public issue: {self.output / 'summary.md'}\n"
            f"Private, do not publish: {self.output / 'results.json'} and {self.output / 'runs'}")
        return self.verdict()[0]


def system_name() -> str:
    machine = platform.machine()
    if os.name == "nt":
        # Windows 11 still calls itself 10; build 22000 is its first.
        build = sys.getwindowsversion().build
        return f"Windows {'11' if build >= 22000 else platform.release()} (build {build}, {machine})"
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
        epilog="Exit code: 0 the full release test passed, 1 fail, 2 could not run or incomplete, "
               "3 only a part was run and passed. See docs/board-repeat-test.md.", allow_abbrev=False)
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
    p.add_argument("--ram-project", action="append", default=[], metavar="DIR",
                   help="a built project that runs from RAM and prints the name of its folder; give two")
    p.add_argument("--flash-project", action="append", default=[], metavar="DIR",
                   help="a built project for the flash memory; give two that differ")
    p.add_argument("--core", help="passed to tan")
    p.add_argument("--probe-usb-path", help="passed to tan, for a bench with several probes (Linux)")
    p.add_argument("--probe-serial", help="passed to tan, for a bench with several probes")
    p.add_argument("--confirm", action="store_true",
                   help="passed to `tan flash --ram`, which needs it; the flash stage runs without it")
    p.add_argument(ANYWAY, action="store_true",
                   help="go on with the flash stage when tan did not hold the other Cortex-M55; the result then "
                        "never counts for a release")
    p.add_argument("--output", metavar="DIR",
                   help="new folder for the results (default: board-repeat-test-<time>)")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a path the console cannot show
    if sys.platform not in ("linux", "win32"):
        say("The board repeat test does not run here: it is untested on macOS and other systems.")
        return EXIT_INCOMPLETE
    p = parser()
    args = p.parse_args(argv)
    args.given = sys.argv[1:] if argv is None else argv
    chosen = set(args.stage or (STAGES if args.write_flash else STAGES[:2]))
    args.stage = [s for s in STAGES if s in chosen]
    if "flash" in chosen and not args.write_flash:
        p.error("the flash stage writes the board's flash memory: add --write-flash to allow it")
    if args.flash_limit > TAN_FLASH_LIMIT_S:
        p.error(f"--flash-limit can be at most {TAN_FLASH_LIMIT_S:.0f}")
    if "ram" in chosen and len(args.ram_project) != 2:
        p.error("the ram stage needs --ram-project twice, with two projects that differ")
    if "flash" in chosen and len(args.flash_project) != 2:
        p.error("the flash stage needs --flash-project twice, with two projects that differ")
    if not args.ram_project and not args.flash_project:
        p.error("the connections stage needs --ram-project or --flash-project, to know the board")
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
