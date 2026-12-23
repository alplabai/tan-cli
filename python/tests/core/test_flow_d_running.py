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
    # A read that failed.
    ([0x1000, 0, 0x3000, 0], False), ([0x1000, 0, 0x2000, 0x800], False),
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


@pytest.mark.parametrize("first, end, sessions, ticks, state", [
    # The previous program: the reset that tan sent took effect after the first read.
    ("0x01190001", "0x03110001", [[0x01110001, 0x01110001]], {}, None),
    ("0x03190001", "0x01110001", [[0x01110001, 0x01110001]], {}, None),
    ("0x03190001", None, [[0x03110001]], {}, None),  # one value can be that of tan's reset
    # The new one: a later read shows it too, or the core was reset once more.
    ("0x01110001", "0x01190001", [], {}, "locked-up"),
    ("0x01190001", "0x01190001", [], {}, "locked-up"),
    ("0x01190001", "0x03110001", [[0x01190001]], {}, "locked-up"),
    ("0x03190001", "0x03110001", [], {}, "locked-up"),
    ("0x03190001", "0x01110001", [[0x03110001, 0x03110001]], {}, "locked-up"),  # measured
    ("0x01190001", "0x01110001", [], {"restarted"}, "locked-up"),
    # No lockup.
    ("0x03110001", "0x03110001", [], {}, "reset-again"),
    ("0x01110001", "0x03110001", [], {}, None),
    ("0xFFFFFFFF", "0xFFFFFFFF", [[0x01110001]], {}, None)])
def test_a_lockup_in_the_first_read_can_be_of_the_previous_program(
        first, end, sessions, ticks, state):
    block = _block(first, runningProgram=NEW)
    block["bootProbe"].update(dhcsrEnd=end, uptime={"restarted": ticks})
    look_again(block, sessions)
    assert block.get("coreState") == state and block["coreRunning"] is (state != "locked-up")
    if state == "locked-up":
        assert "S_LOCKUP set: the core was in lockup" in block["resetNote"]
