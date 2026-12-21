# SPDX-License-Identifier: Apache-2.0
"""`tan.core.jlink_crash`: placing a JLinkExe crash before or after target access, on
the bench's own transcripts (tan-cli#1639)."""
from __future__ import annotations

import pytest

from tan.core import jlink_crash as jc
from tan.core import ram_preflight as rp
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER,
    POST_TARGET_CRASH,
    PRE_TARGET_CRASH,
    PRE_TARGET_CRASH_STDERR,
)

PRE = f"{PRE_TARGET_CRASH}\n{PRE_TARGET_CRASH_STDERR}"


def test_the_bench_crash_touched_no_target():
    assert jc.crash_stage(PRE, 139) == jc.BEFORE_TARGET
    assert jc.crashed_before_target(PRE, 134)
    assert jc.crashed_before_target(PRE, -11)


def test_a_crash_after_si_swd_reached_the_target():
    assert jc.crash_stage(POST_TARGET_CRASH, 139) == jc.AFTER_TARGET


@pytest.mark.parametrize(
    "text",
    [
        "",  # nothing printed: the output may simply be lost
        "S/N: 600000000\n",  # no proof JLinkExe processed the script
        PRE_TARGET_CRASH + "J-Link>exec InhibitConnectRetries = 1\n",  # an unknown command
        PRE_TARGET_CRASH + "Connecting to target via SWD\n",
        PRE_TARGET_CRASH + "Found SW-DP with ID 0x4C013477\n",
        PRE_TARGET_CRASH + "Cannot connect to target.\n",
        PRE_TARGET_CRASH + "AP[0]: Core found\n",
    ],
)
def test_a_crash_tan_cannot_place_counts_as_after_target(text):
    assert jc.crash_stage(text, 139) == jc.AFTER_TARGET


def test_no_crash_has_no_stage():
    assert jc.crash_stage(PRE, 0) is None
    assert jc.crash_stage(PRE, 1) is None
    assert jc.crash_stage(PRE, 7) is None  # the wrapper's own exit, not a signal


def test_wrapper_exit_7_counts_as_a_crashed_last_attempt():
    assert jc.last_attempt_crashed(7) and jc.last_attempt_crashed(139)
    assert not jc.last_attempt_crashed(96) and not jc.last_attempt_crashed(1)


def test_the_crash_refusal_names_rc_stage_and_transcript_and_no_wiring():
    msg = jc.crash_refusal("preflight", 139, jc.BEFORE_TARGET, 3, "/b/flash-logs/x.log")
    assert "rc=139" in msg and "before any target command ran" in msg
    assert "3 attempt(s)" in msg and "J-Link transcript: /b/flash-logs/x.log" in msg
    assert "wiring" not in msg.replace("not a wiring", "")
    assert "SW-DP IDR" not in msg
    after = jc.crash_refusal("preflight", 134, jc.AFTER_TARGET, 1, None)
    assert "rc=134" in after and "after the session reached the target" in after
    assert "transcript: not saved" in after
    wrapper = jc.crash_refusal("preflight", 7, None, 1, None)
    assert "wrapper exit 7" in wrapper and "rc=7" not in wrapper


# -- the preflight decision ------------------------------------------------


def test_under_the_wrapper_a_pre_target_preflight_crash_is_tans_to_retry():
    assert rp.preflight_retryable(PRE, 139, wrapped=True)
    assert rp.preflight_retryable(PRE, 139, wrapped=False)


def test_under_the_wrapper_a_post_target_preflight_crash_stays_the_wrappers():
    assert not rp.preflight_retryable(POST_TARGET_CRASH, 139, wrapped=True)
    assert rp.preflight_retryable(POST_TARGET_CRASH, 139, wrapped=False)


def test_the_wrapper_stop_codes_and_another_boards_id_still_stop():
    assert not rp.preflight_retryable(PRE, 96, wrapped=True)
    assert not rp.preflight_retryable(PRE, 7, wrapped=True)
    other = CONNECTED_BANNER.replace("0x4C013477", "0x0BE12477")
    assert not rp.preflight_retryable(other, 139, wrapped=False)
