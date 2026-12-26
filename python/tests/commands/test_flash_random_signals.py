# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: signals at random moments of a whole `tan flash`, with real processes. Whatever
the moment is, J-Link writes all of it once, no session starts while the probe can restart, tan says
no less than the danger, and the next flash ends well. The moments come from a fixed seed;
`TAN_TEST_SIGNAL_RUNS` and `TAN_TEST_SIGNAL_SEED` change them."""
from __future__ import annotations

import os
import random
import re
import signal
import sys
import time

import pytest

from tests.commands.detached_jlink import PROGRAMS, PYTHON, WAIT_S, posix, until
from tests.commands.test_flash_detached import COUNT, Flash, _codes

RUNS = int(os.environ.get("TAN_TEST_SIGNAL_RUNS", "8"))
SEED = os.environ.get("TAN_TEST_SIGNAL_SEED", "1731")
#: Ctrl-C reaches the whole group of the terminal, so also a J-Link that reads.
HOW = ("ctrl-c", "term", "hup", "kill")
#: How tan starts J-Link: itself, or with a script that prints the number of its starts, or not.
START = ("direct", "counted", "uncounted")
#: tan says one of these for as long as the first J-Link runs or the probe is away.
FOR_A_MOMENT = {"flash.jlink-still-running", "flash.probe-busy", "flash.probe-not-found"}


def _send(flash, number: int, group: bool) -> None:
    try:
        (os.killpg if group else os.kill)(flash.tan.pid, number)
    except ProcessLookupError:
        pass  # tan has ended already
    except PermissionError:
        if sys.platform != "darwin":
            raise
        # macOS says this, and not "no such process", for a group whose programs have all ended.
        flash.tan.wait(WAIT_S)


def _disturb(flash, how: str, dice: random.Random) -> None:
    if how == "ctrl-c":
        for _ in range(dice.randint(1, 4)):
            _send(flash, signal.SIGINT, True)
            time.sleep(dice.choice([0, dice.uniform(0, 0.4)]))
        return
    number = {"term": signal.SIGTERM, "hup": signal.SIGHUP, "kill": signal.SIGKILL}[how]
    _send(flash, number, how == "hup" or dice.random() < 0.3 and how == "term")


def _order(flash) -> list[list[str]]:
    """`[tan, kind, "start" or "end"]` of the sessions, one after the other."""
    return [line.split() for line in flash.lines("order")]


def _writes(order, run: str) -> int:
    return order.count([run, "write", "start"])


def _write_runs(order) -> bool:
    kinds = [(kind, what) for _run, kind, what in order]
    return kinds.count(("write", "start")) > kinds.count(("write", "end"))


def _nothing_beside_a_write(order) -> bool:
    running: list[str] = []
    for _run, kind, what in order:
        if what == "end":
            running.remove(kind)
        else:
            running.append(kind)
            if "write" in running and len(running) > 1:
                return False
    return True


def _start_as(tmp_path, start: str) -> None:
    jlink = tmp_path / "JLinkExe"
    if start == "direct":
        (tmp_path / "direct").touch()
        fake = PROGRAMS / "fake_board_jlink.py"
        jlink.write_text(
            f'#!/bin/sh\nexec "{PYTHON}" "{fake}" "{tmp_path}" "$@"\n', encoding="utf-8")
    elif start == "uncounted":
        jlink.write_text(jlink.read_text(encoding="utf-8").replace(COUNT, ""), encoding="utf-8")


def _next_flash(flash, how: str, start: str, case: str) -> tuple[dict, str]:
    """The first later flash that is not refused only for a moment, and its name."""
    end, n = time.monotonic() + WAIT_S, 0
    while True:
        n += 1
        code, envelope = flash.again(f"next{n}")
        if code == 0:
            return envelope, f"next{n}"
        order = _order(flash)
        assert _writes(order, f"next{n}") == 0, (case, envelope)
        assert FOR_A_MOMENT & {*_codes(envelope)}, (case, envelope)
        assert time.monotonic() < end, (case, envelope)
        message = envelope["data"]["entries"][0]["message"]
        if found := re.search(r"--old-data ((?:restore|keep):\w+)", message):
            # Only this script leaves tan without a proof, and only when no tan saw its exit code.
            assert start == "uncounted" and how in ("kill", "ctrl-c"), (case, message)
            assert _writes(order, "first") == 1 and not _write_runs(order), (case, message)
            assert "TAN_TEST_OLD_DATA" not in flash.env, (case, message)
            flash.env["TAN_TEST_OLD_DATA"] = found[1]
        time.sleep(0.2)


@posix
@pytest.mark.parametrize("n", range(RUNS))
def test_a_signal_at_any_moment(tmp_path, n):
    dice = random.Random(f"{SEED}-{n}")
    # All eight pairs come in turn, so that a small number of runs has each of them.
    what, how, start = ("write", "raw")[n % 2], HOW[n // 2 % 4], START[(n + n // 8) % 3]
    usb, moment = dice.random() < 0.5, dice.uniform(0.3, 3.0)
    flash = Flash(tmp_path)
    flash.what = what
    (tmp_path / "go").write_text("0.4")  # so long the write stays in the middle
    if usb:
        (tmp_path / "usb").touch()
    else:  # only the list of J-Link tells which probe it is
        (tmp_path / "unlisted").touch()
    _start_as(tmp_path, start)
    flash.start(start_new_session=True)
    until(lambda: flash.lines("sessions") or flash.tan.poll() is not None, "the first J-Link")
    time.sleep(moment - 0.3)
    _disturb(flash, how, dice)
    flash.tan.wait(WAIT_S)
    order, said = _order(flash), flash.said()
    case = f"{what} {how} {start} usb={usb} after {moment:.2f}s, J-Link: {order}, tan: {said}"
    assert _writes(order, "first") <= 1, case
    if _writes(order, "first"):
        assert "wrote nothing" not in said and "Nothing was written" not in said, case
    if _write_runs(order) and how != "kill":
        assert "the board and the probe powered" in said or "board switched on" in said, case

    envelope, last = _next_flash(flash, how, start, case)
    order = _order(flash)
    assert _writes(order, last) == 1 and _nothing_beside_a_write(order), (case, order)
    assert flash.lines("gap") == flash.lines("beside") == [], (case, order)
    assert not [line for line in flash.lines("signals") if line.startswith("write")], case
    flash.complete()
    assert not any(r["jlinkMayRun"] or "session" in r for r in flash.records()), (case, envelope)
    assert not list(flash.state.glob("tan/jlink-notes/*.json")), case
