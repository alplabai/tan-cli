# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_repeat_test.py` (tan-cli#1693) against a fake `tan`. No board, no J-Link.

The fake prints the fields that `tan` 0.9.0-rc4 printed when it ran against a stand-in JLinkExe, cut down to
those the script reads, plus what later versions have. Each case changes one of them."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tan.core import flash_backup as backup
from tan.core import jlink_session
from tan.core.sector_pad import Region

#: The script refuses to run on macOS (test_board_repeat_test_source.py checks that).
NOT_ON_MACOS = pytest.mark.skipif(sys.platform == "darwin", reason="the script does not run on macOS")
pytestmark = NOT_ON_MACOS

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

#: `plan.json` holds changes per run: `flash` applies to every flash, `flash2` to the second one
#: (the first is the uncounted one). `set` replaces values in the JSON by their path.
FAKE = r'''
import hashlib, json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, "plan.json")))
argv = sys.argv[1:]
with open(os.path.join(here, "calls.txt"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if argv == ["--version"]:
    print("tan 0.9.0-rc4"); sys.exit(0)
stage = "connections" if argv[0] == "probe" else "ram" if "--ram" in argv else "flash"
preview = "--dry-run" in argv
number = 0
if not preview:
    count_file = os.path.join(here, stage + ".count")
    number = int(open(count_file).read()) + 1 if os.path.exists(count_file) else 1
    open(count_file, "w").write(str(number))
case = {**plan.get(stage, {}), **plan.get(stage + str(number), {})}
if preview:
    case = plan.get("preview" if stage == "flash" else "ram-preview", {})
if case.get("child"):  # a J-Link in a process group of its own, as tan starts it
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    open(os.path.join(here, "child.pid"), "w").write(str(child.pid))
time.sleep(case.get("sleep", 0))
log = os.path.join(here, "jane-private-%s-%d.log" % (stage, number))
if case.get("log", True):
    with open(log, "w") as fh:
        fh.write("SEGGER J-Link Commander %s (Compiled Sep  2 2026 12:35:07)\n" % case.get("jlink", "V9.74"))
        fh.write("Firmware: %s\n" % case.get("firmware", "J-Link V13 compiled Aug 26 2026 13:07:02"))
        fh.write(case.get("sn", "S/N: 600000042\n") + case.get("calls", ""))
if case.get("oldLog"):
    os.utime(log, (1e9, 1e9))
issues = [{"code": c, "severity": "error", "message": "SN 000600000042 at 3-4.2"} for c in case.get("errors", [])]
probe = {"serial": "000600000042", "usbPath": "3-4.2"}
issues += [{"code": c, "severity": s, "message": ""} for c, s in case.get("notes", [])]
names = "other core check,other core halt,halt check,other core check,MRAM write,read-back,other core check"
names = case.get("sessions", {"connections": "identify", "ram": "identify,ram-load,read", "flash": names}[stage])
real = {"MRAM write": "mram-write", "identify": "identify", "ram-load": "ram-load"}
attempts = [{"session": k, "kind": real.get(k, "read"), "attempt": 1, "outcome": "ok", "returncode": 0}
            for k in names.split(",")]
if case.get("retry"):
    attempts.insert(0, {**attempts[0], "outcome": "crashed-before-target", "returncode": -11})
    attempts[1]["attempt"] = 2
data = {"connection": {"cause": None, "transcriptPath": log, "attempts": attempts}}
named = [a[len("--jlink="):] for a in argv if a.startswith("--jlink=")]
program = (named or [case.get("binary", os.path.join(here, "JLinkExe"))])[0]
if stage == "connections":
    data.update(verb="identify", identity={"dpidr": "0x4C013477"}, probe=probe, jlink={"binary": program})
elif stage == "ram":
    elf, binary = (os.path.join(argv[1], "build", "zephyr" + end) for end in (".elf", ".bin"))
    data["entries"] = [
        {"id": "m55_he", "status": "ok", "method": "ram_run", "probe": probe,
         "ram": {"loaded": not preview, "elf": elf, "binary": binary, "writesMram": False,
                 "loadAddress": "0x00000000", "size": os.path.getsize(binary)},
         "ramConsole": {"selected": "ram", "address": "0x20000BF0", "size": 16384, "result": None,
                        "text": "*** Booting ***\n%s\n" % os.path.basename(argv[1])},
         "jlink": {"binary": program, "dpidr": "0x4C013477", "transcriptPath": log}},
        {"id": "m55_hp", "status": "skipped"}]
else:
    writes, regions = [], []
    for name, address in (("app", "0x80010000"), ("atoc", "0x8057F5B0")):
        path = os.path.join(argv[1], "build", name + ".bin")
        size = os.path.getsize(path)
        digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
        writes.append({"name": name, "address": address, "size": size, "path": path})
        regions.append({"address": address, "size": size, "sha256Expected": digest,
                        "sha256Actual": digest, "match": True})
    entry = {"id": "m55_he", "status": "ok", "method": "alif_mram_jlink", "probe": probe,
             "plan": {"writes": writes, "atoc": {"address": "0x8057F5B0", "signedByTan": False}},
             "jlink": {} if preview else {
                 "binary": program, "dpidr": "0x4C013477", "transcriptPath": log,
                 "verification": "readback-verified", "freshReadback": {"state": "verified"},
                 "readback": {"performed": True, "ok": True, "regions": regions}, "reset": "pin-reset",
                 "otherCore": {"state": "held", "tries": 1, "released": True, **case.get("otherCore", {})}}}
    data["entries"] = [entry, {"id": "helper", "status": "skipped"}]
code = 1 if case.get("errors") else 0
envelope = {"command": argv[0], "ok": code == 0, "exitCode": code, "data": data, "issues": issues,
            "sdk": {"root": os.path.join(here, "sdk")}}
for path, value in case.get("set", {}).items():
    *parents, last = [int(k) if k.isdigit() else k for k in path.split("/")]
    target = envelope
    for key in parents:
        target = target[key]
    target[last] = value
print(case.get("print") or json.dumps(envelope))
sys.exit(code)
'''


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    for key in brt.NOTED_ENV:
        monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key in ("XDG_STATE_HOME", "LOCALAPPDATA"):  # the store of tan's flash records
        monkeypatch.setenv(key, str(home))
    names = [n for n in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK") if hasattr(signal, n)]
    before = {n: signal.getsignal(getattr(signal, n)) for n in names}
    yield
    for name, handler in before.items():
        signal.signal(getattr(signal, name), handler)


#: The sections of a RAM program: `(name, address, size, holds only zeros)`.
SECTIONS = (("text", 0x0, 0x2B000, False), ("bss", 0x20000100, 0x78B0, True))


def _elf(sections=SECTIONS) -> bytes:
    """A 32-bit ELF file with nothing but a section table."""
    names = b"\0" + b"".join(s[0].encode() + b"\0" for s in sections) + b".shstrtab\0"
    rows = [bytes(40)]
    for name, address, size, zeros in sections:
        rows.append(struct.pack("<10I", names.index(name.encode()), 8 if zeros else 1, 3, address, 0,
                                size, 0, 0, 4, 0))
    rows.append(struct.pack("<10I", names.index(b".shstrtab"), 3, 0, 0, 52, len(names), 0, 0, 1, 0))
    head = b"\x7fELF\x01\x01\x01" + bytes(9) + struct.pack(
        "<HHIIIIIHHHHHH", 2, 40, 1, 0, 0, 52 + len(names), 0, 52, 0, 0, 40, len(rows), len(rows) - 1)
    return head + names + b"".join(rows)


def _bench(tmp_path: Path, **plan) -> Path:
    """A folder with the fake `tan`, two RAM projects, two flash projects and an alp-sdk."""
    folder = tmp_path / USER
    folder.mkdir()
    modules, chips = folder / "sdk/metadata/e1m_modules", folder / "sdk/metadata/socs/alif/ensemble"
    modules.mkdir(parents=True)
    chips.mkdir(parents=True)
    (modules / "E1M-AEN803.yaml").write_text(
        "silicon: alif:ensemble:e8\nsilicon_variant: PART1   # see e8.json\n", encoding="utf-8")
    (chips / "e8.json").write_text(json.dumps({"variants": [{"order_code": "PART1", "sram_banks_kb": {
        "SRAM0": 4096, "SRAM2_M55_HP_ITCM": 256, "SRAM3_M55_HP_DTCM": 1024,
        "SRAM4_M55_HE_ITCM": 256, "SRAM5_M55_HE_DTCM": 256}}]}), encoding="utf-8")
    for name in ("ram-a", "ram-b"):
        build = folder / name / "build"
        build.mkdir(parents=True)
        (build / "zephyr.elf").write_bytes(_elf())
        (build / "zephyr.bin").write_bytes(b"\0" * 64 + name.encode() + b"\n\0")
    (folder / "JLinkExe").write_bytes(b"\x7fELF")  # J-Link itself, never started
    (folder / "fake.py").write_text(FAKE, encoding="utf-8")
    (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    for name in ("ram-a", "ram-b", "a", "b"):
        build = folder / name / "build"
        build.mkdir(parents=True, exist_ok=True)
        (build / "system-manifest.yaml").write_text("hw_info: {sku: E1M-AEN803}\n", encoding="utf-8")
        (build / "app.bin").write_bytes(name.encode() * 64)
        (build / "atoc.bin").write_bytes(name.encode() * 32)
    if os.name == "nt":
        tan = folder / "tan.cmd"
        tan.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\n', encoding="utf-8")
    else:
        tan = folder / "tan"
        tan.write_text(f'#!/bin/sh\n"{sys.executable}" "{folder}/fake.py" "$@"\n', encoding="utf-8")
        tan.chmod(tan.stat().st_mode | stat.S_IXUSR)
    return tan


def _args(tan: Path, *extra: str, runs: int = 3) -> list[str]:
    here = tan.parent
    return ["--tan", str(tan), "--output", str(here / "out"), "--connections", str(runs),
            "--ram", str(runs), "--flash", str(runs), "--ram-project", str(here / "ram-a"),
            "--ram-project", str(here / "ram-b"),
            "--flash-project", str(here / "a"), "--flash-project", str(here / "b"), *extra]


def _run(tan: Path, *extra: str, runs: int = 3) -> tuple[int, dict, str]:
    code = brt.main(_args(tan, *extra, runs=runs))
    return code, *_results(tan)


FLASH = ("--stage", "flash", "--write-flash")


def _results(tan: Path) -> tuple[dict, str]:
    out = tan.parent / "out"
    return (json.loads((out / "results.json").read_text(encoding="utf-8")),
            (out / "summary.md").read_text(encoding="utf-8"))


def _calls(tan: Path, word: str) -> list[list[str]]:
    lines = (tan.parent / "calls.txt").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines
            if word in json.loads(line) and "--dry-run" not in line]


def _of(record: dict, stage: str) -> list[dict]:
    return [r for r in record["runs"] if r["stage"] == stage]


# ── whole tests ─────────────────────────────────────────────────────────────


def test_the_full_release_test_passes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(brt, "RELEASE_RUNS", {"connections": 3, "ram": 3, "flash": 3})
    tan = _bench(tmp_path)
    code, record, text = _run(tan, "--write-flash", "--confirm")
    assert code == 0, record["reasons"]
    assert ["--ram" in c for c in _calls(tan, "--confirm")] == [True] * 4  # no flash (tan-cli#1712)
    assert "## Board repeat test: PASS\n" in text
    assert [r["stage"] for r in record["runs"]] == [
        "before", *["connections"] * 3, "ram-warm-up", *["ram"] * 3, "warm-up", *["flash"] * 3, "after"]
    assert "| J-Link | V9.74 (the same in every run) |" in text
    assert f"| Probe firmware | {FIRMWARE} (the same in every run) |" in text
    assert "| Probe | the same serial number and the same USB path in every run |" in text
    assert "| Warnings from tan | none |" in text and "| not counted: first and last | 4 of 4 |" in text
    assert "| SoM type | E1M-AEN803 |" in text and "| tan | 0.9.0-rc4 |" in text
    assert "| flash | 3 of 3 | 0 | 0 |" in text
    assert "option passed to tan was `--confirm`," in text and "changed with: `--tan`.\n" in text
    printed = capsys.readouterr().out
    assert "FLASH MEMORY 4 times" in printed and "app: 64 bytes at 0x80010000" in printed
    # tan keeps only its newest transcripts, so each run's is copied
    assert all(r["transcripts"] and Path(r["transcripts"][0]).is_file() for r in record["runs"])


def test_a_partial_run_exits_3_and_says_so(tmp_path):
    code, record, text = _run(_bench(tmp_path), "--write-flash")
    assert code == 3 and record["reasons"] == [] and record["exitCode"] == 3
    assert "## Board repeat test: PARTIAL, not a release test\n" in text and "PASS" not in text
    assert "| ram | 3 of 3, the release test needs 50 |" in text


def test_the_flash_stage_needs_its_own_permission(tmp_path, capsys):
    tan = _bench(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        brt.main(_args(tan, "--stage", "flash"))
    assert stopped.value.code == 2 and "--write-flash" in capsys.readouterr().err
    assert not (tan.parent / "calls.txt").exists()
    assert _run(tan)[0] == 3
    assert not _calls(tan, "--readback")


def test_one_failure_fails_the_test_but_the_rate_is_still_measured(tmp_path):
    tan = _bench(tmp_path, connections3={"errors": ["probe.jlink-crashed"]})
    code, record, text = _run(tan, "--write-flash", runs=4)
    assert code == 1 and "connections: 1 of 4 runs failed" in record["reasons"]
    assert "| connections | 4 of 4, the release test needs 300 | 1 |" in text
    assert "`probe.jlink-crashed`" in text and len(_of(record, "ram")) == 4
    assert not _calls(tan, "--readback")  # nothing is written over a connection that fails
    assert "flash: not started, because an earlier run failed" in text
    assert "FAIL (PARTIAL, not a release test)" in text


def test_a_stage_ends_after_ten_failures(tmp_path):
    tan = _bench(tmp_path, ram={"errors": ["flash.jlink-crashed"]})
    code, record, _ = _run(tan, "--stage", "ram", runs=12)
    assert code == 1 and len(_of(record, "ram-warm-up") + _of(record, "ram")) == 10


# ── a flash counts only with proof ──────────────────────────────────────────


def test_two_images_alternate_after_an_uncounted_flash(tmp_path):
    tan = _bench(tmp_path)
    code, record, text = _run(tan, *FLASH, runs=4)
    assert code == 3, record["reasons"]
    assert [Path(c[1]).name for c in _calls(tan, "--readback")] == ["b", "a", "b", "a", "b"]
    assert len(_of(record, "warm-up")) == 1 and "| flash | 4 of 4" in text
    held = [r["held"]["0x80010000"] for r in _of(record, "warm-up") + _of(record, "flash")]
    assert all(one != two for one, two in zip(held, held[1:]))


@pytest.mark.parametrize("change", ["same data", "same boot list", "other address", "one project"])
def test_unsuitable_flash_projects_are_refused_before_the_board_is_touched(tmp_path, change, capsys):
    tan = _bench(tmp_path)
    here = tan.parent
    if change == "same data":
        shutil.copytree(here / "a", here / "b", dirs_exist_ok=True)
    elif change == "same boot list":
        shutil.copy(here / "a" / "build" / "atoc.bin", here / "b" / "build" / "atoc.bin")
    elif change == "other address":
        fake = here / "fake.py"
        fake.write_text(FAKE.replace('"0x80010000")', '"0x8001%s000" % "ab".find(argv[1][-1]))'),
                        encoding="utf-8")
    else:
        with pytest.raises(SystemExit) as stopped:
            args = _args(tan, *FLASH)
            brt.main(args[:args.index("--flash-project")] + ["--flash-project", str(here / "a"), *FLASH])
        assert stopped.value.code == 2 and "--flash-project twice" in capsys.readouterr().err
        return
    code, record, text = _run(tan, *FLASH)
    assert code == 2 and record["runs"] == [] and "the two flash projects" in text


@pytest.mark.parametrize("change", [
    {"data/entries/0/plan": {}},
    {"data/entries/0/plan/writes/0/size": None},
    {"data/entries/0/plan/writes/0/size": 0},
    {"data/entries/0/plan/writes/0/path": "gone.bin"},
    {"data/entries/0/status": "planned"},
    {"data/entries": ["odd"]},
    {"issues": [{"code": "flash.preview-sign-skipped", "severity": "info"}]},
])
def test_an_incomplete_preview_is_refused(tmp_path, change):
    tan = _bench(tmp_path, preview={"set": change})
    code, record, text = _run(tan, *FLASH)
    assert code == 2 and record["runs"] == []
    assert "tan did not say completely what the flash would write" in text


JL = "data/entries/0/jlink"
REGION = f"{JL}/readback/regions/0"
OTHER = "0" * 64


@pytest.mark.parametrize("second, result, reason", [
    ({"errors": ["flash.readback-mismatch"]}, "read-back mismatch", "does not hold"),
    ({"set": {f"{REGION}/match": False}}, "read-back mismatch", "does not hold"),
    # tan says that it matches, but the two hashes differ
    ({"set": {f"{REGION}/sha256Actual": OTHER}}, "read-back mismatch", "does not hold"),
    ({"set": {f"{JL}/freshReadback": {"state": "differs"}}}, "read-back mismatch", "second read-back"),
    # both hashes agree, but they are not the image's
    ({"set": {f"{REGION}/sha256Actual": OTHER, f"{REGION}/sha256Expected": OTHER}}, "failed",
     "an image file changed"),
    ({"set": {f"{REGION}/sha256Actual": None}}, "failed", "read-back is incomplete"),
    ({"set": {f"{REGION}/size": 0}}, "failed", "read-back is incomplete"),
    ({"set": {f"{REGION}/size": 63}}, "failed", "read-back is incomplete"),
    ({"set": {f"{REGION}/size": True}}, "failed", "read-back is incomplete"),
    ({"set": {f"{JL}/readback/regions": []}}, "failed", "not read back completely"),
    ({"set": {REGION: "odd"}}, "failed", "not read back completely"),
    ({"set": {f"{JL}/freshReadback": {"state": "unreachable"}}}, "failed", "new session"),
    ({"set": {f"{JL}/verification": "insession-readback"}}, "failed", "new session"),
    # not what the preview named
    ({"set": {"data/entries/0/plan/writes/1/address": "0x80570000"}}, "failed", "its preview named"),
    ({"set": {"data/entries/0/plan/writes/1/size": 31}}, "failed", "its preview named"),
    ({"set": {"data/entries/0/status": "skipped"}}, "failed", "tan reported success but no chip ID"),
    ({"set": {"data/entries/1/status": "ok"}}, "failed", ""),
    ({"errors": ["flash.entry-failed"]}, "failed", "tan reported an error"),
])
def test_a_bad_flash_ends_the_stage_and_is_not_repeated(tmp_path, second, result, reason):
    tan = _bench(tmp_path, flash2=second)
    code, record, text = _run(tan, *FLASH)
    assert code == 1 and len(_calls(tan, "--readback")) == 2
    assert [r["result"] for r in _of(record, "flash")] == [result]
    assert f"| flash 1 | {result}: " in text and reason in _of(record, "flash")[0]["reason"]



def test_a_part_that_the_preview_named_must_not_be_skipped(tmp_path):
    """The other part is fine, so nothing but the skipped one can fail this."""
    tan = _bench(tmp_path)
    (tan.parent / "fake.py").write_text(FAKE.replace(
        '{"id": "helper", "status": "skipped"}',
        '{"id": "helper", "status": "skipped"} if number == 2 else {**entry, "id": "helper", "plan": '
        '{"writes": [{**writes[0], "address": "0x80300000"}]}, "jlink": {**entry["jlink"], "readback": '
        '{"ok": True, "regions": [{**regions[0], "address": "0x80300000"}]}}}'), encoding="utf-8")
    code, record, _ = _run(tan, *FLASH)
    assert _of(record, "warm-up")[0]["result"] == "ok"
    (flash,) = _of(record, "flash")
    assert code == 1 and flash["reason"] == "tan did not flash the parts that its preview named"


def _flash_case(tmp_path: Path) -> tuple[dict, "brt.Image", dict]:
    path = tmp_path / "app.bin"
    path.write_bytes(b"x" * 8)
    digest = hashlib.sha256(b"x" * 8).hexdigest()
    entry = {
        "id": "m55_he", "status": "ok", "plan": {"writes": [{"address": "0x80010000", "size": 8, "path": str(path)}]},
        "jlink": {"dpidr": "0x4C013477", "otherCore": {"state": "held", "tries": 1, "released": True},
                  "verification": "readback-verified", "freshReadback": {"state": "verified"},
                  "reset": "pin-reset", "readback": {"ok": True, "regions": [{"address": "0x80010000", "size": 8,
                      "sha256Expected": digest, "sha256Actual": digest, "match": True}]}}}
    envelope = {"command": "flash", "ok": True, "exitCode": 0, "issues": [], "data": {"entries": [entry]}}
    envelope["data"]["connection"] = {"attempts": [{"session": f"other core {n}", "outcome": "ok", "returncode": 0,
        "kind": "mram-write" if n == "write" else "read"} for n in ("halt", "check", "write", "check")]}
    image = brt.read_image("p", envelope)
    assert image is not None
    return envelope, image, {0x80010000: digest}


def test_a_flash_that_changes_nothing_proves_nothing(tmp_path):
    envelope, image, held = _flash_case(tmp_path)
    assert brt.judge("flash", 0, envelope, image, {}) == ("ok", "", held)
    result, reason, _ = brt.judge("flash", 0, envelope, image, held)
    assert result == "failed" and "changed nothing" in reason


@pytest.mark.parametrize("code, result, reason", [
    ("flash.program-crashed", "failed", "the program crashed after the flash"),
    ("flash.sector-size-unmeasured", "ok", "")])
def test_a_crash_after_a_good_flash_fails_the_run(tmp_path, code, result, reason):
    """The programs of this test are known to be good."""
    envelope, image, _held = _flash_case(tmp_path)
    envelope["issues"] = [{"code": code, "severity": "warning", "message": "m"}]
    assert brt.judge("flash", 0, envelope, image, {})[:2] == (result, reason)


def test_a_missing_image_file_is_accepted_only_for_the_boot_list_that_tan_signs(tmp_path):
    envelope, image, held = _flash_case(tmp_path)
    (tmp_path / "app.bin").unlink()
    result, reason, _ = brt.judge("flash", 0, envelope, image, {})
    assert result == "failed" and "image file is gone" in reason
    plan = envelope["data"]["entries"][0]["plan"]
    plan["atoc"] = {"address": "0x80010000", "signedByTan": True}
    assert brt.judge("flash", 0, envelope, image, {})[0] == "ok"
    assert brt.judge("flash", 0, envelope, image, held)[0] == "failed"  # it must differ all the same


# ── retries, board, transcripts ─────────────────────────────────────────────


RETRY = {"retry": True}


@pytest.mark.parametrize("plan, code, reason", [
    ({f"connections{n}": RETRY for n in (1, 2, 3)}, 3, None),
    ({f"connections{n}": RETRY for n in (1, 2, 3, 4)}, 1, "too many hidden retries: 4"),
    ({"ram1": RETRY}, 3, None),
    ({"ram1": RETRY, "ram2": RETRY}, 1, "hidden retries in the ram runs: 2"),
    ({"flash1": RETRY}, 1, "hidden retries in the flash runs: 1"),
])
def test_the_limits_for_hidden_retries(tmp_path, plan, code, reason):
    got, record, _ = _run(_bench(tmp_path, **plan), "--write-flash")
    assert got == code and (reason is None or any(reason in r for r in record["reasons"]))


@pytest.mark.parametrize("stage", ["connections", "ram", "flash"])
def test_a_stage_without_the_list_of_attempts_is_no_pass(tmp_path, stage):
    tan = _bench(tmp_path, **{stage: {"set": {"data/connection": None}}})
    code, record, text = _run(tan, "--stage", stage, "--write-flash")
    assert code == 2 and f"hidden retries are not known in: {stage}" in record["reasons"]
    assert f"| {stage} | 3 of 3" in text and "| not known |" in text


def _call(starts: str = "TAN_JLINK_STARTS=1\n", banners: int = 1) -> str:
    """One J-Link call as tan saves it in a transcript."""
    return ("## dpidr script (exactly as sent)\nexit\n\n## stdout\n"
            + "SEGGER J-Link Commander V9.74 (Compiled x)\n" * banners + f"\n## stderr\n{starts}\n")


def _wrapper(tmp_path: Path) -> str:
    path = tmp_path / "farm" / "JLinkExe"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("change, code, retries", [
    ({"calls": _call()}, 3, 0),
    ({"calls": _call("TAN_JLINK_STARTS=2\n", 2)}, 3, 1),
    ({"calls": _call("TAN_JLINK_STARTS=2\n", 2), "retry": True}, 2, None),  # two sessions, one saved
    ({"calls": _call() + _call("TAN_JLINK_STARTS=2\n"), "retry": True}, 3, 2),
    ({"calls": _call("TAN_JLINK_STARTS=2\n"), "notes": [["probe.jlink-retried", "info"]]}, 3, 1),
    ({"calls": _call("TAN_JLINK_STARTS=5\n")}, 1, 4),
    ({"calls": _call("")}, 2, None),
    ({}, 2, None),
])
def test_repeats_by_a_wrapper(tmp_path, change, code, retries):
    good = {"calls": _call(), "binary": _wrapper(tmp_path)}
    tan = _bench(tmp_path, connections=good, connections2={**good, "calls": "", **change})
    got, record, _ = _run(tan, "--stage", "connections")
    assert got == code and _of(record, "connections")[0]["retries"] == retries
    unknown = "hidden retries are not known in: connections" in record["reasons"]
    assert unknown == (retries is None)


@pytest.mark.parametrize("option", [True, False], ids=["--jlink", "PATH"])
@pytest.mark.parametrize("stage", ["connections", "ram", "flash"])
def test_a_wrapper_that_never_prints_its_line_is_no_pass(tmp_path, stage, option):
    """Three starts in one call and no line."""
    wrapper, case = _wrapper(tmp_path), {"calls": _call("", 3)}
    tan = _bench(tmp_path, **{stage: case if option else {**case, "binary": wrapper}})
    extra = [f"--{stage}-arg=--jlink={wrapper}"] if option else []
    code, record, _ = _run(tan, "--stage", stage, "--write-flash", *extra)
    assert code == 2 and {r["retries"] for r in _of(record, stage)} == {None}


def test_a_setting_that_names_jlink_itself_asks_for_no_line(tmp_path, monkeypatch):
    tan = _bench(tmp_path)
    for name in ("TAN_JLINK", "TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE", "JLINK_RUN_MAX_ATTEMPTS"):
        monkeypatch.setenv(name, str(tan.parent / "JLinkExe"))
    code, record, _ = _run(tan, "--stage", "connections")
    assert code == 3 and {r["retries"] for r in record["runs"]} == {0}


def test_the_line_counts_also_from_a_native_program(tmp_path):
    plan = {"connections": {"calls": _call("TAN_JLINK_STARTS=3\n")}}
    code, record, _ = _run(_bench(tmp_path, **plan), "--stage", "connections")
    assert code == 1 and {r["retries"] for r in record["runs"]} == {2}


def test_the_limits_of_the_script_are_longer_than_those_of_tan(tmp_path):
    whole, one, kind = jlink_session.command_limit_s, jlink_session.time_limit_s, jlink_session.Kind
    assert brt.LIMITS["connections"] >= whole(one(kind.IDENTIFY)) + 60
    # tan starts a RAM load also shortly before the end of the command, and then lets it finish
    assert brt.LIMITS["ram"] >= whole(one(kind.RAM_LOAD)) + one(kind.RAM_LOAD) + 60
    assert brt.TAN_FLASH_LIMIT_S == one(kind.MRAM_WRITE)
    _, _, text = _run(_bench(tmp_path), "--stage", "connections", "--connections-limit", "30")
    assert "`--connections-limit` 30 s (shorter than tan's own limit," in text


@pytest.mark.parametrize("change", [
    {"log": False}, {"oldLog": True}, {"firmware": ""}, {"jlink": "?"},
    {"set": {"data/connection/transcriptPath": None}},
])
def test_a_run_without_a_usable_transcript_is_no_pass(tmp_path, change):
    code, record, text = _run(_bench(tmp_path, connections3=change), "--stage", "connections")
    assert code == 2 and "not known in 1 of 5 runs" in " ".join(record["reasons"])
    assert "INCOMPLETE" in text


def test_a_changed_firmware_string_fails(tmp_path):
    tan = _bench(tmp_path, connections5={"firmware": "J-Link V13 compiled Oct  1 2026 09:00:00"})
    code, record, text = _run(tan, "--stage", "connections")
    assert code == 1 and "the probe firmware changed during the test" in record["reasons"]
    assert "CHANGED: J-Link V13 compiled Aug 26 2026 13:07:02, J-Link V13 compiled Oct  1" in text


@pytest.mark.parametrize("stage", ["connections", "ram", "flash"])
def test_the_result_of_another_command_is_a_failure(tmp_path, stage):
    other = "flash" if stage == "connections" else "probe"
    code, record, _ = _run(_bench(tmp_path, **{f"{stage}2": {"set": {"command": other}}}),
                           "--stage", stage, "--write-flash")
    assert code == 1
    assert "the JSON result belongs to another command" in [r["reason"] for r in record["runs"]]


# ── odd input ───────────────────────────────────────────────────────────────


def test_a_number_as_a_path_does_not_close_an_open_file_of_the_script(tmp_path):
    with (tmp_path / "x").open("w") as handle:
        assert brt.file_sha256(handle.fileno()) is None
        os.fstat(handle.fileno())


@pytest.mark.parametrize("text", ["[" * 100000, "[]", "null", "{}", "not JSON", '{"exitCode": 0}'])
def test_unreadable_output_is_a_failure(tmp_path, text):
    code, record, _ = _run(_bench(tmp_path, connections2={"print": text}), "--stage", "connections")
    assert code == 1 and [r["result"] for r in record["runs"]] == ["ok", "failed", "ok", "ok", "ok"]


def test_an_unexpected_error_still_leaves_a_record_and_a_summary(tmp_path, monkeypatch):
    real, calls = brt.judge, []

    def broken(*args):
        calls.append(1)
        if len(calls) == 3:
            raise TypeError(f"private {USER}")
        return real(*args)

    monkeypatch.setattr(brt, "judge", broken)
    code, record, text = _run(_bench(tmp_path), "--stage", "connections")
    assert code == 2 and len(record["runs"]) == 2 and "INCOMPLETE" in text
    assert "an unexpected error ended the test (TypeError)" in text and USER not in text
    assert "private" in record["details"][0]


# ── the first connection ────────────────────────────────────────────────────


@pytest.mark.parametrize("change, code", [
    ({"errors": ["flash.probe-ambiguous"]}, 2),
    ({"errors": ["flash.probe-not-found"]}, 2),
    ({"errors": ["probe.failed"], "set": {"data/connection": {"cause": "no-probe"}}}, 2),
    ({"errors": ["probe.failed"], "set": {"data/connection": {"cause": "several-probes"}}}, 2),
    ({"errors": ["probe.jlink-crashed"]}, 1),
    ({"errors": ["probe.failed"], "set": {"data/connection": {"cause": "jlink-crashed"}}}, 1),
    ({"set": {"data/identity/dpidr": None}}, 1),
    ({"sleep": 60}, 1),
])
def test_a_failed_first_connection(tmp_path, change, code):
    tan = _bench(tmp_path, connections=change)
    got, record, text = _run(tan, "--connections-limit", "3")
    assert got == code and len(_calls(tan, "probe")) == 1 and not _calls(tan, "--ram")
    if code == 1:
        assert "first connection: 1 of 1 runs failed" in record["reasons"]


def test_a_missing_option_is_named(tmp_path):
    tan = _bench(tmp_path, ram={"errors": ["flash.confirm-required"]})
    code, _, text = _run(tan)
    assert code == 2 and len(_calls(tan, "--ram")) == 1
    assert "tan needs an option for this bench: --confirm" in text


# ── time limits and interruption ────────────────────────────────────────────


def _runs(pid: str) -> bool:
    if os.name != "nt":
        return (brt._stat(pid) or ["X"])[0] not in ("Z", "X")
    listing = subprocess.run(["tasklist", "/NH", "/FO", "CSV", "/FI", f"PID eq {pid}"], check=True,
                             capture_output=True, text=True, timeout=60).stdout
    return f'"{pid}"' in listing


def test_a_run_over_its_limit_is_stopped_with_its_children(tmp_path):
    tan = _bench(tmp_path, connections2={"sleep": 60, "child": True})
    started = time.monotonic()
    code, record, text = _run(tan, "--stage", "connections", "--connections-limit", "4")
    assert code == 1 and time.monotonic() - started < 40
    assert [r["result"] for r in record["runs"]] == ["ok", "time limit", "ok", "ok", "ok"]
    assert "connections 1 | time limit: tan passed its time limit and was stopped" in text
    assert not _runs((tan.parent / "child.pid").read_text())


def test_a_flash_over_its_limit_is_left_to_finish(tmp_path, capsys):
    tan = _bench(tmp_path, flash2={"sleep": 3})
    code, record, text = _run(tan, *FLASH, "--flash-limit", "1.5")
    (flash,) = _of(record, "flash")
    assert code == 1 and flash["result"] == "state unknown"
    assert flash["exitCode"] == 0  # it was not killed: it ended by itself
    assert "STATE UNKNOWN" in capsys.readouterr().out and "| flash 1 | state unknown" in text
    assert record["runs"][-1]["stage"] == "flash"  # the board is not touched again
    assert "| Changed limits | `--flash-limit` 1.5 s |" in text
    assert _flash_record().exists()  # tan ended, but a J-Link behind a wrapper may still write


def _flash_record() -> Path:
    return Path.home() / ".cache" / "tan" / "board-repeat-test-flash.json"


def test_a_flash_left_running_blocks_the_next_test_until_the_user_has_looked(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(brt, "FLASH_GRACE_S", 0.5)
    tan = _bench(tmp_path, flash2={"sleep": 8})
    code, record, _ = _run(tan, *FLASH, "--flash-limit", "1.5")
    flash, pid = record["runs"][-1], json.loads(_flash_record().read_text())["pid"]
    assert code == 1 and flash["result"] == "state unknown" and flash["exitCode"] is None
    assert record["current"]["pid"] == pid and "pid" not in json.dumps(record["runs"]).lower()
    before = len((tan.parent / "calls.txt").read_text().splitlines())
    second, third, fourth = (_args(tan, "--stage", "connections", "--output", str(tmp_path / name))
                             for name in ("second", "third", "fourth"))
    assert brt.main(second) == 2
    text = (tmp_path / "second" / "summary.md").read_text(encoding="utf-8")
    assert "a flash from an earlier test may still be running" in text
    end = time.monotonic() + 40
    while _runs(pid):
        assert time.monotonic() < end
        time.sleep(0.2)
    assert brt.parse_envelope(Path(flash["output"]).read_text(encoding="utf-8"))  # nobody killed it
    capsys.readouterr()
    assert brt.main(third) == 2  # tan is gone, but its J-Link may not be
    printed = capsys.readouterr().out
    assert "A flash may still be writing. Do not stop tan" in printed and str(_flash_record()) in printed
    assert len((tan.parent / "calls.txt").read_text().splitlines()) == before  # tan did not start
    _flash_record().unlink()
    assert brt.main(fourth) == 3


def test_the_process_number_of_a_flash_is_on_disk_while_it_runs(tmp_path):
    tan = _bench(tmp_path, flash1={"sleep": 4})
    proc = _start(tan, *FLASH)
    _wait_for(tan.parent / "flash.count")
    noted = json.loads(_flash_record().read_text())
    current = json.loads((tan.parent / "out" / "results.json").read_text())["current"]
    assert current["pid"] == noted["pid"] and current["mayWrite"] is True and _runs(noted["pid"])
    assert proc.wait(timeout=60) == 3 and not _flash_record().exists()


@pytest.mark.parametrize("content", ['{"pid": 1}', "{}", "", "["])
def test_the_record_of_an_old_flash_is_never_removed_by_itself(tmp_path, content):
    _flash_record().parent.mkdir(parents=True)
    _flash_record().write_text(content)
    code, _, _ = _run(_bench(tmp_path), "--stage", "connections")
    assert code == 2 and _flash_record().read_text() == content


@pytest.mark.skipif(os.name != "nt", reason="Windows consoles")
def test_tan_does_not_share_the_console_window(tmp_path):
    """Closing a console window ends every program attached to it. The middle program below gets
    a console of its own, because the one that runs pytest may have none to share."""
    child = tmp_path / "child.py"
    child.write_text(
        "import ctypes, json\nids = (ctypes.c_ulong * 64)()\n"
        "n = ctypes.windll.kernel32.GetConsoleProcessList(ids, 64)\nprint(json.dumps(list(ids[:n])))\n")
    middle = tmp_path / "middle.py"
    middle.write_text(f"""import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("brt", {str(_SCRIPT)!r})
brt = importlib.util.module_from_spec(spec); sys.modules["brt"] = brt; spec.loader.exec_module(brt)
here = Path({str(tmp_path)!r})
brt.run_program([sys.executable, str(here / "child.py")], here / "out", here / "err", 30, brt.StopRequests())
(here / "middle.pid").write_text(str(os.getpid()))
""")
    hidden = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    subprocess.run([sys.executable, str(middle)], check=True, timeout=60, startupinfo=hidden,
                   creationflags=subprocess.CREATE_NEW_CONSOLE)
    attached = json.loads((tmp_path / "out").read_text())
    assert int((tmp_path / "middle.pid").read_text()) not in attached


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
    tan = _bench(tmp_path, flash1={"sleep": 3})
    proc = _start(tan, *FLASH)
    _wait_for(tan.parent / "flash.count")
    for _ in range(3):  # not even a third one stops a flash
        _interrupt(proc)
        time.sleep(0.2)
    output = proc.communicate(timeout=40)[0]
    record, text = _results(tan)
    assert proc.returncode == 2, output
    assert [(r["stage"], r["result"]) for r in record["runs"]] == [("before", "ok"), ("warm-up", "ok")]
    assert "INCOMPLETE" in text and "- interrupted by the user" in text
    assert "| flash | 0 of 3" in text and record["complete"] is False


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


# ── the summary ─────────────────────────────────────────────────────────────


def test_the_summary_holds_nothing_private(tmp_path, monkeypatch):
    monkeypatch.setenv("JLINK_RUN_PLACE", f"place-{USER}")
    tan = _bench(tmp_path, connections3={"errors": ["probe.failed", f"/home/{USER}", f"probe.{USER}"]},
                 ram={"firmware": f"J-Link {USER} {SERIAL}"})
    _, record, text = _run(tan, "--probe-usb-path", USB_PATH, f"--ram-arg=--probe-serial={SERIAL}",
                           "--connections-arg=--jlink", f"--connections-arg=/home/{USER}/JLinkExe")
    for private in (SERIAL, SERIAL.lstrip("0"), USB_PATH, USER, "/home", str(tmp_path), os.sep + "out",
                    os.environ.get("USERNAME") or os.environ.get("USER") or USER):
        assert private not in text, private
    assert "not shown (unexpected text" in text
    assert "| `probe.failed`, unknown code |" in text
    assert "`--probe-usb-path`" in text and "`--probe-serial`" in text and "`JLINK_RUN_PLACE`" in text
    assert "`--jlink`" in text and "other arguments: 2" in text
    assert USER in json.dumps(record) and "Do not publish" in record["note"]


def test_the_commit_of_a_released_file_is_not_known(tmp_path):
    _, _, text = _run(_bench(tmp_path), "--stage", "connections")
    assert "| Tested tan | commit not known: this tan is not a source install" in text


@pytest.mark.parametrize("gone", ["--som=E1M-AEN803", "--max-failures=3"])
def test_the_removed_options(tmp_path, gone):
    with pytest.raises(SystemExit) as stopped:
        brt.main(_args(_bench(tmp_path), gone))
    assert stopped.value.code == 2


@pytest.mark.parametrize("stage", ["ram", "flash"])
@pytest.mark.parametrize("serial,stops", [(SERIAL, True), (None, True), ("000999000777", False)])
def test_an_open_flash_stops_the_stage_before_its_first_run(tmp_path, stage, serial, stops):
    """tan-cli#1731. In the flash stage tan asks only at a sector that has lost data, and that can be in the
    second project: after a write."""
    made = backup.save_record(
        backup.default_store(os.environ), "m55_he", [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
        {0x80300000: b"\x33" * 0x4000}, probe_serial=serial)
    backup.set_jlink_may_run(made, False)
    tan = _bench(tmp_path)
    code, record, text = _run(tan, *(FLASH if stage == "flash" else ("--stage", "ram")))
    runs = [r for r in record["runs"] if r["kind"] == stage]
    assert bool(runs) is not stops
    if stops:
        assert code == 2 and f"so tan can stop the {stage} stage with a question" in text
        assert made.path.name not in text and "flash-backups" not in text  # no part of a local path
        assert str(made.path) in "\n".join(record["details"])
    else:
        assert code == 3
