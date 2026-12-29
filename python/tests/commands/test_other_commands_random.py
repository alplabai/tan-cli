# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: `tan probe` and `tan reset` at random moments of a `tan flash`, with real processes
and signals. Whatever the moment is, no J-Link starts beside another one on the same probe, and none
while the probe can restart. The moments come from the seed of `test_flash_random_signals.py`."""
from __future__ import annotations

import json
import os
import random
import re
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tan.core.jlink_lease_messages import ended_id
from tests.commands.detached_jlink import WAIT_S, posix, until
from tests.commands.test_flash_detached import Flash
from tests.commands.test_flash_random_signals import RUNS, SEED, START, _order, _start_as, _writes

#: Why another command may refuse, and nothing else.
WHY = {"flash.probe-busy", "flash.jlink-still-running", "flash.probe-not-found"}

#: The return code of a tan that SIGKILL ended. Windows has no such signal.
KILLED = -getattr(signal, "SIGKILL", 9)


def _alone(order) -> bool:
    """Never two sessions at one time. One whose tan was killed has an end too: its pipe breaks."""
    running = 0
    for _run, _kind, what in order:
        running += 1 if what == "start" else -1
        if running > 1:
            return False
    return True


def _killed_before_start(flash, killed: bool, start: str) -> bool:
    """`tan flash` was killed after `started` and before it could start J-Link. A wrapper that died without
    a word leaves the same files, so tan cannot know that nothing runs, and the user has to say so. J-Link
    itself (`direct`) needs that only while `started` does not say yet what it is."""
    if not killed or flash.tan.returncode != KILLED or _writes(_order(flash), "first") or len(flash.sessions) != 1:
        return False
    started = flash.session / "started"
    return started.exists() and not (flash.session / "process.json").exists() and (
        start != "direct" or not started.read_bytes())


def _id_of_the_write(flash) -> list[str]:
    """What tan must print for the write of `flash.session`: its record has the ID."""
    return [ended_id(path.parent.name) for path in flash.state.glob("tan/flash-backups/2*/manifest.json")
            if json.loads(path.read_text(encoding="utf-8")).get("session") == str(flash.session)]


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
            ids = re.findall(r"--jlink-ended (\w{8})", out.decode())
            if what == "probe" and ids and _killed_before_start(flash, kill_flash, start):
                assert len(ids) == 1 and ids == _id_of_the_write(flash), (case, out, err)
                flash.env["TAN_TEST_ARGS"] = f"--jlink-ended {ids[0]}"  # what tan told the user to do
            time.sleep(0.2)
        flash.env.pop("TAN_TEST_ARGS", None)
    order = _order(flash)
    assert _alone(order) and flash.lines("gap") == flash.lines("beside") == [], (case, order)
    assert not list(flash.state.glob("tan/jlink-notes/*.json")), case


@pytest.mark.parametrize("changed, accepted", [
    ({}, True), ({"killed": False}, False), ({"code": 1}, False), ({"order": "first write start"}, False),
    ({"process.json": "{}"}, False), ({"started": None}, False),
    ({"start": "direct"}, False), ({"start": "direct", "started": ""}, True)])
def test_which_refusal_may_stay(tmp_path, changed, accepted):
    """Every other one that stays is an error of tan."""
    flash, now = Flash(tmp_path), {
        "killed": True, "code": KILLED, "start": "counted", "started": "{}", **changed}
    flash.tan = SimpleNamespace(returncode=now["code"])
    folder = flash.state / "tan" / "jlink-sessions" / "jlink-1"
    folder.mkdir(parents=True)
    for name, place in (("order", tmp_path), ("started", folder), ("process.json", folder)):
        if now.get(name) is not None:
            (place / name).write_text(now[name], encoding="utf-8")
    assert _killed_before_start(flash, now["killed"], now["start"]) is accepted


@posix
def test_a_helper_of_the_wrapper_outlives_the_write(tmp_path):
    """For example a shared ssh connection. The write is over then, and the message must say so."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    wrapper = tmp_path / "JLinkExe"
    first, rest = wrapper.read_text(encoding="utf-8").split("\n", 1)
    wrapper.write_text(
        f'{first}\nfor s; do :; done\nif grep -q loadbin "$s"; then sleep 300 & echo $! > '
        f'"{tmp_path}/helper"; fi\n{rest}', encoding="utf-8")
    flash.start(start_new_session=True).half()
    helper = int((tmp_path / "helper").read_text())
    try:
        flash.tan.kill()
        flash.tan.wait(WAIT_S)
        said = _error(_command(flash, "probe", "during", 0))
        assert "It may be writing" in said and "do not end it" in said
        flash.go()
        until((tmp_path / "done").exists, "the end of the write")
        until(lambda: "The write is over" in _error(_command(flash, "probe", "after", 0)), "the end")
        said = _error(_command(flash, "probe", "after", 0))
        assert "do not end it" not in said
        # Only Linux shows which program it is. The message names the open file everywhere.
        assert "stdout.log" in said and (str(helper) in said or sys.platform != "linux")
    finally:
        os.kill(helper, signal.SIGKILL)
    until(lambda: _command(flash, "probe", "last", 0).wait(WAIT_S) == 0, "a probe that works")
    assert flash.lines("beside") == []


def _error(proc: subprocess.Popen) -> str:
    out, _err = proc.communicate(timeout=WAIT_S)
    issues = json.loads(out)["issues"]
    (said,) = [i["message"] for i in issues if i["code"] == "flash.jlink-still-running"]
    return said
