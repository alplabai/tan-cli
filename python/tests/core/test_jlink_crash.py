# SPDX-License-Identifier: Apache-2.0
"""`tan.core.jlink_crash`: placing a JLinkExe crash before or after target access, on
the bench's own transcripts (tan-cli#1639)."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import jlink_crash as jc
from tan.core import jlink_session as js
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER,
    POST_TARGET_CRASH,
    PRE_TARGET_CRASH,
    PRE_TARGET_CRASH_STDERR,
)

ERR = PRE_TARGET_CRASH_STDERR


def test_the_bench_crash_touched_no_target():
    assert jc.crash_stage(PRE_TARGET_CRASH, 139, ERR) == jc.BEFORE_TARGET
    assert jc.crash_stage(PRE_TARGET_CRASH, 134, ERR) == jc.BEFORE_TARGET
    assert jc.crash_stage(PRE_TARGET_CRASH, -11) == jc.BEFORE_TARGET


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


@pytest.mark.parametrize("stdout,stderr,hung", [
    (PRE_TARGET_CRASH, "", True),
    (PRE_TARGET_CRASH.split("Connecting to J-Link")[0], "", True),  # it never opened the probe
    (PRE_TARGET_CRASH.split("J-Link Command File")[0], "", True),
    (POST_TARGET_CRASH, "", False), (CONNECTED_BANNER, "", False),
    (PRE_TARGET_CRASH + "J-Link>loadbin a.bin 0x0 noreset\n", "", False),
    (PRE_TARGET_CRASH + "Licens J-Link>connect\n", "", False),
    (PRE_TARGET_CRASH, "AP[0]: Core found\n", False),
    ("", "", False),  # a wrapper may hold the output back
    ("", "jlink-run: waiting for the probe\n", False),
])
def test_what_looks_like_a_hang_before_the_target(stdout, stderr, hung):
    assert jc.no_sign_of_the_target(stdout, stderr) is hung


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
    for stdout in (PRE_TARGET_CRASH, crlf):
        assert jc.crash_stage(stdout, rc) == jc.BEFORE_TARGET
    for stdout in (POST_TARGET_CRASH, "", PRE_TARGET_CRASH + "License(s): RDI,Fl",
                   PRE_TARGET_CRASH + "J-Link>loadbin a.bin 0x0 noreset\n"):
        assert jc.crash_stage(stdout, rc) == jc.AFTER_TARGET


@pytest.mark.parametrize("rc", [0xC0000005, 0xC0000005 - (1 << 32)])
def test_the_refusal_names_a_windows_status_in_hex(rc):
    msg = jc.crash_refusal("preflight", rc, jc.AFTER_TARGET, 3, None, before_load=True)
    assert "(rc=0xC0000005)" in msg


@pytest.mark.parametrize(
    ("rc", "is_crash", "text"),
    [
        (0xC0000005, True, "exit 0xC0000005"),
        (0xC0000005 - (1 << 32), True, "exit 0xC0000005"),
        (0xC0000135, False, "exit 0xC0000135"),
        (134, True, "exit 134"), (-11, True, "exit -11"),
        (1, False, "exit 1"), (-1, False, "exit -1"),
    ],
)
def test_the_session_module_judges_and_words_an_exit_by_the_same_rule(rc, is_crash, text):
    outcome = js.classify(PRE_TARGET_CRASH, "", rc)
    assert (outcome is js.Outcome.CRASHED_BEFORE_TARGET) is is_crash
    assert js.exit_text(rc) == text


def test_a_script_that_was_never_written_is_no_crash_and_not_repeated():
    """JLinkExe did not start, so nothing crashed."""
    outcome = js.classify("", "could not spawn: cannot write its script file: no space", -1,
                          started=False)
    assert outcome is js.Outcome.JLINK_NOT_STARTED
    assert all(outcome not in js._REPEAT[kind] for kind in js.Kind)


# -- the preflight decision ------------------------------------------------


@pytest.mark.parametrize("stdout", [PRE_TARGET_CRASH, POST_TARGET_CRASH])
def test_every_preflight_crash_is_retried(stdout):
    """Before or after target access, under the wrapper or not: the preflight has no
    `connect` and writes nothing. A session with a `connect` is repeated only before it."""
    outcome = js.classify(stdout, ERR, 139)
    assert js.next_step(js.Kind.IDENTIFY, outcome, 1) is js.Step.RETRY
    again = js.Step.RETRY if stdout is PRE_TARGET_CRASH else js.Step.STOP
    assert js.next_step(js.Kind.READ, outcome, 1, connects=True) is again
    assert js.next_step(js.Kind.RAM_LOAD, outcome, 1, connects=True) is again


def test_a_wrapper_refusal_and_another_boards_id_still_stop():
    refused = js.classify(PRE_TARGET_CRASH, ERR, 96)
    assert js.next_step(js.Kind.IDENTIFY, refused, 1) is js.Step.STOP
    other = CONNECTED_BANNER.replace("0x4C013477", "0x0BE12477")
    outcome, identity = js.classify(other, ERR, 139), js.identity_in(js.read(other), "0x4C013477")
    assert identity is js.Identity.WRONG_CHIP
    assert js.next_step(js.Kind.IDENTIFY, outcome, 1, identity=identity) is js.Step.STOP


# -- several starts in one output ------------------------------------------


SECOND = "SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)\n"


@pytest.mark.parametrize("head,starts", [
    ("", 1),
    ("wrapper: using V9.74\n", 1),  # a wrapper's own words
    ("J-Link>exec DisableAutoUpdateFW\nS/N: 600000000\n", 1),  # nothing of the target
    ("AP[0]: Core found\n", 2),
    ("CPUID register: 0x411FD220\n", 2),
    ("J-Link>halt\n", 2),
])
def test_target_output_before_the_first_start_line_is_a_start_of_its_own(head, starts):
    assert js.read(head + SECOND).starts == starts
    assert js.read(head + SECOND + SECOND).starts == starts + 1
    assert js.read(head).starts == 1


def test_no_recorded_session_has_target_output_before_its_first_line():
    recorded = [p for p in Path(__file__).resolve().parents[1].joinpath("fixtures").rglob("*.txt")
                if "jlink" in str(p) and "PROVENANCE" not in p.name]
    texts = {p.name: p.read_text(encoding="utf-8", errors="replace") for p in recorded}
    whole = {n: t for n, t in texts.items() if "J-Link Commander V" in t}
    assert len(whole) > 20
    assert {n: js.read(t).starts for n, t in whole.items()} == dict.fromkeys(whole, 1)


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_a_first_start_that_could_not_open_the_probe_is_not_dropped(version):
    """J-Link goes on with the script then (docs/setools.md)."""
    recorded = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts" / version
    busy = (recorded / "probe-busy.txt").read_text(encoding="utf-8")
    good = (recorded / "connect.txt").read_text(encoding="utf-8")
    assert "Connecting to J-Link ...FAILED" in busy
    assert jc.last_start(busy + good) == busy + good and js.read(busy + good).starts == 2
