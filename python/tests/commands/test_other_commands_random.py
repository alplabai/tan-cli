# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: `tan probe` and `tan reset` at random moments of a `tan flash`, with real processes
and signals. Whatever the moment is, no J-Link starts beside another one on the same probe, and none
while the probe can restart. `tan reset` also stops while the record of that flash is open, and only then. The
moments come from the seed of `test_flash_random_signals.py`."""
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

#: Why `tan reset` may refuse too, while the board may hold an incomplete program, and what says yes in advance.
OPEN, ALLOW = "flash.earlier-flash-open", "--allow-incomplete-flash"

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


def _open_folder(flash) -> str | None:
    """The folder of the record that says so, from the record itself. A flash that ended well leaves none."""
    paths = [path.parent for path in flash.state.glob("tan/flash-backups/2*/manifest.json")
             for made in [json.loads(path.read_text(encoding="utf-8"))]
             if made["state"] == "open" and not made.get("writeGood")]
    assert len(paths) <= 1 and not (paths and flash.tan.returncode == 0), (paths, flash.said())
    return str(paths[0]) if paths else None


def _check_refusal(flash, what: str, name: str, body: dict) -> None:
    """`OPEN`: only from `tan reset`, only for the record that is open, and no J-Link was started. No other
    flash follows, so a record that was open then is open now."""
    folder = _open_folder(flash)
    assert what == "reset" and folder is not None, (what, folder, body)
    assert {i["code"] for i in body["issues"] if i["severity"] == "error"} == {OPEN}, body
    assert body["data"]["earlierFlash"]["folder"] == folder, body
    assert not [run for run, *_rest in _order(flash) if run == name], (name, _order(flash))
    assert name not in flash.lines("lists"), name


def _command(flash, what: str, name: str, session_s: float, *args: str) -> subprocess.Popen:
    argv = [what if part == flash.what else part for part in flash._argv("json")]
    env = {**flash._env(name), "TAN_TEST_WAIT_S": "1", "TAN_TEST_SESSION_S": str(session_s)}
    env["TAN_TEST_ARGS"] = " ".join([env.get("TAN_TEST_ARGS", ""), *args])
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)


@posix
@pytest.mark.parametrize("n", range(RUNS))
def test_other_commands_at_any_moment(tmp_path, n):
    dice, allow = random.Random(f"others-{SEED}-{n}"), random.Random(f"allow-{SEED}-{n}")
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
            name, yes = f"{what}{len(others)}", [ALLOW] if what == "reset" and allow.random() < 0.3 else []
            others.append((what, name, yes, _command(flash, what, name, dice.uniform(0, 0.8), *yes)))
            time.sleep(dice.uniform(0, 0.5))
            if dice.random() < 0.3:
                others[-1][-1].send_signal(dice.choice([signal.SIGKILL, signal.SIGINT]))

    if before:
        more(1)
    flash.start(start_new_session=True)
    time.sleep(dice.uniform(0, 1.5))
    more(3)
    if kill_flash:
        flash.tan.kill()
    more(2)
    flash.tan.wait(WAIT_S)
    done = [(name, what, yes, proc, *proc.communicate(timeout=WAIT_S)) for what, name, yes, proc in others]
    case = (f"{flash.what} {start} killed={kill_flash} before={before} {_order(flash)} "
            f"{[(w, y, p.returncode, o[-300:], e[-300:]) for w, _w, y, p, o, e in done]} {flash.said()}")
    for name, what, yes, proc, out, _err in done:
        if proc.returncode == 1 and out:
            body = json.loads(out)
            errors = {i["code"] for i in body["issues"] if i["severity"] == "error"}
            if OPEN in errors and not yes:
                _check_refusal(flash, what, name, body)
            else:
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
        refused = False
        while True:
            name = f"last-{what}{'-yes' * refused}"
            proc = _command(flash, what, name, 0, *[ALLOW] * refused)
            out, err = proc.communicate(timeout=WAIT_S)
            if proc.returncode == 0:
                break
            if OPEN in {i["code"] for i in json.loads(out)["issues"]}:
                assert not refused, (case, out, err)
                _check_refusal(flash, what, name, json.loads(out))
                refused = True
                continue
            codes = {i["code"] for i in json.loads(out)["issues"]}
            assert codes & WHY and time.monotonic() < end, (case, out, err)
            ids = re.findall(r"--jlink-ended (\w{8})", out.decode())
            if what == "probe" and ids and _killed_before_start(flash, kill_flash, start):
                assert len(ids) == 1 and ids == _id_of_the_write(flash), (case, out, err)
                flash.env["TAN_TEST_ARGS"] = f"--jlink-ended {ids[0]}"  # what tan told the user to do
            time.sleep(0.2)
        flash.env.pop("TAN_TEST_ARGS", None)
        assert refused is (what == "reset" and _open_folder(flash) is not None), (case, out, err)
    order = _order(flash)
    assert _alone(order) and flash.lines("gap") == flash.lines("beside") == [], (case, order)
    assert not list(flash.state.glob("tan/jlink-notes/*.json")), case


@posix
@pytest.mark.parametrize("start", ["direct", "counted"])
def test_the_flag_never_gets_past_a_running_jlink(tmp_path, start):
    """`--allow-incomplete-flash` answers one question only, and that one comes last."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    _start_as(tmp_path, start)

    def reset(name, *args):
        proc = _command(flash, "reset", name, 0, *args)
        body = json.loads(proc.communicate(timeout=WAIT_S)[0])
        return proc.returncode, {i["code"] for i in body["issues"] if i["severity"] == "error"}, body

    flash.start(start_new_session=True).half()
    before = _order(flash)
    assert reset("busy", ALLOW)[:2] == (1, {"flash.probe-busy"})
    flash.tan.kill()
    flash.tan.wait(WAIT_S)
    assert reset("runs", ALLOW)[:2] == (1, {"flash.jlink-still-running"}) and _order(flash) == before
    flash.go()
    until((tmp_path / "done").exists, "the end of the write")
    end = time.monotonic() + WAIT_S
    while (said := reset("no"))[1] & WHY and time.monotonic() < end:
        time.sleep(0.2)
    assert said[:2] == (1, {OPEN})
    _check_refusal(flash, "reset", "no", said[2])
    assert reset("yes", ALLOW)[:2] == (0, set()) and "yes" in {run for run, *_rest in _order(flash)}
    assert _open_folder(flash)  # a yes does not close the record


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
