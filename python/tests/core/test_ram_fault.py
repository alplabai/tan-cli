# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1721: did the program crash? The pure half; `tests/commands/test_flash_ram_crash.py`
runs the command."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import ram_fault, ram_run
from tan.core.jlink_output import CoreState, core_state
from tan.core.probe_plan import window_refusal
from tests.core.ram_fault_answers import NO_ANSWER, SVCALL, THREAD, USAGE_FAULT, answers

FATAL = ">>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0\r\n"

RECORDED = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts"


@pytest.mark.parametrize("exception,name", [
    (3, "HardFault"), (4, "MemManage"), (5, "BusFault"), (6, "UsageFault"),
    (7, "SecureFault")])
def test_every_fault_exception_is_a_crash(exception, name):
    icsr = 0x00400800 | exception  # ISRPENDING and RETTOBASE are no part of VECTACTIVE
    core = ram_fault.read_fault(answers((icsr, icsr)), "")
    assert core["crashed"] is True and (core["exception"], core["exceptionName"]) == (exception, name)
    assert f"stays in the exception {name}." in ram_fault.crash_words(core, "")


@pytest.mark.parametrize("exception", [0, 1, 2, 8, 11, 12, 14, 15, 16, 0x103, 0x1FE])
def test_nothing_else_is(exception):
    """An NMI (2) can be a handler at work. 0x103 has the low bits of a HardFault: VECTACTIVE has
    nine bits."""
    text = "" if exception == ram_fault.SVCALL else FATAL
    assert ram_fault.read_fault(answers((exception, exception)), text)["crashed"] is False


@pytest.mark.parametrize("text", [
    FATAL, "ASSERTION FAIL [p != NULL] @ src/main.c:12\r\n", "ASSERTION FAIL @ src/main.c:12\n"])
@pytest.mark.parametrize("version", ["Sleep(100 ms)", "Sleep(100)"])
def test_svcall_in_both_reads_and_an_error_in_the_text_is_a_crash(text, version):
    said = answers(SVCALL, slept=version)
    assert ram_fault.read_fault(said, text)["crashed"] is True
    assert ram_fault.read_fault(said, "ASSERTION FAILURES: 0\n")["crashed"] is False
    for once in ((THREAD[0], SVCALL[1]), (SVCALL[0], THREAD[1])):
        assert ram_fault.read_fault(answers(once), text)["crashed"] is False


@pytest.mark.parametrize("core,crashed", [
    ((6, 6), True), ((6, 3), True), ((6, 0), False), ((0, 6), False), ((2, 3), False),
    ((3, 2), False)])
def test_a_crash_needs_both_reads(core, crashed):
    assert ram_fault.read_fault(answers(core), FATAL)["crashed"] is crashed


def test_old_fault_bits_alone_are_no_crash():
    core = ram_fault.read_fault(answers(THREAD, cfsr=0x00008200, hfsr=0x40000000), FATAL)
    assert core["crashed"] is False and (core["cfsr"], core["hfsr"]) == ("0x00008200", "0x40000000")


@pytest.mark.parametrize("text", [
    "", answers(NO_ANSWER), answers(USAGE_FAULT).partition("J-Link>Sleep")[0],
    answers((0xFFFFFFFF, 0xFFFFFFFF)), "J-Link>w4 0xE000ED04 0x0A000000\nWriting 0A000000 -> E000ED04\n",
])
def test_a_core_that_was_not_read_says_nothing(text):
    assert core_state(text) is None and ram_fault.read_fault(text, FATAL) is None
    assert ram_fault.has_crashed({}) is False and ram_fault.has_crashed({"coreAtConsoleRead": None}) is False


def test_the_fault_registers_may_be_missing():
    text = answers(USAGE_FAULT).replace("E000ED28 = 00000000 00000000", "Could not read memory.")
    assert core_state(text) == CoreState(USAGE_FAULT, None, None)
    core = ram_fault.read_fault(text, "")
    assert core["crashed"] and "faultdecode" not in ram_fault.crash_words(core, "")


@pytest.mark.parametrize("cfsr,hfsr,named", [
    (0, 0, False), (0x00100000, 0, True), (0, 0x40000000, True)])
def test_the_decode_command_is_named_only_when_there_is_something_to_decode(cfsr, hfsr, named):
    core = ram_fault.read_fault(answers(USAGE_FAULT, cfsr, hfsr), "")
    command = f"`tan faultdecode --cfsr 0x{cfsr:08X} --hfsr 0x{hfsr:08X}`"
    assert (command in ram_fault.crash_words(core, "")) is named


@pytest.mark.parametrize("new", [False, True])
def test_an_error_line_is_doubted_only_when_the_console_was_not_cleared(new):
    crash = ram_fault.read_fault(answers(USAGE_FAULT), FATAL)
    thread = ram_fault.read_fault(answers(THREAD), FATAL)
    for said in (ram_fault.crash_words(crash, FATAL, new), ram_fault.hint(thread, FATAL, new=new),
                 ram_fault.hint(None, FATAL, new=new)):
        assert ("from an earlier program" in said) is not new, said
    # After a reset by J-Link the program in the flash memory ran.
    assert "from an earlier program" in ram_fault.hint(thread, FATAL, True, new)


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_reads_are_understood_in_the_print_of_both_versions(version):
    """A recorded DHCSR read and register block, with the addresses of the new reads in place."""
    recorded = (RECORDED / version / "ram-start.txt").read_text(encoding="utf-8")
    word = "J-Link>mem32 0xE000EDF0, 0x1\n"
    start = recorded.rindex(word)
    read = recorded[start:recorded.index("J-Link>", start + 1)]
    value = read.splitlines()[1].split(" = ")[1].strip()
    icsr = read.replace("E000EDF0", "E000ED04").replace(value, "00000806")
    assert core_state(recorded) is None  # the load session does not have the reads
    assert core_state(recorded + icsr + icsr).icsr == (0x806, 0x806)


def test_the_reads_do_not_halt_write_or_touch_the_other_core():
    assert ram_run.read_script([], 0x20001000, 8).splitlines() == [
        "mem8 0x20001000, 0x8", *ram_run.FAULT_LINES, "exit"]
    assert {line.split()[0] for line in ram_run.FAULT_LINES} == {"mem32", "Sleep"}
    for line in ram_run.FAULT_LINES:
        if line.startswith("mem32"):
            address, words = (int(t.rstrip(","), 16) for t in line.split()[1:])
            assert 0xE000ED00 <= address < 0xE000EE00 and window_refusal(address, words) is None


def test_the_last_failed_assert_or_else_the_last_fatal_error_is_named_without_colour_codes():
    text = ram_run.decode_console(
        b"\x1b[1;31mE: ***** USAGE FAULT *****\x1b[0m\r\n"
        b"E: >>> ZEPHYR FATAL ERROR 3: Kernel oops on CPU 0\r\n"
        b"\x1b[1;31mE: >>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\x1b[0m\r\n")
    assert ram_fault.error_line(text) == ">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0"
    asserts = "ASSERTION FAIL [a] @ x.c:1\r\nASSERTION FAIL [b] @ y.c:2\r\n\tthe reason\r\n"
    assert ram_fault.error_line(asserts + text) == "ASSERTION FAIL [b] @ y.c:2"
    assert ram_fault.error_line("no FATAL ERROR here") is None
