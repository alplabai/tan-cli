# SPDX-License-Identifier: Apache-2.0
"""A recorded J-Link V10.16 load session is a proven start (tan-cli#1695).

V10.16 prints `OK` after `halt` and `go`; V9.74 prints nothing there. tan took that line
for a rejected `go` and failed a RAM-run whose image was running."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.core.ram_load_check import load_problem
from tan.core.ram_start import start_problem
from tests.core.ram_start_transcripts import with_checks

TRANSCRIPT = (
    Path(__file__).resolve().parents[1] / "fixtures" / "jlink_ram_load_m55_he_v1016.txt"
).read_text(encoding="utf-8")
#: The recorded image: vector table at ITCM 0x0, from the transcript's `mem32` answer.
IMAGE = SimpleNamespace(base=0x0, initial_sp=0x20009320, reset_vector=0x6ED9, reset_caches=False,
                        watchdog=None)
GO = "J-Link>go\nMemory map 'after startup completion point' is active\nOK\n"
SETPC = "J-Link>setpc 0x6ED8\n"


def test_the_recorded_session_is_accepted_whole():
    """Its script is older than the start checks of tan-cli#1703, so their answers are added."""
    assert GO in TRANSCRIPT and SETPC in TRANSCRIPT
    assert load_problem(with_checks(TRANSCRIPT, 0x6ED8), IMAGE) is None


@pytest.mark.parametrize("answer", ["OK\n", "OK (returned: 0)\n", "\nOK\n"])
def test_a_success_line_after_setpc_or_go_is_no_rejection(answer):
    assert start_problem(TRANSCRIPT.replace(SETPC, SETPC + answer)) is None
    assert start_problem(TRANSCRIPT.replace(GO, "J-Link>go\n" + answer)) is None


@pytest.mark.parametrize("answer", [
    "OK (returned: -1)\n", "NOT OK\n", "OK\nUnknown command.\n", "Failed to start CPU.\n",
])
def test_any_other_answer_is_still_a_rejection(answer):
    assert start_problem(TRANSCRIPT.replace(SETPC, SETPC + answer)).startswith("setpc was rejected")
    assert start_problem(TRANSCRIPT.replace(GO, GO + answer)).startswith("go was rejected")


def test_a_session_cut_off_after_the_ok_is_started_but_not_complete():
    before_go = TRANSCRIPT.split("J-Link>go\n")[0]
    cut = before_go + "J-Link>go\nOK\n"
    assert start_problem(cut) is None
    assert load_problem(cut, IMAGE) is not None
    assert "not proven" in start_problem(before_go + "J-Link>go\n")


def test_ok_after_loadbin_does_not_replace_the_confirmed_download():
    assert "loadbin did not report" in start_problem(TRANSCRIPT.replace("\nO.K.\nJ-Link>mem32", "\nOK\nJ-Link>mem32"))
