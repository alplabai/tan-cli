# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1643: the RESULT PASS / RESULT FAIL convention a RAM-run console ends with."""
from __future__ import annotations

import pytest

from tan.core.console_verdict import console_result, line_verdict


@pytest.mark.parametrize(
    ("line", "verdict"),
    [
        ("RESULT PASS", "pass"),
        ("RESULT PASS 215 cycles/inference", "pass"),
        ("RESULT PASS: 0.42 mJ/inference", "pass"),
        ("  RESULT FAIL: 1 self-check failure(s), 0 DWT stall(s)\r", "fail"),
        ("RESULT FAIL", "fail"),
        # Tagged verdicts, verbatim from alp-sdk examples on dev.
        ("[se] RESULT FAIL: optiga_trust_m_init -> -5", "fail"),
        ("[se] RESULT PASS: Trust M probe and Coprocessor UID read work", "pass"),
        ("[snd] RESULT FAIL: bring-up step 3", "fail"),
        ("f2: RESULT FAIL (no buffer)", "fail"),
        ("[i2s] RESULT FAIL: device not ready", "fail"),
        ("[evkdemo] ENCODER: RESULT PASS -- the pads toggled AND CNTR moved.", "pass"),
        ("RESULT PASSED", None),
        ("XRESULT FAIL", None),
        ("[se] RESULT FAILED", None),
        ("result fail", None),
        ("the check printed RESULT FAIL earlier", None),
        ("[a] [b] RESULT FAIL", None),
        # Deferred Zephyr log lines are not verdicts (documented: use printk).
        ("[00:00:01.000,000] <inf> app: RESULT FAIL: x", None),
        ("<err> app: RESULT FAIL: x", None),
        ("", None),
    ],
)
def test_one_line(line, verdict):
    assert line_verdict(line) == verdict


def test_the_bench_console_of_the_issue_is_a_fail():
    text = (
        "*** Booting Zephyr OS ***\r\nbench: 10 runs\r\n"
        "RESULT FAIL: 1 self-check failure(s), 0 DWT stall(s)\r\n"
    )
    assert console_result(text) == (
        "fail", "RESULT FAIL: 1 self-check failure(s), 0 DWT stall(s)"
    )


def test_a_fail_anywhere_wins_over_a_later_pass():
    assert console_result("RESULT FAIL: a\nRESULT PASS\n") == ("fail", "RESULT FAIL: a")


def test_pass_is_the_last_pass_line_and_no_verdict_is_none():
    assert console_result("RESULT PASS 1\nmore\nRESULT PASS 2\n") == ("pass", "RESULT PASS 2")
    assert console_result("hello\r\nworld\n") == (None, None)
    assert console_result("") == (None, None)
