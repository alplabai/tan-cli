# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1721: `tan flash --ram --ram-console` with a program that crashed. No hardware:
`FakeJlink` answers. `tests/core/test_ram_fault.py` has the pure half, which also runs on Windows."""
from __future__ import annotations

import os

import pytest

from tan.commands import jlink_runner
from tan.commands.jlink_process import Spawned
from tests.commands.test_flash_ram import FakeJlink, _codes, _run, _setup
from tests.core.ram_fault_answers import NO_ANSWER, THREAD, USAGE_FAULT, answers

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CODE = "flash.ram-program-crashed"
CRASHED = ("ram_run[m55_he]: The program was loaded and started, but then it crashed: the core "
           "stays in the exception UsageFault{}. Correct the program (`tan faultdecode --cfsr "
           "0x00100000 --hfsr 0x00000000` explains the fault registers, which can also hold an "
           "older fault), then run `tan reset` and load it again.")
SAID = (", and the RAM console has `>>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0`, which can "
        "be from an earlier program")


def _console_run(tmp_path, monkeypatch, core, console=b"hello\r\n", **kw):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, console=console, core=core, **{
        k: kw.pop(k) for k in ("read_rc", "load_out") if k in kw})
    rc, data, issues, lines, _s = _run(tmp_path, ram_console=True, **kw)
    return jl, rc, data["entries"][0], issues, data


def test_a_program_in_a_fault_fails_the_run(tmp_path, monkeypatch):
    jl, rc, entry, issues, data = _console_run(
        tmp_path, monkeypatch, USAGE_FAULT, console=b">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\r\n")
    assert rc == 1 and entry["status"] == "failed" and entry["message"] == CRASHED.format(SAID)
    assert _codes(issues)[0] == CODE and issues[0].severity == "error"
    assert [i.code for i in issues if i.severity == "error"] == [CODE]
    # The load was good, and nothing of the report is lost.
    ram, console = entry["ram"], entry["ramConsole"]
    assert ram["loaded"] and ram["started"] and ram["coreAfterStart"] == "running"
    assert ram["coreAtConsoleRead"] == {
        "exception": 6, "exceptionName": "UsageFault", "crashed": True,
        "icsr": ["0x00000806", "0x00000806"], "cfsr": "0x00100000", "hfsr": "0x00000000"}
    assert "ZEPHYR FATAL ERROR 2" in console["text"] and "result" in console
    assert "flash.ram-debugger-detach-clears-trcena" in _codes(issues)
    assert data["connection"]["cause"] is None  # J-Link did its work
    # No further J-Link session.
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "load", "read"]


@pytest.mark.parametrize("console", [b"", b"hello\r\n", b"RESULT PASS\r\n", b"RESULT FAIL: 1\r\n"])
@pytest.mark.parametrize("gate", [True, False])
def test_a_crash_needs_no_text_and_comes_before_the_result_line(tmp_path, monkeypatch, console, gate):
    _jl, rc, entry, issues, _d = _console_run(
        tmp_path, monkeypatch, USAGE_FAULT, console=console, ram_result_gate=gate)
    assert rc == 1 and _codes(issues)[0] == CODE and entry["message"] == CRASHED.format("")
    # `raise --wait` would be the wrong advice.
    assert not {"flash.ram-console-empty", "flash.ram-console-result-fail"} & set(_codes(issues))


@pytest.mark.parametrize("core,where", [
    (THREAD, ""), ((0x0000000B, 0x0000000B), " (it is in SVCall)"),
    ((0x00000806, 0), ""),  # a fault that ended one thread
    ((0x0000001F, 0x0000001F), " (it is in IRQ15)"),
])
def test_a_fatal_error_in_the_text_alone_is_only_a_hint(tmp_path, monkeypatch, core, where):
    _jl, rc, entry, issues, _d = _console_run(
        tmp_path, monkeypatch, core, console=b">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\r\n")
    assert rc == 0 and entry["status"] == "ok" and CODE not in _codes(issues)
    assert entry["message"].endswith(
        "; the RAM console has `>>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0`, but the core is "
        f"not in a fault{where}, so the line can be from an earlier program; check the console text")
    assert entry["ram"]["coreAtConsoleRead"]["crashed"] is False


@pytest.mark.parametrize("core", [
    THREAD, (0x0000000F, 0x0000000F), (0x00000010, 0x00000010), (0x00000803, 0), (0, 0x00000802)])
def test_a_program_that_runs_sleeps_or_handles_an_interrupt_did_not_crash(tmp_path, monkeypatch, core):
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, core)
    assert rc == 0 and CODE not in _codes(issues)
    assert entry["message"].endswith("(7 chars)") or "read 64 B" in entry["message"]
    assert "; running; read 64 B of ram_console_buf" in entry["message"]


@pytest.mark.parametrize("read_rc", [0, 1])
def test_a_core_that_cannot_be_read_keeps_the_result(tmp_path, monkeypatch, read_rc):
    """With `-ExitOnError 1` J-Link can end with exit 1 there; the console text is already read."""
    jl, rc, entry, issues, data = _console_run(
        tmp_path, monkeypatch, NO_ANSWER, read_rc=read_rc,
        console=b">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\r\n")
    assert rc == 0, (entry["message"], issues)
    assert "coreAtConsoleRead" not in entry["ram"] and "ZEPHYR" not in entry["message"]
    assert "ZEPHYR FATAL ERROR 2" in entry["ramConsole"]["text"]
    assert data["connection"]["cause"] is None and jl.order.count("read") == 1


def _change_read(monkeypatch, jl, change):
    def spawn(argv, script, *a, **kw):
        out = jl._spawn(argv, script, *a, **kw)
        return change(out) if jl.kind(script) == "read" else out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)


@pytest.mark.parametrize("change", [
    lambda out: Spawned(stdout=out.stdout.replace("20001010 = ", "Could not read memory. "), returncode=1),
    lambda out: Spawned(stdout=f"DPIDR: 0x0BE12477\n{out.stdout}", returncode=1),
    lambda out: Spawned(stdout=out.stdout, returncode=1, timed_out=True),
    lambda out: Spawned(stdout=out.stdout, returncode=139),
], ids=["text incomplete", "another chip", "time limit", "J-Link crashed"])
def test_other_failures_of_the_console_read_still_fail(tmp_path, monkeypatch, change):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=NO_ANSWER)
    _change_read(monkeypatch, jl, change)
    rc, _data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and jl.order.count("read") == 1


def test_a_board_that_jlink_reset_says_nothing_about_the_program(tmp_path, monkeypatch):
    """After a connect under reset the core runs what is in the flash memory."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=USAGE_FAULT)
    _change_read(monkeypatch, jl, lambda out: Spawned(
        stdout=f"Trying connect under reset.\n{out.stdout}", returncode=0))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0 and "coreAtConsoleRead" not in data["entries"][0]["ram"]
    assert "flash.ram-reset-fallback" in _codes(issues)


def test_a_crash_is_told_also_when_the_text_was_not_read_completely(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=USAGE_FAULT)
    _change_read(monkeypatch, jl, lambda out: Spawned(
        stdout=out.stdout.replace("20001010 = ", "x "), returncode=0))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == CODE
    assert data["entries"][0]["message"] == CRASHED.format("")


def test_a_core_that_stopped_right_after_the_start_keeps_its_code(tmp_path, monkeypatch):
    from tests.commands.test_flash_ram import CLEAN_LOAD

    load = CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 05190001")
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, USAGE_FAULT, load_out=load)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and CODE not in _codes(issues)
    assert entry["ram"]["coreAfterStart"] == "locked-up"


def test_the_reads_are_shown_in_the_plan_and_only_in_the_console_session(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _rc, data, _i, _l, _s = _run(tmp_path, ram_console=True, dry_run=True)
    plan = data["entries"][0]["plan"]
    assert plan["consoleReadScript"][-6:] == [
        "mem8 0x20001000, 0x40", "mem32 0xE000ED04, 0x1", "mem32 0xE000ED28, 0x2", "Sleep 100",
        "mem32 0xE000ED04, 0x1", "exit"]
    others = [*plan["jlinkScript"], *plan["coreCheckScript"], *plan["preflightScript"]]
    assert not any(line in others for line in ("mem32 0xE000ED04, 0x1", "mem32 0xE000ED28, 0x2"))


def test_the_answers_follow_the_script(tmp_path, monkeypatch):
    """The fake answers exactly the reads that tan sends."""
    from tan.core.ram_run import FAULT_LINES

    assert [ln[len("J-Link>"):] for ln in answers(THREAD).splitlines()
            if ln.startswith("J-Link>")] == list(FAULT_LINES)
