# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: DHCSR as the proof of a halt, and its one parser."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import dhcsr, flow_d_report, probe_regs

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_the_lines():
    assert dhcsr.HALT_LINES == ("h", "mem32 0xE000EDF0, 0x1")
    assert dhcsr.PRE_WRITE_LINES == (
        "exec SetSkipProgOnCRCMatch = 0", "h", "mem32 0xE000EDF0, 0x1")


@pytest.mark.parametrize("line", [
    "E000EDF0 = 00130003", "0xE000EDF0 = 0x00130003", "e000edf0 = 00130003 ",
    "[wrapper] E000EDF0 = 00130003",
])
def test_every_parser_reads_every_spelling(line):
    text = f"J-Link>mem32 0xE000EDF0, 0x1\n{line}\n"
    assert dhcsr.samples(text) == [0x00130003]
    assert flow_d_report.dhcsr_in(text) == 0x00130003
    assert probe_regs.dhcsr_samples(text) == [0x00130003]


def test_the_echo_a_cut_word_and_other_registers_are_no_samples():
    assert dhcsr.samples("J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 0013\nE000ED04 = 00130003\n") == []


@pytest.mark.parametrize("value, halted", [
    (0x00130003, True), (0x03130003, True),
    (0x00110003, False), (0x00110001, False),
    (0x00130001, False),  # C_HALT clear
    (0x00130002, False),  # C_DEBUGEN clear
    (0xFFFFFFFF, False), (0, False), (None, False),
])
def test_what_proves_a_halt(value, halted):
    assert dhcsr.proves_halt(value) is halted


def test_why_a_value_is_no_proof():
    assert dhcsr.describe(0x00110003) == "DHCSR reads 0x00110003: S_HALT clear"
    assert "did not answer" in dhcsr.describe(0xFFFFFFFF)
    assert "could not be read" in dhcsr.describe(None)


def test_the_recordings():
    good = _fixture("jlink_halt_m55_he_v974.txt")
    assert dhcsr.proves_halt(dhcsr.samples(good)[0])
    assert dhcsr.samples(_fixture("jlink_halt_failed_m55_v974.txt")) == [0x00110001, 0x00110003]
    assert dhcsr.samples(_fixture("jlink_halt_failed_m55_v1016.txt")) == [0x00110001]
