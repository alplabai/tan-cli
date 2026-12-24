# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: `tan probe` and `tan reset` at random moments of a `tan flash`, with real processes
and signals. Whatever the moment is, no J-Link starts beside another one on the same probe, and none
while the probe can restart. The moments come from the seed of `test_flash_random_signals.py`."""
from __future__ import annotations

import json
import random
import signal
import subprocess
import time

import pytest

from tests.commands.detached_jlink import WAIT_S, posix, until
from tests.commands.test_flash_detached import Flash
from tests.commands.test_flash_random_signals import RUNS, SEED, START, _order, _start_as, _writes

#: Why another command may refuse, and nothing else.
WHY = {"flash.probe-busy", "flash.jlink-still-running", "flash.probe-not-found"}


def _alone(order) -> bool:
    """Never two sessions at one time. One whose tan was killed has an end too: its pipe breaks."""
    running = 0
    for _run, _kind, what in order:
        running += 1 if what == "start" else -1
        if running > 1:
            return False
    return True


def _command(flash, what: str, name: str, session_s: float) -> subprocess.Popen:
    argv = [what if part == flash.what else part for part in flash._argv("json")]
    env = {**flash._env(name), "TAN_TEST_WAIT_S": "1", "TAN_TEST_SESSION_S": str(session_s)}
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)


@posix
@pytest.mark.parametrize("n", range(RUNS))
def test_other_commands_at_any_moment(tmp_path, n):
    dice = random.Random(f"others-{SEED}-{n}")
    flash = Flash(tmp_path)
    flash.what, start = ("write", "raw")[n % 2], START[n % 2]  # both tell when J-Link has ended
    (tmp_path / ("usb" if n % 4 < 2 else "unlisted")).touch()
    (tmp_path / "go").write_text("1.0")  # so long the write stays in the middle
    _start_as(tmp_path, start)
    kill_flash = dice.random() < 0.5
    before = dice.random() < 0.3  # another command is there first
    others = []

    def more(count):
        for _ in range(count):
            what = dice.choice(["probe", "reset"])
            others.append((what, _command(flash, what, f"{what}{len(others)}", dice.uniform(0, 0.8))))
            time.sleep(dice.uniform(0, 0.5))
            if dice.random() < 0.3:
                others[-1][1].send_signal(dice.choice([signal.SIGKILL, signal.SIGINT]))

    if before:
        more(1)
    flash.start(start_new_session=True)
    time.sleep(dice.uniform(0, 1.5))
    more(3)
    if kill_flash:
        flash.tan.kill()
    more(2)
    flash.tan.wait(WAIT_S)
    done = [(what, proc, *proc.communicate(timeout=WAIT_S)) for what, proc in others]
    case = (f"{flash.what} {start} killed={kill_flash} before={before} {_order(flash)} "
            f"{[(w, p.returncode, o[-300:], e[-300:]) for w, p, o, e in done]} {flash.said()}")
    for _what, proc, out, _err in done:
        if proc.returncode == 1 and out:
            errors = {i["code"] for i in json.loads(out)["issues"] if i["severity"] == "error"}
            assert errors <= WHY | {"cli.interrupted"}, case
    if _writes(_order(flash), "first"):
        until((tmp_path / "done").exists, "the end of the write")
        flash.complete()
    order = _order(flash)
    assert _writes(order, "first") <= 1 and _alone(order), case
    assert flash.lines("gap") == flash.lines("beside") == [], case
    assert not [line for line in flash.lines("signals") if line.startswith("write")], case

    # The commands work again, and nothing of them is left.
    end = time.monotonic() + WAIT_S
    for what in ("probe", "reset"):
        while True:
            proc = _command(flash, what, "last", 0)
            out, err = proc.communicate(timeout=WAIT_S)
            if proc.returncode == 0:
                break
            codes = {i["code"] for i in json.loads(out)["issues"]}
            assert codes & WHY and time.monotonic() < end, (case, out, err)
            time.sleep(0.2)
    order = _order(flash)
    assert _alone(order) and flash.lines("gap") == flash.lines("beside") == [], (case, order)
    assert not list(flash.state.glob("tan/jlink-notes/*.json")), case
