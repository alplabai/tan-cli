# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the halt before a Flow D write, judged from DHCSR and the transcript."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core.flow_d_halt import PRE_WRITE_LINES, judge
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, STOPPED_AT_HALT,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def test_the_lines_before_the_first_loadbin():
    assert PRE_WRITE_LINES == ("exec SetSkipProgOnCRCMatch = 0", "h", "mem32 0xE000EDF0, 0x1")


def test_a_halted_core_is_accepted_whatever_follows():
    assert judge(HALTED + LOADED + DONE, "", True) == (
        {"halted": True, "dhcsr": "0x00130003"}, None)
    # The reset at the end cannot halt this part; that says nothing about the write.
    late = LOADED + "****** Error: Failed to halt CPU\nE000EDF0 = 01010001\n" + DONE
    assert judge(HALTED + late, "", True)[1] is None
    # A failed `loadbin` after a proven halt keeps its own message.
    assert judge(HALTED + LOADED, "", False)[1] is None


def test_the_real_v974_halt_recording_proves_a_halt():
    text = (FIXTURES / "jlink_halt_m55_he_v974.txt").read_text(encoding="utf-8")
    assert judge(text.partition("J-Link>go")[0], "", True)[0] == {
        "halted": True, "dhcsr": "0x00130003"}


def test_nothing_was_written_only_when_the_whole_session_shows_no_loadbin():
    facts, message = judge(STOPPED_AT_HALT, "", False)
    assert facts == {"halted": False, "dhcsr": None, "written": "nothing"}
    assert "Nothing was written" in message and "CPU could not be halted" in message
    assert "tan reset" in message
    # Stopped at the DHCSR read instead: same proof.
    facts, message = judge(NOT_HALTED + "\nScript processing completed.\n", "", False)
    assert facts == {"halted": False, "dhcsr": "0x00110003", "written": "nothing"}
    assert "0x00110003" in message


@pytest.mark.parametrize("stdout, stderr", [
    (NOT_HALTED + LOADED + DONE, ""),                    # J-Link went on to `loadbin`
    (STOPPED_AT_HALT.partition("\nScript")[0], ""),      # the transcript stops: lost output?
    (STOPPED_AT_HALT, "Downloading file [atoc.bin]...\n"),
    (LOADED + STOPPED_AT_HALT, ""),                      # an earlier attempt loaded
])
def test_a_transcript_that_cannot_prove_it_says_unknown(stdout, stderr):
    facts, message = judge(stdout, stderr, False)
    assert facts["written"] == "unknown"
    assert "unknown whether" in message and "Nothing was written" not in message
    assert "before you power-cycle" in message


def test_success_needs_the_proof():
    for text in ("", LOADED + DONE, NOT_HALTED + LOADED + DONE, LOADED + HALTED + DONE):
        facts, message = judge(text, "", True)
        assert facts["halted"] is False and facts["written"] == "unknown" and message


def test_a_session_that_failed_before_the_halt_keeps_its_own_message():
    facts, message = judge("J-Link>connect\nCannot connect to target.\n", "", False)
    assert facts == {"halted": False, "dhcsr": None} and message is None
