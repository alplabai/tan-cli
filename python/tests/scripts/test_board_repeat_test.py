# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_repeat_test.py` (tan-cli#1693) against a fake `tan`. No board, no J-Link.

The fake prints the fields the real `tan` 0.9.0-rc4 printed when it ran against a stand-in
JLinkExe, cut down to those the script reads. Each case changes one of them."""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "board_repeat_test.py"
_spec = importlib.util.spec_from_file_location("board_repeat_test", _SCRIPT)
assert _spec and _spec.loader
brt = importlib.util.module_from_spec(_spec)
sys.modules["board_repeat_test"] = brt
_spec.loader.exec_module(brt)

SERIAL = "000600000042"
USB_PATH = "3-4.2"
USER = "jane-private"
FIRMWARE = "J-Link V13 compiled Aug 26 2026 13:07:02"

FAKE = r'''
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, "plan.json")))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.txt"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if argv == ["--version"]:
    print("tan " + plan.get("version", "0.9.0-rc4")); sys.exit(0)
stage = "connections" if argv[0] == "probe" else "ram" if "--ram" in argv else "flash"
preview = "--dry-run" in argv
count_file = os.path.join(here, stage + ".count")
number = 0
if not preview:
    number = int(open(count_file).read()) + 1 if os.path.exists(count_file) else 1
    open(count_file, "w").write(str(number))
case = {**plan.get(stage, {}), **plan.get(stage + str(number), {})}
if case.get("child"):  # a J-Link in a process group of its own, as tan starts it
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    open(os.path.join(here, "child.pid"), "w").write(str(child.pid))
time.sleep(case.get("sleep", 0))
log = os.path.join(here, "jane-private-%s-%d.log" % (stage, number))
with open(log, "w") as fh:
    fh.write("SEGGER J-Link Commander %s (Compiled Sep  2 2026 12:35:07)\n" % case.get("jlink", "V9.74"))
    if case.get("firmware", "x"):
        fh.write("Firmware: %s\n" % case.get("firmware", "J-Link V13 compiled Aug 26 2026 13:07:02"))
    fh.write("S/N: 000600000042\n")
issues = [{"code": c, "severity": "error", "message": "SN 000600000042 at 3-4.2"} for c in case.get("errors", [])]
issues += [{"code": c, "severity": "info", "message": ""} for c in case.get("infos", [])]
if stage == "connections":
    data = {"identity": {"dpidr": "0x4C013477"}, "transcriptPath": log}
elif stage == "ram":
    data = {"entries": [{"status": "ok", "method": "ram_run", "ram": {"loaded": True}, "jlink": {
        "preflightAttempts": 1, "wrapperInUse": False, "transcriptPath": log,
        "failedSessions": case.get("failedSessions", [])}}]}
else:
    match = case.get("match", True)
    writes = [{"name": "app", "address": "0x80010000", "size": 64, "path": "/home/jane-private/a.bin"}]
    jlink = {} if preview else {
        "transcriptPath": log, "verification": case.get("verification", "readback-verified"),
        "readback": {"performed": True, "ok": match, "regions": [{"address": "0x80010000", "match": match}]},
        "freshReadback": {"state": case.get("fresh", "verified")}}
    data = {"entries": [{"status": "ok", "plan": {"writes": writes}, "jlink": jlink}]}
if "attempts" in case:
    data["connection"] = {"cause": None, "transcriptPath": log, "attempts": [
        {"session": "s", "kind": "read", "attempt": n, "outcome": "ok", "returncode": 0}
        for n in case["attempts"]]}
code = 1 if case.get("errors") else 0
print(json.dumps({"command": argv[0], "ok": code == 0, "exitCode": code, "data": data, "issues": issues}))
sys.exit(code)
'''


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for key in brt.NOTED_ENV:
        monkeypatch.delenv(key, raising=False)
    names = [n for n in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, n)]
    before = {n: signal.getsignal(getattr(signal, n)) for n in names}
    yield
    for name, handler in before.items():
        signal.signal(getattr(signal, name), handler)


def _bench(tmp_path: Path, **plan) -> Path:
    """A folder with the fake `tan`; `flash2={...}` changes only the second flash."""
    folder = tmp_path / USER
    folder.mkdir()
    (folder / "fake.py").write_text(FAKE, encoding="utf-8")
    (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    build = folder / "project" / "build"
    build.mkdir(parents=True)
    (build / "system-manifest.yaml").write_text("hw_info: {sku: E1M-AEN803}\n", encoding="utf-8")
    if os.name == "nt":
        tan = folder / "tan.cmd"
        tan.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\n', encoding="utf-8")
    else:
        tan = folder / "tan"
        tan.write_text(f'#!/bin/sh\n"{sys.executable}" "{folder}/fake.py" "$@"\n', encoding="utf-8")
        tan.chmod(tan.stat().st_mode | stat.S_IXUSR)
    return tan


def _args(tan: Path, *extra: str, runs: int = 3) -> list[str]:
    project = str(tan.parent / "project")
    return ["--tan", str(tan), "--output", str(tan.parent / "out"), "--connections", str(runs),
            "--ram", str(runs), "--flash", str(runs), "--ram-project", project,
            "--flash-project", project, *extra]


def _run(tan: Path, *extra: str, runs: int = 3) -> tuple[int, dict, str]:
    code = brt.main(_args(tan, *extra, runs=runs))
    return code, *_results(tan)


def _results(tan: Path) -> tuple[dict, str]:
    out = tan.parent / "out"
    return (json.loads((out / "results.json").read_text(encoding="utf-8")),
            (out / "summary.md").read_text(encoding="utf-8"))


def _calls(tan: Path, word: str) -> int:
    lines = (tan.parent / "calls.txt").read_text(encoding="utf-8").splitlines()
    return sum(1 for line in lines if word in json.loads(line) and "--dry-run" not in line)


VISIBLE = {"attempts": [1, 1]}


# ── whole runs ──────────────────────────────────────────────────────────────


def test_all_three_stages_pass(tmp_path, capsys):
    tan = _bench(tmp_path, flash=VISIBLE)
    code, record, text = _run(tan, "--write-flash", "--confirm")
    assert code == 0, record["reasons"]
    assert "Board repeat test: PASS" in text and "only part of the release test" in text
    assert [r["stage"] for r in record["runs"]] == [
        "before", *["connections"] * 3, *["ram"] * 3, *["flash"] * 3, "after"]
    assert "| J-Link | V9.74 (the same before and after) |" in text
    assert f"| Probe firmware | {FIRMWARE} (the same before and after) |" in text
    assert "| SoM type | E1M-AEN803 |" in text and "| tan | 0.9.0-rc4 |" in text
    assert "| flash | 3 of 3 | 0 | 0 |" in text
    assert "`--confirm`" in text and "does not show that one board works with none" in text
    printed = capsys.readouterr().out
    assert "app: 64 bytes at 0x80010000" in printed and "3 times" in printed
    # tan keeps only its newest transcripts, so each run's is copied
    assert all(Path(p).is_file() for r in record["runs"] for p in r["transcripts"])
    assert all(r["transcripts"] for r in record["runs"])


def test_the_flash_stage_needs_its_own_permission(tmp_path, capsys):
    tan = _bench(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        brt.main(_args(tan, "--stage", "flash"))
    assert stopped.value.code == 2 and "--write-flash" in capsys.readouterr().err
    assert not (tan.parent / "calls.txt").exists()
    assert _run(tan)[0] == 0
    assert _calls(tan, "--readback") == 0


def test_one_failure_fails_the_test_but_the_rate_is_still_measured(tmp_path):
    tan = _bench(tmp_path, connections3={"errors": ["probe.jlink-crashed"]}, flash=VISIBLE)
    code, record, text = _run(tan, "--write-flash", runs=4)
    assert code == 1 and "connections: 1 of 4 runs failed" in record["reasons"]
    assert "| connections | 4 of 4 | 1 |" in text and "`probe.jlink-crashed`" in text
    assert "| ram | 4 of 4 | 0 |" in text
    assert _calls(tan, "--readback") == 0  # nothing is written over a connection that fails
    assert "flash: not started, because an earlier run failed" in text


def test_a_stage_ends_at_its_failure_limit(tmp_path):
    tan = _bench(tmp_path, ram={"errors": ["flash.jlink-crashed"]})
    code, record, _ = _run(tan, "--stage", "ram", "--max-failures", "2", runs=9)
    assert code == 1 and len([r for r in record["runs"] if r["stage"] == "ram"]) == 2


@pytest.mark.parametrize("second, result", [
    ({"errors": ["flash.readback-mismatch"], "match": False}, "read-back mismatch"),
    ({"match": False}, "read-back mismatch"),
    ({"fresh": "differs", "verification": "insession-readback"}, "read-back mismatch"),
    ({"verification": "insession-readback", "fresh": "unreachable"}, "failed"),
    ({"errors": ["flash.entry-failed"]}, "failed"),
])
def test_a_bad_flash_ends_the_stage_and_is_not_repeated(tmp_path, second, result):
    tan = _bench(tmp_path, flash=VISIBLE, flash2=second)
    code, record, text = _run(tan, "--stage", "flash", "--write-flash", runs=5)
    assert code == 1 and _calls(tan, "--readback") == 2
    assert [r["result"] for r in record["runs"] if r["stage"] == "flash"] == ["ok", result]
    assert f"| flash 2 | {result}" in text


def test_a_flash_that_cannot_be_read_back_is_not_started(tmp_path):
    tan = _bench(tmp_path)
    fake = tan.parent / "fake.py"
    fake.write_text(FAKE.replace('"plan": {"writes": writes}', '"plan": {}'), encoding="utf-8")
    code, _, text = _run(tan, "--stage", "flash", "--write-flash")
    assert code == 2 and _calls(tan, "flash") == 0
    assert "tan did not say what the flash would write" in text


def test_too_many_hidden_retries_fail(tmp_path):
    tan = _bench(tmp_path, connections2={"infos": ["probe.jlink-retried"]})
    code, record, text = _run(tan, "--stage", "connections")
    assert code == 1 and "| connections | 3 of 3 | 0 | 1 |" in text
    assert any("too many hidden retries: 1 in 5 runs" in r for r in record["reasons"])


def test_a_hidden_retry_in_the_first_check_counts_and_is_shown(tmp_path):
    tan = _bench(tmp_path, connections1={"infos": ["probe.jlink-retried"]})
    code, _, text = _run(tan, "--stage", "connections")
    assert code == 1 and "| before and after | 2 of 2 | 0 | 1 |" in text


def test_retries_that_tan_does_not_report_are_not_visible_and_no_pass(tmp_path):
    tan = _bench(tmp_path)
    code, record, text = _run(tan, "--stage", "flash", "--write-flash")
    assert code == 2 and "| flash | 3 of 3 | 0 | not visible |" in text
    assert "hidden retries are not visible in: flash" in text
    assert [r["retries"] for r in record["runs"] if r["stage"] == "flash"] == [None] * 3


def test_a_changed_firmware_string_fails(tmp_path):
    tan = _bench(tmp_path, connections5={"firmware": "J-Link V13 compiled Oct  1 2026 09:00:00"})
    code, record, text = _run(tan, "--stage", "connections")
    assert code == 1 and "the probe firmware changed during the test" in record["reasons"]
    assert "CHANGED: J-Link V13 compiled Aug 26 2026 13:07:02, J-Link V13 compiled Oct  1" in text


def test_an_unknown_firmware_string_is_no_pass(tmp_path):
    tan = _bench(tmp_path, connections={"firmware": ""})
    code, record, _ = _run(tan, "--stage", "connections")
    assert code == 2
    assert record["reasons"] == ["the probe firmware is not known both before and after the test"]


def test_a_missing_option_is_named_and_is_no_failure_rate(tmp_path):
    tan = _bench(tmp_path, connections={"errors": ["flash.probe-ambiguous"]})
    code, _, text = _run(tan)
    assert code == 2 and _calls(tan, "probe") == 1
    assert "tan needs an option for this bench: --probe-usb-path or --probe-serial" in text


def test_no_board_means_the_test_could_not_run(tmp_path):
    tan = _bench(tmp_path, connections={"errors": ["probe.failed"]})
    code, _, text = _run(tan)
    assert code == 2 and "the first connection failed, so the test did not start" in text


# ── time limits and interruption ────────────────────────────────────────────


def _ended(pid: int) -> bool:
    if os.name == "nt":
        listing = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True,
                                 text=True, timeout=30, check=False).stdout
        return str(pid) not in listing
    return not brt._alive(pid)


def test_a_run_over_its_limit_is_stopped_with_its_children(tmp_path):
    tan = _bench(tmp_path, connections2={"sleep": 60, "child": True})
    started = time.monotonic()
    code, record, text = _run(tan, "--stage", "connections", "--connections-limit", "4")
    assert code == 1 and time.monotonic() - started < 40
    assert [r["result"] for r in record["runs"]] == ["ok", "time limit", "ok", "ok", "ok"]
    assert "connections 1 | time limit: tan passed its time limit and was stopped" in text
    assert _ended(int((tan.parent / "child.pid").read_text()))


def test_a_flash_over_its_limit_is_left_to_finish(tmp_path, capsys):
    tan = _bench(tmp_path, flash=VISIBLE, flash1={"sleep": 3})
    code, record, text = _run(tan, "--stage", "flash", "--write-flash", "--flash-limit", "1")
    (flash,) = [r for r in record["runs"] if r["stage"] == "flash"]
    assert code == 1 and flash["result"] == "state unknown"
    assert flash["exitCode"] == 0  # it was not killed: it ended by itself
    assert "STATE UNKNOWN" in capsys.readouterr().out and "| flash 1 | state unknown" in text
    assert record["runs"][-1]["stage"] == "flash"  # the board is not touched again


def test_a_flash_that_never_ends_is_left_running(tmp_path, monkeypatch):
    monkeypatch.setattr(brt, "FLASH_GRACE_S", 0.5)
    tan = _bench(tmp_path, flash=VISIBLE, flash1={"sleep": 6})
    code, record, _ = _run(tan, "--stage", "flash", "--write-flash", "--flash-limit", "1")
    flash = record["runs"][-1]
    assert code == 1 and flash["result"] == "state unknown" and flash["exitCode"] is None
    end = time.monotonic() + 30  # it still writes its result, because nobody killed it
    while brt.parse_envelope(Path(flash["output"]).read_text(encoding="utf-8")) is None:
        assert time.monotonic() < end
        time.sleep(0.2)


def _start(tan: Path, *extra: str) -> subprocess.Popen:
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {}
    return subprocess.Popen([sys.executable, str(_SCRIPT), *_args(tan, *extra)], **group,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _interrupt(proc: subprocess.Popen) -> None:
    # Windows can send a program in another group only this one; both have the same handler.
    proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)


def _wait_for(path: Path) -> None:
    end = time.monotonic() + 30
    while not path.exists():
        assert time.monotonic() < end, f"{path.name} never appeared"
        time.sleep(0.05)
    time.sleep(0.3)


def test_ctrl_c_waits_for_the_flash_and_writes_an_incomplete_summary(tmp_path):
    tan = _bench(tmp_path, flash=VISIBLE, flash1={"sleep": 3})
    proc = _start(tan, "--stage", "flash", "--write-flash")
    _wait_for(tan.parent / "flash.count")
    for _ in range(3):  # not even a third one stops a flash
        _interrupt(proc)
        time.sleep(0.2)
    output = proc.communicate(timeout=40)[0]
    record, text = _results(tan)
    assert proc.returncode == 2, output
    assert [(r["stage"], r["result"]) for r in record["runs"]] == [("before", "ok"), ("flash", "ok")]
    assert "Board repeat test: INCOMPLETE" in text and "- interrupted by the user" in text
    assert "| flash | 1 of 3 | 0 |" in text and record["complete"] is False


def test_a_second_ctrl_c_stops_a_run_that_writes_nothing(tmp_path):
    tan = _bench(tmp_path, ram1={"sleep": 60})
    proc = _start(tan, "--stage", "ram")
    _wait_for(tan.parent / "ram.count")
    for _ in range(2):
        _interrupt(proc)
        time.sleep(0.5)
    output = proc.communicate(timeout=40)[0]
    record, _ = _results(tan)
    assert proc.returncode == 2, output
    assert record["runs"][-1]["result"] == "stopped by the user"


def test_the_record_is_on_disk_before_each_run(tmp_path, monkeypatch):
    """A power cut during a flash still leaves every earlier run and says a flash was going on."""
    tan = _bench(tmp_path)
    seen, real = [], brt.run_program

    def spy(argv, *args, **kw):
        path = tan.parent / "out" / "results.json"
        if path.exists() and "--dry-run" not in argv:
            now = json.loads(path.read_text(encoding="utf-8"))
            seen.append((len(now["runs"]), now["current"]["stage"], now["current"]["mayWrite"]))
        return real(argv, *args, **kw)

    monkeypatch.setattr(brt, "run_program", spy)
    _run(tan, "--stage", "flash", "--write-flash", runs=2)
    assert seen == [(0, "before", False), (1, "flash", True), (2, "flash", True), (3, "after", False)]


# ── privacy ─────────────────────────────────────────────────────────────────


def test_the_summary_holds_nothing_private(tmp_path, monkeypatch):
    monkeypatch.setenv("JLINK_RUN_PLACE", f"place-{USER}")
    tan = _bench(tmp_path, connections3={"errors": ["probe.failed", f"/home/{USER}"]},
                 ram={"firmware": f"J-Link {USER} {SERIAL}"})
    _, record, text = _run(tan, "--probe-usb-path", USB_PATH, f"--ram-arg=--probe-serial={SERIAL}",
                           "--connections-arg=--jlink", f"--connections-arg=/home/{USER}/JLinkExe")
    for private in (SERIAL, SERIAL.lstrip("0"), USB_PATH, USER, "/home", str(tmp_path), os.sep + "out",
                    os.environ.get("USERNAME") or os.environ.get("USER") or USER):
        assert private not in text, private
    assert "not shown (unexpected text" in text
    assert "`--probe-usb-path`" in text and "`--probe-serial`" in text and "`JLINK_RUN_PLACE`" in text
    assert SERIAL in json.dumps(record) and "Do not publish" in record["note"]


# ── the pure parts ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("stage, data, codes, expected", [
    ("connections", {}, [], 0),
    ("connections", {}, ["probe.jlink-retried"] * 2, 2),
    ("connections", {"connection": {"attempts": [{"attempt": 1}, {"attempt": 1}, {"attempt": 2}]}},
     ["probe.jlink-retried"], 1),
    ("flash", {"connection": {"attempts": [{"attempt": 1}]}}, [], 0),
    ("flash", {"connection": {"attempts": [{}]}}, [], None),
    ("flash", {"entries": [{"jlink": {}}]}, [], None),
    ("ram", {"entries": [{"jlink": {}}]}, [], None),
    ("ram", {"entries": [{"jlink": {"preflightAttempts": 1, "wrapperInUse": True}}]}, [], None),
    # Two failed tries of three, then a pass: two retries. The last failure of three is none.
    ("ram", {"entries": [{"jlink": {"preflightAttempts": 3, "wrapperInUse": False, "failedSessions": [
        {"attempt": 1, "attempts": 3}, {"attempt": 2, "attempts": 3}]}}]}, [], 2),
    ("ram", {"entries": [{"jlink": {"preflightAttempts": 1, "wrapperInUse": False, "failedSessions": [
        {"attempt": n, "attempts": 3} for n in (1, 2, 3)]}}]}, [], 2),
])
def test_hidden_retries_are_read_where_this_tan_reports_them(stage, data, codes, expected):
    envelope = {"exitCode": 0, "data": data, "issues": [{"code": c} for c in codes]}
    assert brt.hidden_retries(stage, envelope, "0.9.0-rc4") == expected
    assert brt.hidden_retries(stage, envelope, "0.9.0-rc4", wrapped=True) is None


@pytest.mark.parametrize("version, visible", [
    ("0.8.0", False), ("0.9.0-rc2", False), ("0.9.0-rc3.dev0", False), ("0.9.0-rc3", True),
    ("0.9.0-rc4", True), ("0.9.0", True), ("0.10.0-rc1", True), ("?", False), (None, False),
])
def test_an_older_tan_does_not_show_the_retries_of_probe(version, visible):
    got = brt.hidden_retries("connections", {"exitCode": 0, "data": {}, "issues": []}, version)
    assert got == (0 if visible else None)


def _release_report(retries: int) -> "brt.Report":
    def run(stage, number):
        return {"stage": stage, "number": number, "result": "ok", "reason": "", "seconds": 1.0,
                "retries": 0, "jlink": ["V10.16"], "firmware": [FIRMWARE], "errorCodes": []}
    runs = [run("before", 1)]
    runs += [run(s, n + 1) for s, count in brt.RELEASE_RUNS.items() for n in range(count)]
    runs.append(run("after", 1))
    runs[5]["retries"] = retries
    return brt.Report(planned=dict(brt.RELEASE_RUNS), runs=runs, finished=True)


def test_one_retry_in_100_runs_is_allowed():
    assert brt.verdict(_release_report(3)) == (0, [])  # 372 runs
    assert "Counts: the full release test." in brt.summary(_release_report(3))
    code, reasons = brt.verdict(_release_report(4))
    assert code == 1 and "4 in 372 runs" in reasons[0]
