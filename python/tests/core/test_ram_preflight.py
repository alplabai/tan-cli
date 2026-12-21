# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1639 / #1640: which read-only `--ram` session failures retry, and the RAM-run
wording of a DPIDR-preflight refusal. Pure; no J-Link."""
from __future__ import annotations

import pytest

from tan.core import ram_preflight as rp

#: The wrapper's line from the 2026-12-20 bench run (E1M-AEN803 M55-HE, tan 0.9.0-rc2).
CRASH = (
    "JLinkExe crashed (rc=139) on attempt 1/3 -- this invocation carries a write operation, "
    "refusing to retry a write, surfacing rc=139\n"
)


@pytest.mark.parametrize("rc", [139, 134, 135, -11, -6])
def test_a_signal_death_is_a_crash(rc):
    assert rp.crashed(rc)


@pytest.mark.parametrize("rc", [0, 1, 2, 96, 128, 160, 255, -1])
def test_an_ordinary_exit_is_not_a_crash(rc):
    assert not rp.crashed(rc)


#: SEGGER's wording for a probe still re-enumerating (tan-cli#312, rc3 bench).
REENUMERATING = "Connecting to J-Link ...FAILED: Cannot connect to the probe/programmer.\n"
#: A banner that got as far as naming the M55-HP's access port before JLinkExe died.
HP_BANNER = "AP[2] (APAddr 0x00200000): AHB-AP (IDR: 0x34770008)\nAP[2]: Core found\n"
HE_BANNER = "AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n"


def test_the_core_check_retries_only_on_a_crash():
    assert rp.core_check_retryable(CRASH, 139)
    assert rp.core_check_retryable(HE_BANNER + CRASH, 139)
    assert not rp.core_check_retryable(CRASH, 1)
    assert not rp.core_check_retryable("", 0)
    assert not rp.core_check_retryable(CRASH, 96)


def test_a_crashed_core_check_that_already_named_the_hp_is_not_retried():
    assert not rp.core_check_retryable(HP_BANNER + CRASH, 139)
    assert not rp.core_check_retryable(HP_BANNER, -11)


@pytest.mark.parametrize(
    ("text", "rc", "retry"),
    [
        (CRASH, 139, True),  # the crash, with no SW-DP ID in what it printed
        ("", -11, True),
        ("", 0, True),  # silent
        ("some unrecognised probe banner\n", 0, True),  # the issue's second shape
        # ANY SW-DP ID means another board answered: never retried, crash or not --
        # the GD32 bridge (0x0BE12477) shares the AEN probes' serial on the board farm.
        ("Found SW-DP with ID 0x0BE12477\n", 139, False),
        ("Found SW-DP with ID 0x0BE12477\n" + CRASH, -11, False),
        ("Found SW-DP with ID 0x0BE12477\n", 0, False),
        # The board-farm wrapper's refusals stand: 96 "wrong board, stop", 7 "every
        # attempt crashed" -- even with a re-enumerating probe in the output.
        ("TAN_PROBE_ISOLATED_USB_PATH=3-4.1\n", 96, False),
        ("", 7, False),
        (REENUMERATING, 96, False),
        (REENUMERATING, 7, False),
        # The probe still re-enumerating is retried whatever the exit status.
        (REENUMERATING, 1, True),
        (REENUMERATING, 0, True),
        # Any other non-zero exit stands.
        ("", 1, False),
        ("InitTarget() end\nCannot connect to target.\n", 1, False),  # wiring
        ("InitTarget() end\nCannot connect to target.\n", 0, False),
        (REENUMERATING + "Cannot connect to target.\n", 1, False),
        ("Cannot connect to J-Link.\n", 1, False),  # a refused serial
    ],
)
def test_which_preflight_failures_retry(text, rc, retry):
    assert rp.preflight_retryable(text, rc) is retry


@pytest.mark.parametrize(
    ("text", "rc", "retry"),
    [
        # The wrapper refuses to retry the preflight ("refusing to retry a write"), so
        # tan retries every crash; it only stops on the wrapper's own 7 and 96.
        (CRASH, 139, True),
        ("", 134, True),
        ("", 7, False),
        ("some unrecognised probe banner\n", 0, True),
        ("", 0, True),
        (REENUMERATING, 1, True),
        ("Found SW-DP with ID 0x0BE12477\n", 0, False),
        ("TAN_PROBE_ISOLATED_USB_PATH=3-4.1\n", 96, False),
    ],
)
def test_tan_retries_a_preflight_crash_itself(text, rc, retry):
    assert rp.preflight_retryable(text, rc) is retry


@pytest.mark.parametrize(
    ("env", "wrapped"),
    [
        ({}, False),
        ({"TAN_JLINK_WRAPPER": "/opt/bench/bin/JLinkExe"}, True),
        ({"JLINK_RUN_PLACE": "e1m-aen-evk-01"}, True),
        ({"TAN_JLINK_WRAPPER": "", "JLINK_RUN_PLACE": ""}, False),
    ],
)
def test_the_wrapper_is_detected(env, wrapped):
    assert rp.wrapper_in_use(env) is wrapped


def test_retry_read_only_stops_on_the_first_non_retryable_result():
    slept: list[float] = []
    results = rp.retry_read_only(
        lambda n: ("fail", n) if n < 2 else ("ok", n), lambda r: r[0] == "fail",
        sleep=slept.append,
    )
    assert results == [("fail", 1), ("ok", 2)]
    assert slept == [rp.RETRY_DELAY_S]


def test_retry_read_only_is_bounded():
    calls: list[int] = []
    results = rp.retry_read_only(
        lambda n: calls.append(n) or n, lambda _r: True, sleep=lambda _s: None
    )
    assert calls == [1, 2, 3] == results
    assert rp.READ_ONLY_ATTEMPTS == 3


def test_retry_read_only_never_sleeps_after_the_last_attempt():
    slept: list[float] = []
    rp.retry_read_only(lambda n: n, lambda _r: True, sleep=slept.append, limit=2, delay_s=0.5)
    assert slept == [0.5]


def test_flow_d_wording_is_unchanged():
    words = rp.flow_d_wording("alif_mram_jlink", writes_mram=True)
    assert (words.prefix, words.verb, words.onto) == ("alif_mram_jlink: ", "write MRAM", "write MRAM to")
    assert words.selection.startswith("Check the probe selection (flash_args.jlink_serial)")
    assert "CLONED serial" in words.wrong_board
    assert rp.flow_d_wording("other", writes_mram=False).verb == "write"


@pytest.mark.parametrize(
    ("kw", "must", "must_not"),
    [
        ({"probe_usb_path": "3-4.2", "probe_serial": None, "manifest_serial": "000603000869"},
         "USB port 3-4.2 (--probe-usb-path)", "jlink_serial"),
        ({"probe_usb_path": None, "probe_serial": "123", "manifest_serial": "000603000869"},
         "serial 123 (--probe-serial)", "flash_args.jlink_serial"),
        ({"probe_usb_path": None, "probe_serial": None, "manifest_serial": "000603000869"},
         "serial 000603000869 (flash_args.jlink_serial)", "--probe-serial"),
        ({"probe_usb_path": None, "probe_serial": None, "manifest_serial": None},
         "No probe was selected", "jlink_serial is unset the script"),
    ],
)
def test_ram_run_wording_names_the_selector_in_use(kw, must, must_not):
    words = rp.ram_run_wording(**kw)
    assert words.prefix == ""
    assert "MRAM" not in words.verb + words.onto
    assert "RAM" in words.verb
    assert must in words.selection
    assert must_not not in words.selection
    assert "MRAM" not in words.selection + words.wrong_board
