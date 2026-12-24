# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: signals at random moments of a whole `tan flash`, with real processes. Whatever
the moment is, J-Link writes all of it once, and the next flash ends well without a question. The
moments come from a fixed seed; `TAN_TEST_SIGNAL_RUNS` and `TAN_TEST_SIGNAL_SEED` change them."""
from __future__ import annotations

import os
import random
import signal
import time

import pytest

from tests.commands.detached_jlink import PROGRAMS, PYTHON, WAIT_S, posix, until
from tests.commands.test_flash_detached import Flash, _codes

RUNS = int(os.environ.get("TAN_TEST_SIGNAL_RUNS", "8"))
SEED = os.environ.get("TAN_TEST_SIGNAL_SEED", "1731")
#: Ctrl-C reaches the whole group of the terminal, so also a J-Link that reads.
HOW = ("ctrl-c", "term", "hup", "kill")
#: tan says one of these for as long as the first J-Link runs.
FOR_A_MOMENT = {"flash.jlink-still-running", "flash.probe-busy"}


def _send(flash, number: int, group: bool) -> None:
    try:
        (os.killpg if group else os.kill)(flash.tan.pid, number)
    except ProcessLookupError:
        pass  # tan has ended already


def _disturb(flash, how: str, dice: random.Random) -> None:
    if how == "ctrl-c":
        for _ in range(dice.randint(1, 4)):
            _send(flash, signal.SIGINT, True)
            time.sleep(dice.choice([0, dice.uniform(0, 0.4)]))
        return
    number = {"term": signal.SIGTERM, "hup": signal.SIGHUP, "kill": signal.SIGKILL}[how]
    _send(flash, number, how == "hup" or dice.random() < 0.3 and how == "term")


def _writes_one_after_the_other(flash) -> bool:
    """One write of the last run, and at most one of the first, which had come to its end before."""
    first, second = (["start", "end"] * n for n in (1, 2))
    return flash.lines("writes") in (first, second)


@posix
@pytest.mark.parametrize("n", range(RUNS))
def test_a_signal_at_any_moment(tmp_path, n):
    dice = random.Random(f"{SEED}-{n}")
    # All eight pairs come in turn, so that a small number of runs has each of them.
    what, how = ("write", "raw")[n % 2], HOW[n // 2 % 4]
    direct, moment = n // 8 % 2 == (n % 2), dice.uniform(0.3, 3.0)
    flash = Flash(tmp_path)
    flash.what = what
    (tmp_path / "go").write_text("0.4")  # so long the write stays in the middle
    if direct:
        (tmp_path / "direct").touch()
        fake = PROGRAMS / "fake_board_jlink.py"
        (tmp_path / "JLinkExe").write_text(
            f'#!/bin/sh\nexec "{PYTHON}" "{fake}" "{tmp_path}" "$@"\n', encoding="utf-8")
    flash.start(start_new_session=True)
    until(lambda: flash.lines("sessions") or flash.tan.poll() is not None, "the first J-Link")
    time.sleep(moment - 0.3)
    _disturb(flash, how, dice)
    case = f"{what} {how} direct={direct} after {moment:.2f}s, J-Link: {flash.kinds()}"
    flash.tan.wait(WAIT_S)

    end, codes, refused = time.monotonic() + WAIT_S, [], 0
    while True:
        code, envelope = flash.again()
        codes = _codes(envelope)
        if not FOR_A_MOMENT & {*codes}:
            break
        message = envelope["data"]["entries"][0]["message"]
        assert "--old-data" not in message, (case, message)
        assert time.monotonic() < end, (case, message)
        refused += 1
        time.sleep(0.2)
    assert code == 0, (case, refused, envelope)
    assert _writes_one_after_the_other(flash), (case, flash.lines("writes"))
    assert not [line for line in flash.lines("signals") if line.startswith("write")], case
    flash.complete()
    assert not any(r["jlinkMayRun"] or "session" in r for r in flash.records()), case
