# SPDX-License-Identifier: Apache-2.0
"""What `python/scripts/board_repeat_test.py` refuses, when it stops, and what it does not accept as
a good run although tan reports success (tan-cli#1693)."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.scripts.test_board_repeat_test import (  # noqa: F401 -- `_clean` is a fixture
    FLASH, NOT_ON_MACOS, SECTIONS, _args, _bench, _calls, _clean, _elf, _flash_record, _of, _run, _start,
    _wait_for, brt)

pytestmark = NOT_ON_MACOS

NOT_STOPPED = "data/connection/cause"


# ── a J-Link may still be at work ───────────────────────────────────────────


@pytest.mark.parametrize("change, kept", [
    ({"print": "tan died"}, True),
    ({"set": {"exitCode": 1}}, True),  # not the exit code that tan ended with
    ({"set": {"exitCode": None}}, True),
    ({"set": {"command": "probe"}}, True),
    ({"errors": ["flash.failed"], "set": {NOT_STOPPED: "jlink-not-stopped"}}, True),
    ({"notes": [["probe.jlink-not-stopped", "warning"]]}, True),  # beside a success
    ({"errors": ["flash.entry-failed"]}, False),
    ({"set": {"data/entries/0/jlink/reset": "unconfirmed"}}, False),
    ({"set": {"data/entries/0/jlink/dpidr": "0x6BA02477"}}, False),
])
@pytest.mark.parametrize("number", [1, 2])
def test_nothing_is_started_after_a_flash_that_is_not_good(tmp_path, capsys, number, change, kept):
    tan = _bench(tmp_path, **{f"flash{number}": change})
    code, record, text = _run(tan, *FLASH)
    assert code == 1 and len(_calls(tan, "--readback")) == number
    assert len(_calls(tan, "probe")) == 1  # the one before the test, not the one after it
    assert record["runs"][-1]["kind"] == "flash" and record["complete"] is False
    assert _flash_record().exists() == kept
    printed = capsys.readouterr().out
    assert ("Do not stop tan or J-Link" in printed and str(_flash_record()) in printed) == kept
    assert ("a flash may still be writing. Do not stop tan or J-Link" in text) == kept
    assert str(_flash_record()) not in text


@pytest.mark.parametrize("change, kept", [
    ({}, False),  # it was ok, so its J-Link has ended
    ({"errors": ["flash.failed"]}, True),
])
def test_a_flash_that_failed_near_the_limit_of_tan_keeps_its_record(tmp_path, monkeypatch, change, kept):
    monkeypatch.setattr(brt, "FLASH_LATE_S", 0.0)
    code, _, text = _run(_bench(tmp_path, flash2=change), *FLASH)
    assert code == (1 if kept else 3) and _flash_record().exists() == kept
    assert ("a flash may still be writing" in text) == kept


def test_a_flash_limit_above_the_limit_of_tan_is_refused(tmp_path, capsys):
    tan = _bench(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        brt.main(_args(tan, *FLASH, "--flash-limit", "901"))
    assert stopped.value.code == 2 and "--flash-limit can be at most 900" in capsys.readouterr().err
    assert _run(tan, *FLASH, "--flash-limit", "900")[0] == 3


@pytest.mark.parametrize("change", [
    {"errors": ["probe.failed"], "set": {NOT_STOPPED: "jlink-not-stopped"}},
    {"set": {"data/connection/attempts/0/outcome": "jlink-not-stopped"}},
    {"notes": [["probe.jlink-not-stopped", "warning"]]},
])
@pytest.mark.parametrize("stage, runs", [("connections1", 1), ("connections3", 3), ("ram1", 5), ("ram3", 7)])
def test_a_jlink_that_was_not_stopped_ends_the_test_in_every_stage(tmp_path, stage, runs, change):
    code, record, text = _run(_bench(tmp_path, **{stage: change}))
    assert code == 1 and len(record["runs"]) == runs and record["runs"][-1]["result"] == "failed"
    assert "a J-Link may still use the board. Do not stop tan or J-Link" in text


def test_only_one_test_runs_at_a_time(tmp_path):
    tan = _bench(tmp_path, connections1={"sleep": 5})
    first = _start(tan, "--stage", "connections")
    _wait_for(tan.parent / "connections.count")
    before = len((tan.parent / "calls.txt").read_text().splitlines())
    args = _args(tan, "--stage", "connections", "--output", str(tmp_path / "second"))
    assert brt.main(args) == 2
    text = (tmp_path / "second" / "summary.md").read_text(encoding="utf-8")
    assert "another board repeat test is running" in text
    assert len((tan.parent / "calls.txt").read_text().splitlines()) == before
    assert first.wait(timeout=60) == 3
    args[args.index(str(tmp_path / "second"))] = str(tmp_path / "third")
    assert brt.main(args) == 3


def test_the_lock_ends_with_the_script_however_it_ends(tmp_path):
    tan = _bench(tmp_path, connections1={"sleep": 6})
    # In a Windows venv `sys.executable` only starts the real Python, which would survive the kill.
    python = getattr(sys, "_base_executable", None) or sys.executable
    script = brt.REPOSITORY / "python" / "scripts" / "board_repeat_test.py"
    first = subprocess.Popen([python, str(script), *_args(tan, "--stage", "connections")],
                             stdout=subprocess.DEVNULL)
    _wait_for(tan.parent / "connections.count")
    with pytest.raises(brt.CannotRun):
        brt.TestLock().take()
    first.kill()  # tan goes on, and must not hold the lock
    first.wait(timeout=20)
    lock = brt.TestLock()
    lock.take()
    lock.drop()


# ── RAM programs ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sections, refused", [
    (SECTIONS, False),
    ([("text", 0x58000000, 0x40000, False), ("bss", 0x20000000, 0x40000, True)], False),  # just fits
    ([*SECTIONS, ("empty", 0x02000000, 0, False)], False),
    ([*SECTIONS, ("frames", 0x02000000, 4, True)], True),  # zeros in SRAM0
    ([*SECTIONS, ("data", 0x02000000, 4, False)], True),
    ([*SECTIONS, ("data", 0x08000000, 4, False)], True),  # SRAM1
    ([*SECTIONS, ("data", 0x50000000, 4, False)], True),  # the other core's ITCM
    ([*SECTIONS, ("data", 0x80010000, 4, False)], True),  # MRAM
    ([("text", 0x0, 0x40004, False)], True),  # larger than the ITCM
    ([("bss", 0x2003FFFC, 8, True)], True),
])
def test_a_ram_program_outside_the_cores_own_memory_is_never_loaded(tmp_path, sections, refused):
    tan = _bench(tmp_path)
    (tan.parent / "ram-b" / "build" / "zephyr.elf").write_bytes(_elf(sections))
    code, record, text = _run(tan, "--stage", "ram", "--stage", "connections")
    assert code == (2 if refused else 3), record["reasons"]
    if refused:
        assert record["runs"] == [] and "outside the core's own ITCM and DTCM" in text
        assert not _calls(tan, "--ram") and not _calls(tan, "probe")


@pytest.mark.parametrize("change", [
    {"data/entries/0/ram/loadAddress": "0x02000000"},
    {"data/entries/0/ramConsole/address": "0x02000000"},
])
def test_what_tan_says_it_loads_is_checked_too(tmp_path, change):
    code, record, text = _run(_bench(tmp_path, **{"ram-preview": {"set": change}}), "--stage", "ram")
    assert code == 2 and record["runs"] == [] and "outside the core's own" in text


@pytest.mark.parametrize("change", [
    {"data/entries/0/ram": None}, {"data/entries/0/ram/writesMram": True},
    {"data/entries/0/ram/elf": 5}, {"data/entries/0/ramConsole": None},
    {"data/entries/0/ramConsole/selected": "uart"}, {"data/entries/1/status": "ok"},
    {"data/entries/0/status": "failed"}, {"data/entries": []}, {"ok": False},
])
def test_an_incomplete_ram_preview_is_refused(tmp_path, change):
    code, record, text = _run(_bench(tmp_path, **{"ram-preview": {"set": change}}), "--stage", "ram")
    assert code == 2 and record["runs"] == [] and "what it would load into RAM" in text


@pytest.mark.parametrize("damage", [b"", b"\x7fELF", _elf()[:-20], b"\x7fELF\x02\x01" + _elf()[6:]])
def test_an_elf_file_that_cannot_be_read_is_refused(tmp_path, damage):
    tan = _bench(tmp_path)
    (tan.parent / "ram-a" / "build" / "zephyr.elf").write_bytes(damage)
    code, record, text = _run(tan, "--stage", "ram")
    assert code == 2 and record["runs"] == [] and "ELF file of a RAM project cannot be read" in text


@pytest.mark.parametrize("change", ["no module", "no chip", "no sizes", "no SDK"])
def test_without_the_memory_sizes_nothing_is_loaded(tmp_path, change):
    plan = {"ram-preview": {"set": {"sdk": None}}} if change == "no SDK" else {}
    tan = _bench(tmp_path, **plan)
    metadata = tan.parent / "sdk" / "metadata"
    chip = metadata / "socs/alif/ensemble/e8.json"
    if change == "no module":
        (metadata / "e1m_modules/E1M-AEN803.yaml").unlink()
    elif change == "no chip":
        chip.unlink()
    elif change == "no sizes":
        chip.write_text(json.dumps({"variants": [{"order_code": "PART1", "sram_banks_kb": {"SRAM0": 1}}]}))
    code, record, text = _run(tan, "--stage", "ram")
    assert code == 2 and record["runs"] == [] and "own memory is not known" in text


@pytest.mark.parametrize("name", ["zephyr.elf", "zephyr.bin"])
def test_a_ram_program_that_is_built_again_during_the_test_is_not_loaded(tmp_path, monkeypatch, name):
    tan = _bench(tmp_path)
    real = brt.Test.check

    def check(self, when):
        real(self, when)
        (tan.parent / "ram-b" / "build" / name).write_bytes(b"new")

    monkeypatch.setattr(brt.Test, "check", check)
    code, _, text = _run(tan, "--stage", "ram")
    assert code == 2 and not _calls(tan, "--ram") and "changed after it was checked" in text


TEXT = "data/entries/0/ramConsole/text"


def test_the_two_ram_programs_run_in_turn(tmp_path):
    tan = _bench(tmp_path)
    code, _, _ = _run(tan, "--stage", "ram", runs=4)
    calls = _calls(tan, "--ram")
    assert code == 3 and all("--ram-console" in c for c in calls)
    assert [c[1][-1] for c in calls] == ["b", "a", "b", "a", "b"]


@pytest.mark.parametrize("change", [
    {TEXT: "ram-b\n"},  # what the program before this one left there
    {TEXT: "ram-a\nram-b\n"}, {TEXT: ""}, {TEXT: None}, {"data/entries/0/ramConsole": None},
    {"data/entries/0/ramConsole/address": "0x20000000"},
    {"data/entries/0/ramConsole/result": "fail"},
    {"data/entries/0/ram/loaded": False}, {"data/entries/0/ram/binary": "other.bin"},
    {"data/entries/0/ram/loadAddress": "0x02000000"}, {"data/entries/0/ram/loadAddress": None},
])
def test_a_ram_run_without_its_own_text_is_a_failure(tmp_path, change):
    code, record, _ = _run(_bench(tmp_path, ram2={"set": change}), "--stage", "ram")
    assert code == 1 and [r["result"] for r in _of(record, "ram")] == ["failed", "ok", "ok"]


@pytest.mark.parametrize("change", [
    {"errors": ["flash.ram-program-crashed"]},
    # tan could not read the core, so it reports a success (tan-cli#1721).
    {"set": {TEXT: "ram-a\n>>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0\n"}},
])
def test_a_ram_program_that_crashed_is_a_failure(tmp_path, change):
    code, record, _ = _run(_bench(tmp_path, ram2=change), "--stage", "ram")
    runs = _of(record, "ram")
    assert code == 1 and [r["result"] for r in runs] == ["failed", "ok", "ok"]
    assert runs[0]["reason"] == "the program in RAM crashed"


def test_a_fatal_error_beside_the_text_of_the_other_program_can_be_the_other_ones(tmp_path):
    text = "ram-b\n>>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0\nram-a\n"
    code, record, _ = _run(_bench(tmp_path, ram2={"set": {TEXT: text}}), "--stage", "ram")
    assert code == 1
    assert _of(record, "ram")[0]["reason"] == "the text of the program before it is still in RAM"


@pytest.mark.parametrize("change", ["silent", "both names", "other address"])
def test_ram_programs_that_could_prove_nothing_are_refused(tmp_path, change):
    tan = _bench(tmp_path)
    program = tan.parent / "ram-b" / "build" / "zephyr.bin"
    if change == "silent":
        program.write_bytes(b"\0" * 64)
    elif change == "both names":
        program.write_bytes(b"ram-a ram-b")
    else:
        fake = tan.parent / "fake.py"
        fake.write_text(fake.read_text().replace(
            '"0x20000BF0"', '"0x20000BF0" if argv[1].endswith("a") else "0x20000C00"'))
    code, record, _ = _run(tan, "--stage", "ram")
    assert code == 2 and record["runs"] == []
    assert ("same address" if change == "other address" else "own folder") in record["reasons"][0]


# ── success with a problem beside it ────────────────────────────────────────


@pytest.mark.parametrize("stage", ["connections", "ram", "flash"])
@pytest.mark.parametrize("issues", [
    None, {}, "odd", ["odd"], [{}], [{"code": "x.y"}], [{"code": "", "severity": "info"}],
    [{"code": "x.y", "severity": "fatal"}], [{"code": "x.y", "severity": ["info"]}],
    [{"code": "x.y", "severity": "error"}],
    [{"code": "flash.jlink-reset-unconfirmed", "severity": "info"}],
    [{"code": "flash.ram-reset-fallback", "severity": "warning"}],
    [{"code": "flash.reset-fallback", "severity": "warning"}],
    [{"code": "probe.connect-under-reset", "severity": "warning"}],
    [{"code": "flash.ram-console-result-fail", "severity": "warning"}],
])
def test_success_with_such_an_issue_is_a_failure(tmp_path, stage, issues):
    tan = _bench(tmp_path, **{f"{stage}2": {"set": {"issues": issues}}})
    code, record, _ = _run(tan, "--stage", stage, "--write-flash")
    assert code == 1 and [r["result"] for r in record["runs"]].count("failed") == 1


@pytest.mark.parametrize("reset, code", [
    ("pin-reset", 3), ("booted", 3), ("unconfirmed", 1), ("not-reached", 1), (None, 1), (["booted"], 1)])
def test_a_flash_needs_a_confirmed_reset(tmp_path, reset, code):
    plan = {"flash2": {"set": {"data/entries/0/jlink/reset": reset}}}
    assert _run(_bench(tmp_path, **plan), *FLASH)[0] == code


def test_every_warning_is_in_the_summary_with_its_count(tmp_path):
    warnings = [["flash.probe-unverified", "warning"], ["private.jane", "warning"],
                ["flash.ram-debugger-detach-clears-trcena", "info"]]
    code, _, text = _run(_bench(tmp_path, ram={"notes": warnings}), "--stage", "ram")
    assert code == 3
    assert "| Warnings from tan | `flash.probe-unverified` (4 runs), unknown code (4 runs) |" in text
    assert "trcena" not in text and "jane" not in text


# ── setup problems ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("notes, code", [
    ([["flash.confirm-required", "warning"]], 2),
    ([["flash.atoc-replacement-unacknowledged", "warning"]], 1),
    ([["flash.slice-not-built", "info"]], 1),
])
def test_only_a_refusal_by_tan_is_a_setup_problem(tmp_path, notes, code):
    plan = {"flash1": {"errors": ["flash.nothing-flashed"], "notes": notes}}
    got, record, _ = _run(_bench(tmp_path, **plan), *FLASH)
    assert got == code and len(record["runs"]) == 2


@pytest.mark.parametrize("error", ["flash.mram-image-not-mram-linked", "flash.image-cannot-start"])
def test_a_program_that_does_not_fit_the_module_is_a_setup_problem(tmp_path, error):
    code, record, _ = _run(_bench(tmp_path, flash1={"errors": [error]}), *FLASH)
    assert code == 2 and "failed" not in [r["result"] for r in record["runs"]]


def test_the_judging_part_can_be_loaded_alone():
    script = brt.REPOSITORY / "python" / "scripts"
    code = "import board_repeat_judge as j; print(j.judge('ram', 0, None)[0])"
    done = subprocess.run([sys.executable, "-c", code], cwd=script, capture_output=True, text=True,
                          timeout=60, check=True)
    assert done.stdout.strip() == "failed"
