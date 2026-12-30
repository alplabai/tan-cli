# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1721: `tan flash --ram --ram-console` with a program that crashed. No hardware:
`FakeJlink` answers. `tests/core/test_ram_fault.py` has the pure half, which also runs on Windows."""
from __future__ import annotations

import os

import pytest

from tan.commands import jlink_runner
from tan.commands.jlink_process import Spawned
from tests.commands.test_flash_ram import FakeJlink, _codes, _run, _setup
from tests.core.ram_fault_answers import (
    HARD_FAULT, NO_ANSWER, SVCALL, SYSTICK, THREAD, USAGE_FAULT, answers,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CODE = "flash.ram-program-crashed"
CRASHED = ("ram_run[m55_he]: The program was loaded and started, but then it crashed: the core "
           "stays in the exception UsageFault{}. Correct the program, then run `tan reset` and load "
           "it again.")
SAID = ("; the RAM console has "
        "`>>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0`")
STOPPED = ("ram_run[m55_he]: The program was loaded and started, but then it stopped with a kernel "
           "panic or a failed assert; the RAM console has `{}`. "
           "Correct the program, then run `tan reset` and load it again.")
PANIC = b">>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0\r\n"
ASSERT = b"ASSERTION FAIL [p] @ a.c:12\r\n>>> ZEPHYR FATAL ERROR 4: x\r\n"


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
        "icsr": ["0x0440F806", "0x0440F806"], "cfsr": "0x00000000", "hfsr": "0x00000000"}
    assert "ZEPHYR FATAL ERROR 2" in console["text"] and "result" in console
    assert "flash.ram-debugger-detach-clears-trcena" in _codes(issues)
    assert data["connection"]["cause"] is None  # J-Link did its work
    # No further J-Link session.
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load", "read"]


@pytest.mark.parametrize("console", [b"", b"hello\r\n", b"RESULT PASS\r\n", b"RESULT FAIL: 1\r\n"])
@pytest.mark.parametrize("gate", [True, False])
def test_a_crash_needs_no_text_and_comes_before_the_result_line(tmp_path, monkeypatch, console, gate):
    _jl, rc, entry, issues, _d = _console_run(
        tmp_path, monkeypatch, USAGE_FAULT, console=console, ram_result_gate=gate)
    assert rc == 1 and _codes(issues)[0] == CODE and entry["message"] == CRASHED.format("")
    # `raise --wait` would be the wrong advice.
    assert not {"flash.ram-console-empty", "flash.ram-console-result-fail"} & set(_codes(issues))


@pytest.mark.parametrize("console,line", [
    (PANIC, ">>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0"),
    (ASSERT, "ASSERTION FAIL [p] @ a.c:12"), (b"ASSERTION FAIL [p] @ a.c:12\r\n", "ASSERTION FAIL [p] @ a.c:12"),
])
@pytest.mark.parametrize("read_rc", [0, 139])
def test_a_kernel_panic_or_a_failed_assert_fails_the_run(tmp_path, monkeypatch, console, line, read_rc):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=SVCALL, console=console)
    _change_read(monkeypatch, jl, lambda out: Spawned(stdout=out.stdout, returncode=read_rc))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues)[0] == CODE and entry["message"] == STOPPED.format(line)
    core = entry["ram"]["coreAtConsoleRead"]
    assert core["crashed"] is True and core["exceptionName"] == "SVCall"


def test_a_core_in_svcall_without_an_error_in_the_text_gets_no_claim(tmp_path, monkeypatch):
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, SVCALL)
    assert rc == 0 and CODE not in _codes(issues) and entry["message"].endswith(" chars)")
    assert entry["ram"]["coreAtConsoleRead"]["crashed"] is False


def test_a_panic_in_an_interrupt_is_a_hard_fault_with_a_decode_command(tmp_path, monkeypatch):
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, HARD_FAULT, console=PANIC)
    assert rc == 1 and _codes(issues)[0] == CODE
    assert entry["message"] == (
        "ram_run[m55_he]: The program was loaded and started, but then it crashed: the core stays in "
        "the exception HardFault; the RAM console has `>>> ZEPHYR FATAL ERROR 4: Kernel panic on "
        "CPU 0`. Correct the program (`tan faultdecode --cfsr 0x00000000 --hfsr "
        "0x40000000` explains the fault registers, which can also hold an older fault), then run "
        "`tan reset` and load it again.")


FATAL = b">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\r\n"
QUOTED = "; the RAM console has `>>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0`, "


@pytest.mark.parametrize("core,said", [
    (THREAD, "but the core is not in a fault"),
    ((0x00000806, 0), "but the core is not in a fault"),  # a fault that ended one thread
    (SYSTICK, "but the core is not in a fault (it is in SysTick)"),
    ((0x00400000, 0x0440F80B),  # a system call that one read met
     "but the core is not in a fault (it is in SVCall)"),
    ((0x00000002, 0x00000002),
     "and the core is in NMI, which alone does not prove a crash"),
    ((0, 0x00000803), "and the core was in HardFault in the last of two reads, which alone does "
                      "not prove a crash"),
])
def test_a_fatal_error_in_the_text_alone_is_only_a_hint(tmp_path, monkeypatch, core, said):
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, core, console=FATAL)
    assert rc == 0 and entry["status"] == "ok" and CODE not in _codes(issues)
    assert entry["message"].endswith(f"{QUOTED}{said}; check the console text")
    assert entry["ram"]["coreAtConsoleRead"]["crashed"] is False


@pytest.mark.parametrize("core", [
    THREAD, SYSTICK, (0x0440F80E, 0x00400000), (0x00000010, 0x00000010), (0x00000803, 0), (0, 0x00000802)])
def test_a_program_that_runs_sleeps_or_handles_an_interrupt_did_not_crash(tmp_path, monkeypatch, core):
    _jl, rc, entry, issues, _d = _console_run(tmp_path, monkeypatch, core)
    assert rc == 0 and CODE not in _codes(issues)
    assert entry["message"].endswith("(7 chars)") or "read 64 B" in entry["message"]
    assert "; running; read 64 B of ram_console_buf" in entry["message"]


@pytest.mark.parametrize("read_rc", [0, 1])
def test_a_core_that_cannot_be_read_keeps_the_result(tmp_path, monkeypatch, read_rc):
    """With `-ExitOnError 1` J-Link can end with exit 1 there; the console text is already read."""
    jl, rc, entry, issues, data = _console_run(
        tmp_path, monkeypatch, NO_ANSWER, read_rc=read_rc, console=FATAL)
    assert rc == 0, (entry["message"], issues)
    assert "coreAtConsoleRead" not in entry["ram"]
    assert entry["message"].endswith(
        f"{QUOTED}but tan could not read the core, so it cannot tell whether this program crashed; "
        "check the console text")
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


NO_CONNECT, UNDER_RESET = "Cannot connect to target.\n", "Trying connect under reset.\n"


def _cut(returncode):
    """J-Link ended behind the first ICSR answer."""
    return lambda out: Spawned(stdout=out.stdout.split("J-Link>mem32 0xE000ED28")[0],
                               returncode=returncode)


def _ended(returncode, before="", behind=""):
    return lambda out: Spawned(stdout=before + out.stdout + behind, returncode=returncode)


@pytest.mark.parametrize("core,change,cause", [
    (THREAD, _ended(0, NO_CONNECT + UNDER_RESET), "core-unreachable"),
    (THREAD, _ended(0, NO_CONNECT), "core-unreachable"),
    (NO_ANSWER, _ended(1, NO_CONNECT), "core-unreachable"),
    (NO_ANSWER, _ended(1, UNDER_RESET), None),
    (NO_ANSWER, _ended(1, "Could not find core in Coresight setup\n"), "core-unreachable"),
    (USAGE_FAULT, _ended(1, NO_CONNECT), "core-unreachable"),
    (THREAD, _cut(0), None), (THREAD, _cut(1), None),
    *[(core, _cut(rc), None) for core in (THREAD, NO_ANSWER) for rc in (7, 137, 143, -9, -15)],
    (THREAD, _ended(1, behind="J-Link connection lost\n"), None),
    (NO_ANSWER, _ended(1, behind="J-Link connection lost\n"), None),
    (THREAD, _ended(1), None),  # no answer shows why J-Link failed
])
def test_a_console_read_that_failed_for_another_reason_fails_the_run(
        tmp_path, monkeypatch, core, change, cause):
    """Only a read of the core that J-Link could not do is no failure."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=core, console=FATAL)
    _change_read(monkeypatch, jl, change)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed", entry["message"]
    assert "but the RAM console read failed" in entry["message"] or "probe" in entry["message"]
    assert CODE not in _codes(issues) and "coreAtConsoleRead" not in entry["ram"]
    if cause is not None:
        assert data["connection"]["cause"] == cause and _codes(issues)[0] == "flash.ram-failed"


@pytest.mark.parametrize("change", [
    _ended(139), _ended(-11), _ended(1), _ended(1, behind="J-Link connection lost\n"),
    lambda out: Spawned(stdout=out.stdout, returncode=1, timed_out=True)],
    ids=["139", "-11", "1", "probe lost", "time limit"])
def test_a_proven_crash_is_told_also_when_jlink_failed_behind_the_reads(tmp_path, monkeypatch, change):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=USAGE_FAULT, console=FATAL)
    _change_read(monkeypatch, jl, change)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and _codes(issues)[0] == CODE and entry["message"] == CRASHED.format(SAID)
    assert entry["ram"]["coreAtConsoleRead"]["crashed"] is True
    assert "ZEPHYR FATAL ERROR 2" in entry["ramConsole"]["text"]
    assert jl.order.count("read") == 1


def test_a_jlink_that_still_runs_is_told_beside_the_crash(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=USAGE_FAULT)
    _change_read(monkeypatch, jl, lambda out: Spawned(
        stdout=out.stdout, returncode=1, timed_out=True, stopped=False))
    rc, _data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == CODE and "probe.jlink-not-stopped" in _codes(issues)


@pytest.mark.parametrize("change", [
    _ended(139, "DPIDR: 0x0BE12477\n"), _ended(139, UNDER_RESET), _ended(1, UNDER_RESET)],
    ids=["another chip", "reset, crash", "reset, exit 1"])
def test_a_fault_of_another_program_is_no_crash_of_this_one(tmp_path, monkeypatch, change):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=USAGE_FAULT)
    _change_read(monkeypatch, jl, change)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and CODE not in _codes(issues)
    assert "coreAtConsoleRead" not in data["entries"][0]["ram"]


RESET = (
    "ram_run[m55_he]: the image was loaded and started, but J-Link reset the board, or may have reset it, to "
    "read the RAM console. So its text can be from the program in the flash memory, and this run has no "
    "result. Run the command again. If it happens again, check whether the image sleeps or switches the "
    "debug connection off: J-Link then cannot connect without a reset.")


@pytest.mark.parametrize("core", [THREAD, SVCALL, USAGE_FAULT])
@pytest.mark.parametrize("line", [UNDER_RESET, "Using fallback: Reset pin.\n"])
@pytest.mark.parametrize("console", [FATAL, b"RESULT PASS\n", b"RESULT FAIL: 1\n", b"hello\n"])
@pytest.mark.parametrize("left", [b"", b"old"])
def test_a_board_that_jlink_reset_says_nothing_about_the_program(
        tmp_path, monkeypatch, core, line, console, left):
    """After a reset the core runs what is in the flash memory, so the text can be from that program
    (tan-cli#1693)."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=core, console=console, left=left)
    _change_read(monkeypatch, jl, _ended(0, line))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and "coreAtConsoleRead" not in entry["ram"]
    assert _codes(issues)[0] == "flash.ram-failed" and "flash.ram-reset-fallback" in _codes(issues)
    assert entry["status"] == "failed" and entry["message"] == RESET
    assert entry["ram"]["loaded"] and entry["ram"]["started"]
    found = entry["ramConsole"]
    assert (found["result"], found["resultLine"]) == (None, None) and found["text"].startswith(
        console.decode().split("\r")[0].strip())


def test_a_reset_and_an_empty_console_only_warn(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _change_read(monkeypatch, FakeJlink(monkeypatch, console=b""), _ended(0, UNDER_RESET))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0 and data["entries"][0]["ramConsole"]["result"] is None
    assert {"flash.ram-console-empty", "flash.ram-reset-fallback"} <= set(_codes(issues))


@pytest.mark.parametrize("read_rc", [0, 139])
def test_an_old_error_line_makes_no_crash_of_a_system_call(tmp_path, monkeypatch, read_rc):
    """tan-cli#1693: tan did not prove that it cleared the RAM console, so the line proves nothing."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, core=SVCALL, console=PANIC, left=b"old")
    _change_read(monkeypatch, jl, lambda out: Spawned(stdout=out.stdout, returncode=read_rc))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and CODE not in _codes(issues)
    entry = data["entries"][0]
    assert ("does not prove that the RAM console was cleared" if read_rc == 0 else
            "the RAM console read failed") in entry["message"]
    assert not (entry["ram"].get("coreAtConsoleRead") or {}).get("crashed")


@pytest.mark.parametrize("console, said", [
    (b"", ""), (FATAL, f"{SAID}, which can be from an earlier program")])
def test_a_fault_is_a_crash_also_when_the_console_can_be_old(tmp_path, monkeypatch, console, said):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, core=USAGE_FAULT, console=console, left=b"old")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == CODE
    assert data["entries"][0]["message"] == CRASHED.format(said)


def test_a_core_in_nmi_is_told_without_a_fatal_error_too(tmp_path, monkeypatch):
    _jl, rc, entry, _i, _d = _console_run(tmp_path, monkeypatch, (0x00000002, 0x00000002))
    assert rc == 0 and entry["message"].endswith(
        "; the core is in NMI, which alone does not prove a crash; check the console text")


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
