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
        ("RESULT PASSED", None),
        ("XRESULT FAIL", None),
        ("result fail", None),
        ("note: RESULT FAIL later in the line", None),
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
