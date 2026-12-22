# SPDX-License-Identifier: Apache-2.0
"""`tan.core.jlink_crash`: placing a JLinkExe crash before or after target access, on
the bench's own transcripts (tan-cli#1639)."""
from __future__ import annotations

import pytest

from tan.core import jlink_crash as jc
from tan.core import probe_regs as pr
from tan.core import ram_preflight as rp
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER,
    POST_TARGET_CRASH,
    PRE_TARGET_CRASH,
    PRE_TARGET_CRASH_STDERR,
)

ERR = PRE_TARGET_CRASH_STDERR


def test_the_bench_crash_touched_no_target():
    assert jc.crash_stage(PRE_TARGET_CRASH, 139, ERR) == jc.BEFORE_TARGET
    assert jc.crashed_before_target(PRE_TARGET_CRASH, 134, ERR)
    assert jc.crashed_before_target(PRE_TARGET_CRASH, -11)


def test_a_crash_after_si_swd_reached_the_target():
    assert jc.crash_stage(POST_TARGET_CRASH, 139, ERR) == jc.AFTER_TARGET


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("", ""),  # nothing printed: the output may simply be lost
        ("S/N: 600000000\n", ""),  # no proof JLinkExe processed the script
        (PRE_TARGET_CRASH + "J-Link>exec InhibitConnectRetries = 1\n", ""),  # unknown command
        (PRE_TARGET_CRASH + "Connecting to target via SWD\n", ""),
        (PRE_TARGET_CRASH + "Found SW-DP with ID 0x4C013477\n", ""),
        (PRE_TARGET_CRASH + "Cannot connect to target.\n", ""),
        (PRE_TARGET_CRASH, "AP[0]: Core found\n"),  # target access shown on stderr
        # The last line must be a complete emulator-open line.
        (PRE_TARGET_CRASH + "License(s): RDI,Fl", ""),
        (PRE_TARGET_CRASH + "J-Link>si SWD\n", ""),
        (PRE_TARGET_CRASH.split("Connecting to J-Link")[0], ""),  # ends on the select echo
        # tan-cli#1693: no echo of tan's first line, and a prompt that is not at a line start.
        (PRE_TARGET_CRASH.replace("J-Link>exec DisableAutoUpdateFW\n", ""), ""),
        ("Processing script file...\nS/N: 600000000\n", ""),
        (PRE_TARGET_CRASH.replace("S/N:", "Licens J-Link>connect\nS/N:"), ""),
    ],
)
def test_a_crash_tan_cannot_place_counts_as_after_target(stdout, stderr):
    assert jc.crash_stage(stdout, 139, stderr) == jc.AFTER_TARGET


@pytest.mark.parametrize(
    "tail",
    ["License(s): RDI,FlashBP,FlashDL,JFlash,GDB\n", "USB speed mode: High speed (480 MBit/s)\n",
     "VTref=1.780V\n"],
)
def test_a_crash_on_a_later_complete_emulator_open_line_is_still_before_target(tail):
    assert jc.crash_stage(PRE_TARGET_CRASH + tail, 139) == jc.BEFORE_TARGET


def test_without_select_emu_the_same_crash_follows_si_swd_and_counts_as_after_target():
    """No `jlink_serial`: J-Link opens the emulator on `si SWD`, so the open is echoed
    after a target command and the crash is not placed before the target."""
    stdout = PRE_TARGET_CRASH.replace(
        "J-Link>SelectEmuBySN 000600000000\n", "J-Link>si SWD\n"
    )
    assert jc.crash_stage(stdout, 139, ERR) == jc.AFTER_TARGET


def test_no_crash_has_no_stage():
    assert jc.crash_stage(PRE_TARGET_CRASH, 0) is None
    assert jc.crash_stage(PRE_TARGET_CRASH, 1) is None
    assert jc.crash_stage(PRE_TARGET_CRASH, 7) is None  # the wrapper's own exit, not a signal


def test_wrapper_exit_7_counts_as_a_crashed_last_attempt():
    assert jc.last_attempt_crashed(7) and jc.last_attempt_crashed(139)
    assert not jc.last_attempt_crashed(96) and not jc.last_attempt_crashed(1)


@pytest.mark.parametrize("returncode,is_crash", [
    (0xC0000005, True), (0xC0000005 - (1 << 32), True), (0xC0000374, True), (0xE06D7363, True),
    (0xC000013A, False),  # Ctrl-C
    (0xC0000135, False),  # a missing DLL: it never ran
    (1, False), (-1, False),
])
def test_windows_crash_statuses(returncode, is_crash):
    assert jc.crashed(returncode) is is_crash and jc.last_attempt_crashed(returncode) is is_crash


def test_a_windows_crash_is_printed_in_hex():
    msg = jc.crash_refusal("load", 0xC0000005, jc.AFTER_TARGET, 1, None, before_load=False)
    assert "rc=0xC0000005" in msg


def test_the_crash_refusal_names_rc_stage_and_transcript_and_gives_no_wiring_advice():
    msg = jc.crash_refusal("preflight", 139, jc.BEFORE_TARGET, 3, "/b/flash-logs/x.log",
                           before_load=True)
    assert "rc=139" in msg and "before any target command ran" in msg
    assert "3 attempt(s)" in msg and "J-Link transcript: /b/flash-logs/x.log" in msg
    assert "A crash says nothing about the wiring" in msg
    assert "Check" not in msg and "SW-DP IDR" not in msg
    assert "Nothing was loaded" in msg
    after = jc.crash_refusal("load", 134, jc.AFTER_TARGET, 1, None, before_load=False)
    assert "rc=134" in after and "after the session reached the target" in after
    assert "transcript: not saved" in after and "Nothing was loaded" not in after
    wrapper = jc.crash_refusal("preflight", 7, None, 1, None, before_load=True)
    assert "wrapper exit 7" in wrapper and "rc=7" not in wrapper


# -- Windows (tan-cli#1694) -------------------------------------------------

_WINDOWS_CRASHES = [0xC0000005, 0xC0000374, 0xC0000409, 0xC000001D, 0xC00000FD, 0xC0000602,
                    0xE06D7363]


@pytest.mark.parametrize("status", _WINDOWS_CRASHES)
def test_a_windows_crash_status_is_a_crash_unsigned_and_signed(status):
    assert jc.crashed(status) and jc.crashed(status - (1 << 32))
    assert jc.windows_crash_status(status - (1 << 32)) == status


@pytest.mark.parametrize(
    "status",
    [
        0xC000013A,  # stopped with Ctrl-C
        0xC0000135, 0xC0000139, 0xC0000142, 0xC000007B,  # Windows could not load it
        0xC0000022, 0xC0000017, 0xC000012D,  # access denied, no memory
        0x40010004, 0x80000005,  # not of error severity
        0xFFFFFFFF, 0xFFFFFFFE,  # exit(-1), exit(-2)
        0x1C0000005,  # not a 32-bit status
    ],
)
def test_other_windows_statuses_are_no_crash(status):
    assert not jc.crashed(status)


@pytest.mark.parametrize("rc", [0xC0000005, 0xC0000005 - (1 << 32)])
def test_a_windows_crash_is_placed_by_the_same_strict_rule(rc):
    """Only a transcript that proves no target command ran lets a load run again."""
    crlf = PRE_TARGET_CRASH.replace("\n", "\r\n")
    assert jc.crashed_before_target(PRE_TARGET_CRASH, rc) and jc.crashed_before_target(crlf, rc)
    for stdout in (POST_TARGET_CRASH, "", PRE_TARGET_CRASH + "License(s): RDI,Fl",
                   PRE_TARGET_CRASH + "J-Link>loadbin a.bin 0x0 noreset\n"):
        assert not jc.crashed_before_target(stdout, rc)
        assert jc.crash_stage(stdout, rc) == jc.AFTER_TARGET


@pytest.mark.parametrize("rc", [0xC0000005, 0xC0000005 - (1 << 32)])
def test_the_refusal_names_a_windows_status_in_hex(rc):
    msg = jc.crash_refusal("preflight", rc, jc.AFTER_TARGET, 3, None, before_load=True)
    assert "(rc=0xC0000005)" in msg


@pytest.mark.parametrize(
    ("rc", "text"),
    [
        (0xC0000005, "crashed (exit 0xC0000005)"),
        (0xC0000005 - (1 << 32), "crashed (exit 0xC0000005)"),
        (0xC0000135, "exited abnormally (exit 0xC0000135)"),
        (134, "crashed (exit 134)"), (-11, "crashed (exit -11)"),
        (1, "exited abnormally (exit 1)"), (-1, "exited abnormally (exit -1)"),
    ],
)
def test_probe_regs_words_an_exit_by_the_same_rule(rc, text):
    assert pr.abnormal_exit(PRE_TARGET_CRASH, rc) == text


def test_probe_regs_does_not_retry_a_script_that_was_never_written():
    """JLinkExe did not start, so nothing crashed."""
    assert not pr.crashed_before_target("\ncould not write the J-Link Commander script: no space\n")


# -- the preflight decision ------------------------------------------------


@pytest.mark.parametrize("stdout", [PRE_TARGET_CRASH, POST_TARGET_CRASH])
def test_every_preflight_crash_is_retried(stdout):
    """Before or after target access, under the wrapper or not: the preflight writes
    nothing and the wrapper refuses to retry it."""
    assert rp.preflight_retryable(f"{stdout}\n{ERR}", 139)


def test_the_wrapper_stop_codes_and_another_boards_id_still_stop():
    assert not rp.preflight_retryable(PRE_TARGET_CRASH, 96)
    assert not rp.preflight_retryable(PRE_TARGET_CRASH, 7)
    other = CONNECTED_BANNER.replace("0x4C013477", "0x0BE12477")
    assert not rp.preflight_retryable(other, 139)
