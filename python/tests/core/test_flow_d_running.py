# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: what tan's own reads after the reset say about a program that crashes or restarts."""
from __future__ import annotations

import pytest

from tan.core.flow_d_running import NEW, OTHER, UNKNOWN, look_again
from tan.core.flow_d_uptime import UptimeProbe, uptime_evidence, uptime_restarts

#: Measured on an E1M-AEN803: a program that resets itself all the time.
FALLS_TWICE = [0x1DB1, 0xA29, 0x2261, 0xED9]
PROBE = UptimeProbe(0x20000000, 8, 10000)


def _block(first="0x01110001", **kw):
    return {"coreRunning": True, "resetConfirmedBy": "dhcsr", "bootProbe": {"dhcsr": first}, **kw}


@pytest.mark.parametrize("ticks, restarts", [
    (FALLS_TWICE, True),
    ([1, 2, 3, 4], False), ([5, 5, 5, 5], False), ([], False),
    # The reset that tan sent took effect after the first read.
    ([0x99999, 10, 6010, 12010], False), ([10, 6010, 5, 6005], False),
    # A 32-bit word that wraps, and two words read at different times.
    ([0xFFFFFFF0, 5, 0xFFFFFFF0, 5], False), ([0x1FFFFFFF0, 0x100000005, 0x1FFFFFFF0, 6], False),
    # No answer.
    ([0xFFFFFFFFFFFFFFFF, 5, 0xFFFFFFFFFFFFFFFF, 5], False)])
def test_only_a_counter_that_falls_two_times_is_a_restart(ticks, restarts):
    assert uptime_restarts(ticks) is restarts
    text = "\n".join(f"20000000 = {t & 0xFFFFFFFF:08X} {t >> 32:08X}" for t in ticks)
    assert uptime_evidence(text, PROBE, 20.0)[0]["restarted"] is restarts


@pytest.mark.parametrize("runs, state", [(NEW, "reset-again"), (UNKNOWN, None), (OTHER, None)])
def test_the_counter_counts_only_for_the_new_program(runs, state):
    """At the address of the counter, another program can have any other variable."""
    block = _block(runningProgram=runs)
    block["bootProbe"]["uptime"] = {
        "symbol": "curr_tick", "ticks": [f"0x{t:X}" for t in FALLS_TWICE], "restarted": True}
    look_again(block, [[0x01110001]])
    assert block.get("coreState") == state and block["coreRunning"] is True
    if state:
        assert block["resetNote"] == (
            "A reset happened, but the tick counter curr_tick started again more than one time "
            "(0x1DB1, 0xA29, 0x2261, 0xED9), so the program may keep restarting, or it wakes from a "
            "deep sleep.")


@pytest.mark.parametrize("sessions", [[], [[0x03110001, 0x03110001]], [[0x01110001]]])
def test_lockup_in_the_boot_check_counts_when_later_reads_do_not_have_it(sessions):
    block = _block("0x03190001")
    look_again(block, sessions)
    assert (block["coreState"], block["coreRunning"]) == ("locked-up", False)
    assert "the boot check shows DHCSR 0x03190001, S_LOCKUP set" in block["resetNote"]


def test_no_answer_in_the_boot_check_is_no_lockup():
    block = _block("0xFFFFFFFF")
    look_again(block, [[0x01110001]])
    assert "coreState" not in block
