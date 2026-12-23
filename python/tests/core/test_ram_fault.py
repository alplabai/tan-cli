# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1721: did the program crash? The pure half; `tests/commands/test_flash_ram_crash.py`
runs the command."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import ram_fault, ram_run
from tan.core.jlink_output import CoreState, core_state
from tan.core.probe_plan import window_refusal
from tests.core.ram_fault_answers import NO_ANSWER, THREAD, USAGE_FAULT, answers

RECORDED = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts"


@pytest.mark.parametrize("exception,name", [
    (2, "NMI"), (3, "HardFault"), (4, "MemManage"), (5, "BusFault"), (6, "UsageFault"),
    (7, "SecureFault")])
def test_every_fault_exception_is_a_crash(exception, name):
    icsr = 0x00400800 | exception  # ISRPENDING and RETTOBASE are no part of VECTACTIVE
    core = ram_fault.read_fault(answers((icsr, icsr)))
    assert core["crashed"] is True and (core["exception"], core["exceptionName"]) == (exception, name)
    assert f"stays in the exception {name}." in ram_fault.crash_words(core, "")


@pytest.mark.parametrize("exception", [0, 1, 8, 11, 12, 14, 15, 16, 0x103, 0x1FE])
def test_nothing_else_is(exception):
    """0x103 has the low bits of a HardFault: VECTACTIVE has nine bits."""
    assert ram_fault.read_fault(answers((exception, exception)))["crashed"] is False


@pytest.mark.parametrize("core,crashed", [
    ((6, 6), True), ((6, 3), True), ((6, 0), False), ((0, 6), False), ((2, 16), False)])
def test_a_crash_needs_both_reads(core, crashed):
    assert ram_fault.read_fault(answers(core))["crashed"] is crashed


def test_old_fault_bits_alone_are_no_crash():
    core = ram_fault.read_fault(answers(THREAD, cfsr=0x00008200, hfsr=0x40000000))
    assert core["crashed"] is False and (core["cfsr"], core["hfsr"]) == ("0x00008200", "0x40000000")


@pytest.mark.parametrize("text", [
    "", answers(NO_ANSWER), answers(USAGE_FAULT).partition("J-Link>Sleep")[0],
    answers((0xFFFFFFFF, 0xFFFFFFFF)), "J-Link>w4 0xE000ED04 0x0A000000\nWriting 0A000000 -> E000ED04\n",
])
def test_a_core_that_was_not_read_says_nothing(text):
    assert core_state(text) is None and ram_fault.read_fault(text) is None
    assert ram_fault.has_crashed({}) is False and ram_fault.has_crashed({"coreAtConsoleRead": None}) is False


def test_the_fault_registers_may_be_missing():
    text = answers(USAGE_FAULT).replace("E000ED28 = 00100000 00000000", "Could not read memory.")
    assert core_state(text) == CoreState((0x806, 0x806), None, None)
    core = ram_fault.read_fault(text)
    assert core["crashed"] and "faultdecode" not in ram_fault.crash_words(core, "")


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


def test_the_first_fatal_error_is_named_without_colour_codes():
    text = ram_run.decode_console(
        b"\x1b[1;31mE: ***** USAGE FAULT *****\x1b[0m\r\n"
        b"\x1b[1;31mE: >>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0\x1b[0m\r\n"
        b"E: >>> ZEPHYR FATAL ERROR 4: Kernel panic on CPU 0\r\n")
    assert ram_fault.fatal_line(text) == ">>> ZEPHYR FATAL ERROR 2: Stack overflow on CPU 0"
    assert ram_fault.fatal_line("no FATAL ERROR here") is None
