#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The board repeat test: run `tan` many times against one real board (tan-cli#1693).

How to run it and what a failure means is in docs/board-repeat-test.md. Standard library only,
Linux and Windows.

It uses `tan` as a customer does and starts no J-Link program itself. A run is judged by the
`--format json` output and the exit code. The J-Link version and the probe firmware are in no
JSON field, so they are read from the transcript files whose paths the JSON names.

Rules the code below keeps:

* A value that is missing, or not of the expected type, is "not known" and never counts as good.
* A flash that failed is not repeated, and a flash is never killed: it may be writing.
* `summary.md` is made for a public issue. Only text that passes `public()` goes into it.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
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
#: A connections or RAM stage ends after this many failures.
MAX_FAILURES = 10
#: The most hidden retries allowed, in the whole test and in single stages.
MAX_RETRIES = 3
MAX_STAGE_RETRIES = {"ram": 1, "flash": 0}

EXIT_PASS, EXIT_FAIL, EXIT_INCOMPLETE, EXIT_PARTIAL = 0, 1, 2, 3

WRAPPER_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE")
#: Environment settings that change how tan connects or whether it writes.
NOTED_ENV = (*WRAPPER_ENV, "TAN_JLINK", "ALP_FLASH_FORCE")
#: The J-Link sessions a run needs, as `kind` in `data.connection.attempts`, in this order.
NEEDED_SESSIONS = {"connections": ("identify",), "ram": ("ram-load",),
                   "flash": ("mram-write", "read")}

#: tan refused because an option is missing: what to add.
NEEDS_OPTION = {
    "flash.confirm-required": "--confirm",
    "flash.probe-ambiguous": "--probe-usb-path or --probe-serial",
    "flash.atoc-replacement-unacknowledged": "--flash-arg=--atoc-unqueryable",
}
#: tan refused because the bench, the project or the command line does not fit the test.
SETUP_CODES = {
    "flash.probe-not-found", "cli.parse-error", "flash.manifest-not-found",
    "flash.manifest-invalid", "flash.slice-not-built", "flash.nothing-matched",
    "flash.sdk-root-not-found", "flash.ram-image-not-ram-linked", "flash.ram-run-only-project",
    "flash.ram-core-unsupported", "flash.mram-image-not-mram-linked",
}
#: The same as `data.connection.cause`.
SETUP_CAUSES = {"no-probe", "several-probes", "jlink-missing"}

OK, FAILED, MISMATCH = "ok", "failed", "read-back mismatch"
TIMEOUT, UNKNOWN, STOPPED = "time limit", "state unknown", "stopped by the user"
CHANGED, SETUP = "another board or probe", "could not run"
#: Results that say nothing about the board.
NOT_COUNTED = {STOPPED, SETUP}

REPOSITORY = Path(__file__).resolve().parents[2]


class CannotRun(Exception):
    """The test cannot start or go on. `args[0]` is public; `detail` stays on this machine."""

    def __init__(self, public_text: str, detail: str = "") -> None:
        super().__init__(public_text)
        self.detail = detail


# ── reading what tan reported ───────────────────────────────────────────────


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]] | None:
    """A list that holds only objects, else `None`: one odd row makes the list unusable."""
    if isinstance(value, list) and all(isinstance(v, dict) for v in value):
        return value
    return None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _match(pattern: str, value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _address(value: Any) -> int | None:
    return int(value, 16) if _match(r"0x[0-9A-Fa-f]{1,16}", value) else None


def _sha256(value: Any) -> str | None:
    return value.lower() if _match(r"[0-9A-Fa-f]{64}", value) else None


def file_sha256(path: Any) -> str | None:
    if not isinstance(path, (str, Path)):  # `open` takes a number for one of our own open files
        return None
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except (OSError, ValueError):
        return None


def parse_envelope(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and "exitCode" in value else None


def issue_codes(envelope: Any, severity: str | None = None) -> list[str]:
    return [i["code"] for i in _rows(_dict(envelope).get("issues")) or []
            if isinstance(i.get("code"), str) and severity in (None, i.get("severity"))]


def entries_of(envelope: Any) -> list[dict[str, Any]] | None:
    return _rows(_dict(_dict(envelope).get("data")).get("entries"))


def chip_id(value: Any) -> str | None:
    """A SW-DP ID a chip can answer with: all zeros or all ones means that none did."""
    text = _match(r"0x[0-9A-Fa-f]{8}", value)
    return None if text is None or int(text, 16) in (0, 0xFFFFFFFF) else text.upper()


def board_ids(kind: str, envelope: Any) -> dict[str, str | None]:
    """Which chip and probe answered: `{chip, serial, usbPath}`, `None` where tan does not say."""
    data = _dict(_dict(envelope).get("data"))
    if kind == "connections":
        rows = [(_dict(data.get("identity")).get("dpidr"), _dict(data.get("probe")))]
    else:
        rows = [(_dict(e.get("jlink")).get("dpidr"), _dict(e.get("probe")))
                for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    found = [{"chip": chip_id(chip), "serial": _match(r".+", probe.get("serial")),
              "usbPath": _match(r".+", probe.get("usbPath"))} for chip, probe in rows]
    if not found or any(f != found[0] for f in found):
        return {"chip": None, "serial": None, "usbPath": None}
    return found[0]


def hidden_retries(kind: str, envelope: Any) -> int | None:
    """How often tan repeated a J-Link session in this run, or `None` when that is not known.

    Only a complete `data.connection.attempts` counts: it must also hold every session this
    kind of run needs, or tan ran J-Link somewhere without listing it."""
    data = _dict(_dict(envelope).get("data"))
    attempts = _rows(_dict(data.get("connection")).get("attempts"))
    if not attempts:
        return None
    if any(not _match(r"(?s).+", a.get("session")) or not isinstance(a.get("kind"), str)
           or _count(a.get("attempt")) is None for a in attempts):
        return None
    kinds = iter(a["kind"] for a in attempts)
    if not all(needed in kinds for needed in NEEDED_SESSIONS[kind]):  # `in` moves `kinds` on
        return None
    return sum(1 for a in attempts if a["attempt"] > 1)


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


def jlink_facts(text: str) -> tuple[set[str], set[str], set[str]]:
    """`(versions, firmware strings, probe serial numbers)` in one transcript."""
    versions = re.findall(r"^(?:SEGGER J-Link Commander|DLL version) (V\d+\.\d+[a-z]?)\b", text, re.M)
    firmware = re.findall(r"^Firmware: (.+?)\s*$", text, re.M)
    serials = re.findall(r"^S/N: (\d+)\s*$", text, re.M)
    return set(versions), {without_serials(f) for f in firmware}, set(serials)


def without_serials(text: str) -> str:
    """`text` without any number that is long enough to be a serial number. Paths stay whole."""
    return re.sub(r"(?<![\w/\\.\-])\d{6,}(?![\w/\\.\-])", "<number>", text)


# ── judging a run ───────────────────────────────────────────────────────────


@dataclass
class Image:
    """What one flash project writes, as tan's preview named it."""

    project: str
    statuses: dict[str, str]  # entry -> status
    sizes: dict[int, int]  # address -> bytes
    hashes: dict[int, str]  # address -> SHA-256; without the part tan signs anew each time
    rows: list[dict[str, Any]]  # to print


def _statuses(entries: list[dict[str, Any]]) -> dict[str, str] | None:
    pairs = [(e.get("id"), e.get("status")) for e in entries]
    if not all(isinstance(a, str) and isinstance(b, str) for a, b in pairs):
        return None
    return dict(pairs) if len(dict(pairs)) == len(pairs) else None


def _writes(entries: list[dict[str, Any]]) -> dict[int, dict[str, Any]] | None:
    """`{address: row}` of everything the entries write. `signed` marks the boot list that tan
    signs itself: its file exists only while the flash runs."""
    out: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        plan = _dict(entry.get("plan"))
        atoc = _dict(plan.get("atoc"))
        rows = _rows(plan.get("writes"))
        if not rows:
            return None
        for row in rows:
            address = _address(row.get("address"))
            if address is None or address in out or _count(row.get("size")) is None:
                return None
            signed = atoc.get("signedByTan") is True and _address(atoc.get("address")) == address
            out[address] = {**row, "signed": signed}
    return out or None


def read_image(project: str, envelope: Any) -> Image | None:
    """The preview (`--dry-run`) of one flash project, or `None` when it leaves anything open."""
    entries = entries_of(envelope)
    if not entries or _dict(envelope).get("ok") is not True or _dict(envelope).get("command") != "flash":
        return None
    if "flash.preview-sign-skipped" in issue_codes(envelope):  # the boot list is not in the preview
        return None
    statuses, writes = _statuses(entries), _writes(entries)
    if statuses is None or writes is None or set(statuses.values()) - {"ok", "skipped"}:
        return None
    hashes: dict[int, str] = {}
    for address, row in writes.items():
        digest = file_sha256(row.get("path"))
        if digest is not None:
            hashes[address] = digest
        elif not row["signed"]:
            return None
    if not hashes:
        return None
    return Image(project, statuses, {a: r["size"] for a, r in writes.items()}, hashes,
                 list(writes.values()))


def judge(kind: str, returncode: int, envelope: Any, image: Image | None = None,
          previous: dict[int, str] | None = None) -> tuple[str, str, dict[int, str]]:
    """`(result, reason, what the flash now holds)` for a run that ended by itself."""
    if envelope is None:
        return FAILED, "tan printed no JSON result", {}
    if envelope.get("command") != ("probe" if kind == "connections" else "flash"):
        return FAILED, "the JSON result belongs to another command", {}
    if "flash.readback-mismatch" in issue_codes(envelope):
        return MISMATCH, "the board does not hold the image that was written", {}
    code = envelope.get("exitCode")
    if returncode != 0 or envelope.get("ok") is not True or code != 0 or isinstance(code, bool):
        return FAILED, "tan reported an error", {}
    if board_ids(kind, envelope)["chip"] is None:
        return FAILED, "tan reported success but no chip ID", {}
    if kind == "connections":
        if _dict(envelope.get("data")).get("verb") == "identify":
            return OK, "", {}
        return FAILED, "the JSON result belongs to another command", {}
    if kind == "ram":
        done = [e for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
        if done and all(e.get("status") == "ok" and e.get("method") == "ram_run"
                        and _dict(e.get("ram")).get("loaded") is True for e in done):
            return OK, "", {}
        return FAILED, "tan reported success but no program loaded into RAM", {}
    if image is None:
        return FAILED, "the image is not known", {}
    return _judge_flash(entries_of(envelope) or [], image, previous or {})


def _judge_flash(entries: list[dict[str, Any]], image: Image,
                 previous: dict[int, str]) -> tuple[str, str, dict[int, str]]:
    """Exactly the planned parts were written, read back in a new J-Link session, match the image
    (compared here, not only by tan) and differ from what the flash before left there."""
    writes = _writes(entries)
    if _statuses(entries) != image.statuses:
        return FAILED, "tan did not flash the parts that its preview named", {}
    if writes is None or {a: w["size"] for a, w in writes.items()} != image.sizes:
        return FAILED, "tan did not write what its preview named", {}
    held: dict[int, str] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        jlink = _dict(entry.get("jlink"))
        readback, fresh = _dict(jlink.get("readback")), _dict(jlink.get("freshReadback"))
        if fresh.get("state") == "differs":
            return MISMATCH, "a second read-back after the reset gave different data", {}
        for region in _rows(readback.get("regions")) or []:
            address = _address(region.get("address"))
            expected, actual = _sha256(region.get("sha256Expected")), _sha256(region.get("sha256Actual"))
            if region.get("match") is False or (expected and actual and expected != actual):
                return MISMATCH, "the board does not hold the image that was written", {}
            if (address is None or address in held or expected is None or actual is None
                    or region.get("match") is not True
                    or _count(region.get("size")) != image.sizes.get(address)):
                return FAILED, "the read-back is incomplete", {}
            held[address] = actual
        # J-Link may answer a read inside the write session from its cache.
        if (readback.get("ok") is not True or fresh.get("state") != "verified"
                or jlink.get("verification") != "readback-verified"):
            return FAILED, "the flash was not confirmed by a read-back in a new session", held
    if set(held) != set(image.sizes):
        return FAILED, "the flash was not read back completely", held
    for address, actual in held.items():
        now = file_sha256(writes[address].get("path"))
        if now is None and not writes[address]["signed"]:
            return FAILED, "an image file is gone, so the read-back cannot be checked", held
        if now not in (None, actual) or image.hashes.get(address, actual) != actual:
            return FAILED, "an image file changed during the test", held
        if previous.get(address) == actual:
            return FAILED, "this flash changed nothing, so it proves no write", held
    return OK, "", held


# ── processes ───────────────────────────────────────────────────────────────


def _stat(pid: int | str) -> list[str]:
    """`[state, parent, ...]` from Linux's /proc; the program name before it may hold spaces."""
    try:
        return Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()
    except OSError:
        return []


def process_start(pid: int) -> str | None:
    """When a running process started, in a form that no later process with the same number has.
    "" when no such process runs, `None` when that cannot be found out."""
    if os.name == "nt":
        return _windows_start(pid)
    stat = _stat(pid)
    if len(stat) < 20:
        return None if Path(f"/proc/{pid}").exists() else ""
    if stat[0] in ("Z", "X"):
        return ""
    try:  # the start time counts from the last boot
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None
    return f"{boot} {stat[19]}"


def _windows_start(pid: int) -> str | None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000 | 0x100000, False, pid)  # limited query, synchronize
    if not handle:
        return "" if ctypes.get_last_error() == 87 else None  # 87: no such process
    try:
        if kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0:
            return ""  # ended; only a handle keeps its number in use
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(ctypes.c_void_p(handle), *(ctypes.byref(t) for t in times)):
            return None
        return str(times[0].value)
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


class FlashLock:
    """The one file per user that names a running flash. It outlives this script, so that a later
    one does not touch a board that is still being written."""

    def __init__(self) -> None:
        self.path = Path.home() / ".cache" / "tan" / "board-repeat-test-flash.json"

    def check(self) -> None:
        """Refuse while the flash of an earlier test may still run; else remove its file."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            text = ""
        try:
            record = _dict(json.loads(text))
        except ValueError:
            record = {}
        pid, started = _count(record.get("pid")), record.get("started")
        if pid is not None:
            now = process_start(pid)
            if now == "" or (now and isinstance(started, str) and started and now != started):
                self.path.unlink(missing_ok=True)
                return
        raise CannotRun(
            "a flash from an earlier test may still be running",
            f"process {pid or 'not known'}. Wait for it to end. If you are sure that no tan runs, "
            f"delete {self.path}")

    def reserve(self) -> None:
        """Before the flash starts: the file must be writable and nobody else's."""
        self.check()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open("x", encoding="utf-8") as handle:
                handle.write("{}")
        except FileExistsError:
            raise CannotRun("another board repeat test is flashing", str(self.path)) from None

    def name(self, pid: int) -> None:
        self.path.write_text(json.dumps({"pid": pid, "started": process_start(pid)}),
                             encoding="utf-8")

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
    return f"{text}; commit {commit}" + (" WITH LOCAL CHANGES" if changes else "")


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
    return all(report.planned.get(s, 0) >= n for s, n in RELEASE_RUNS.items())


def probe_known(report: Report) -> bool:
    """Whether one value names the probe in every run, so that a change would be seen."""
    runs = report.counted()
    return bool(runs) and any(
        all(r["board"][key] is not None for r in runs) for key in ("sameSerial", "usbPath"))


def verdict(report: Report) -> tuple[int, list[str]]:
    """`(exit code, reasons)`. A proven failure wins over a missing value."""
    failures: list[str] = []
    missing = list(report.problems)
    counted = report.counted()
    for stage in ("before", *STAGES, "warm-up", "after"):
        bad = [r for r in report.of(stage) if r["result"] != OK]
        if bad:
            name = {"before": "first connection", "after": "last connection",
                    "warm-up": "first flash"}.get(stage, stage)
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
    return "the same probe in every run" if probe_known(report) else "probe identity not known"


def _retries_text(runs: list[dict[str, Any]]) -> str:
    blind = sum(1 for r in runs if r["retries"] is None)
    known = sum(r["retries"] or 0 for r in runs)
    if not runs:
        return "-"
    if blind == len(runs):
        return "not known"
    return str(known) if not blind else f"at least {known} (not known in {blind} runs)"


def summary(report: Report) -> str:
    code, reasons = verdict(report)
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
        "", "| Stage | Runs | Failures | Hidden retries | Median | Slowest |",
        "|---|---|---|---|---|---|",
    ]
    rows = [(s, report.of(s), report.planned.get(s, 0)) for s in STAGES]
    rows.append(("not counted: first and last", [r for r in report.counted() if r["stage"] not in STAGES],
                 3 if "flash" in report.planned else 2))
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
            + f" | {sum(1 for r in runs if r['result'] != OK)} | {_retries_text(runs)} | {timing} |")
    if reasons:
        lines += ["", "Why it is not a pass:", "", *(f"- {r}" for r in reasons)]
    if given:
        lines += ["", "Options were given, so this run does not show that one board works with none."]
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
        #: A wrapper around JLinkExe can repeat a session where tan cannot see it.
        self.wrapped = any(os.environ.get(key) for key in WRAPPER_ENV)
        self.lock = FlashLock()
        self.images: list[Image] = []
        self.held: dict[int, str] = {}  # address -> what the last flash left there
        self.board: dict[str, str | None] = {}  # the first known chip ID and USB path
        self.serial: str | None = None  # the first known probe; never printed or saved
        self.board_left_alone = False  # a flash may still be writing: touch nothing
        self.started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # -- command lines --

    def _options(self, kind: str) -> list[str]:
        args, out = self.args, []
        for flag in ("core", "probe_usb_path", "probe_serial"):
            if getattr(args, flag) is not None:
                out += ["--" + flag.replace("_", "-"), getattr(args, flag)]
        if kind in ("ram", "flash") and args.confirm:
            out.append("--confirm")
        return out + getattr(args, f"{kind}_arg")

    def command(self, kind: str, project: str) -> list[str]:
        base = {
            "connections": ["probe", "identify", "--project", project],
            "ram": ["flash", project, "--ram"],
            "flash": ["flash", project, "--readback"],
        }[kind]
        return [*base, *self._options(kind), "--format", "json"]

    def note_options(self) -> None:
        """The names of the options given, never their values: those can identify a bench."""
        args = self.args
        given = [f"--{flag.replace('_', '-')}" for flag in ("core", "probe_usb_path", "probe_serial")
                 if getattr(args, flag) is not None] + ["--confirm"] * args.confirm
        for kind in STAGES:
            for part in getattr(args, f"{kind}_arg"):
                name, _, value = part.partition("=")
                shown = _match(r"--[a-z][a-z\-]{1,40}", name)
                given += [name] if shown else []
                self.report.other_arguments += bool(value) if shown else 1
            limit = getattr(args, f"{kind}_limit")
            if limit != LIMITS[kind]:
                self.report.changed_limits.append(f"`--{kind}-limit` {limit:g} s")
        self.report.options = list(dict.fromkeys(given))

    # -- files --

    def save(self) -> None:
        code, reasons = verdict(self.report)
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
                image: Image | None = None) -> dict[str, Any]:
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
                    self.lock.name(pid)
                self.report.current = {**(self.report.current or {}), "pid": pid}
                self.save()
            except Exception as error:  # noqa: BLE001 -- raised once tan has ended
                unsaved.append(error)

        if writes:
            self.lock.reserve()
        since = time.time()
        try:
            ended = run_program(argv, out, err, getattr(self.args, f"{kind}_limit"), self.stop,
                                writes=writes, on_start=started)
        except OSError:  # tan did not start
            if writes:
                self.lock.release()
            raise
        if writes and ended.returncode is not None:
            self.lock.release()
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        held: dict[int, str] = {}
        if ended.timed_out and writes:
            result, reason = UNKNOWN, "the flash passed its time limit and was not stopped"
            self.board_left_alone = True
        elif ended.timed_out:
            result, reason = TIMEOUT, "tan passed its time limit and was stopped"
        elif ended.stopped:
            result, reason = STOPPED, ""
        else:
            code = -1 if ended.returncode is None else ended.returncode
            result, reason, held = judge(kind, code, envelope, image, self.held)
        copies, versions, firmware, serials = self._keep_transcripts(envelope, stem, since)
        board: dict[str, Any] = board_ids(kind, envelope)
        same_serial = self._same_serial(board.pop("serial"), serials)
        changed = same_serial is False
        if result == OK:
            # A value one command leaves out is not known, which is no change.
            self.board = {key: self.board.get(key) or value for key, value in board.items()}
            changed |= any(value not in (None, self.board[key]) for key, value in board.items())
        if changed and result in (OK, FAILED):
            result, reason = CHANGED, "the chip ID or the probe is not the one the test began with"
        elif result == FAILED and self._is_setup(stage, number, envelope):
            result = SETUP
        board["sameSerial"] = same_serial  # not the number itself
        if writes:
            self.held = held
        run = {
            "stage": stage, "number": number, "kind": kind, "result": result, "reason": reason,
            "seconds": round(ended.seconds, 3), "exitCode": ended.returncode, "project": project,
            "issueCodes": issue_codes(envelope), "errorCodes": issue_codes(envelope, "error"),
            "retries": None if self.wrapped else hidden_retries(kind, envelope), "board": board,
            "held": {f"0x{a:08X}": h for a, h in held.items()},
            "transcripts": copies, "jlink": sorted(versions), "firmware": sorted(firmware),
            "output": str(out),
        }
        if ended.returncode is None and writes:
            run["leftRunningPid"] = ended.pid
        self.report.runs.append(run)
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

    def _is_setup(self, stage: str, number: int, envelope: Any) -> bool:
        """Whether tan refused because of the bench or the command line. Only the first run of a
        kind can show that: what worked once is no setup problem later."""
        if number != 1 or stage in ("connections", "flash", "after"):
            return False
        cause = _dict(_dict(_dict(envelope).get("data")).get("connection")).get("cause")
        codes = set(issue_codes(envelope))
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
    ) -> tuple[list[str], set[str], set[str], set[str]]:
        """Copy this run's transcripts, because tan keeps only the newest 10, and read them. One
        that is missing or older than the run makes the facts of the whole run "not known"."""
        copies: list[str] = []
        versions: set[str] = set()
        firmware: set[str] = set()
        serials: set[str] = set()
        usable = True
        for index, source in enumerate(dict.fromkeys(transcript_paths(_dict(envelope).get("data"))), 1):
            target = Path(f"{stem}.transcript-{index}.log")
            try:
                # The clock of a file system can be a few milliseconds behind.
                usable &= os.stat(source).st_mtime >= since - 0.1
                shutil.copyfile(source, target)
                text = target.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                usable = False
                continue
            copies.append(str(target))
            found = jlink_facts(text)
            versions |= found[0]
            firmware |= found[1]
            serials |= found[2]
        return (copies, versions, firmware, serials) if usable else (copies, set(), set(), set())

    # -- the parts --

    def prepare(self) -> None:
        """Everything that can be refused before the board is touched."""
        self.lock.check()
        out = self.output / "runs" / "version.txt"
        ended = run_program(self._argv(["--version"]), out, out.with_suffix(".stderr.txt"), 120, self.stop)
        match = re.search(r"^tan (\S+)\s*$", out.read_text(encoding="utf-8", errors="replace"), re.M)
        if ended.returncode != 0 or match is None:
            raise CannotRun("`tan --version` did not answer", f"program: {self.tan}")
        self.report.tan_version = match.group(1)
        self.report.tan_source = tan_source(self.tan)
        self.report.som = self._som()
        if "flash" in self.report.planned:
            self._preview()

    def _projects(self) -> list[str]:
        ram = [self.args.ram_project] if self.args.ram_project else []
        return ram + self.args.flash_project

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

    def _preview(self) -> None:
        """Ask tan what each flash would write (`--dry-run` starts no J-Link), and print it."""
        for index, project in enumerate(self.args.flash_project):
            out = self.output / "runs" / f"flash-preview-{'AB'[index]}.json"
            ended = run_program(self._argv([*self.command("flash", project), "--dry-run"]), out,
                                out.with_suffix(".stderr.txt"), 300, self.stop)
            envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
            image = read_image(project, envelope) if ended.returncode == 0 else None
            if image is None:
                raise CannotRun("tan did not say completely what the flash would write, or this kind "
                                f"of flash cannot be read back ({public_codes(issue_codes(envelope))})",
                                f"see {out}")
            self.images.append(image)
        first, second = self.images
        if first.sizes.keys() != second.sizes.keys() or first.statuses != second.statuses:
            raise CannotRun("the two flash projects do not write the same addresses")
        both = first.hashes.keys() & second.hashes.keys()
        if not both or any(first.hashes[a] == second.hashes[a] for a in both):
            raise CannotRun("the two flash projects write the same data, so a flash would prove nothing")
        self.report.will_write = [r for image in self.images for r in image.rows]
        say(f"THE FLASH STAGE WRITES THE BOARD'S FLASH MEMORY {self.report.planned['flash'] + 1} times, "
            "with two images in turn:")
        for image in self.images:
            for row in image.rows:
                say(f"  {row.get('name')}: {row['size']} bytes at {row['address']}, from {row.get('path')}")
        say("  tan can replace the board's boot list too. The old content is not saved.")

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
            if code in NEEDS_OPTION:
                raise CannotRun(f"tan needs an option for this bench: {NEEDS_OPTION[code]} (`{code}`)")
        raise CannotRun("tan refused to start: check the probe, the J-Link software and the projects "
                        f"({public_codes(run['issueCodes'])})", f"see {run['output']}")

    def stage(self, stage: str) -> None:
        planned, failures = self.report.planned[stage], 0
        steps = [(stage, number) for number in range(1, planned + 1)]
        if stage == "flash":
            # Not counted: it makes sure that the first counted flash changes the board.
            steps.insert(0, ("warm-up", 1))
        for name, number in steps:
            if self.stop.count:
                return
            image = self.images[number % 2 == 0 or name == "warm-up"] if stage == "flash" else None
            project = image.project if image else self.args.ram_project
            if stage == "connections":
                project = self._projects()[0]
            run = self.tan_run(name, number, project, kind=stage, image=image)
            self._explain_setup(run)
            if run["result"] != OK:
                failures += run["result"] != STOPPED
                say(f"{name} {number}/{planned}: {run['result'].upper()} {run['reason']} "
                    f"{' '.join(run['errorCodes'])}\n  see {run['output']}")
                if stage == "flash":
                    self.report.problems.append(
                        "flash: stopped at the first failure; a flash is never repeated")
                    return
                if run["result"] == CHANGED or failures >= MAX_FAILURES:
                    self.report.problems.append(f"{stage}: stopped after {failures} failures")
                    return
            elif number % 10 == 0 or stage == "flash" or number == planned:
                say(f"{name} {number}/{planned}: ok, {run['seconds']:.1f} s, failures: {failures}")

    def _go(self) -> None:
        self.note_options()
        self.report.system = system_name()
        self.prepare()
        if not self.stop.count:
            self.check("before")
        for name in self.report.planned:
            if self.stop.count:
                break
            if name == "flash" and any(r["result"] != OK for r in self.report.runs):
                self.report.problems.append("flash: not started, because an earlier run failed")
                break
            self.stage(name)
            if any(r["result"] == CHANGED for r in self.report.runs):
                return
        if not self.stop.count and not self.board_left_alone:
            self.check("after")
        self.report.finished = not self.stop.count and not self.board_left_alone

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
    p.add_argument("--ram-project", metavar="DIR", help="a built project that runs from RAM")
    p.add_argument("--flash-project", action="append", default=[], metavar="DIR",
                   help="a built project for the flash memory; give two that differ")
    p.add_argument("--core", help="passed to tan")
    p.add_argument("--probe-usb-path", help="passed to tan, for a bench with several probes (Linux)")
    p.add_argument("--probe-serial", help="passed to tan, for a bench with several probes")
    p.add_argument("--confirm", action="store_true", help="passed to `tan flash`")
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
    if "ram" in chosen and not args.ram_project:
        p.error("the ram stage needs --ram-project")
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
