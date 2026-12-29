# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: `test_jlink_missing` with real programs and stand-ins for J-Link."""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import time
from datetime import UTC, datetime, timedelta

import pytest

from tan.core import flash_backup as backup
from tests.commands.detached_jlink import WAIT_S, posix, until
from tests.commands.test_flash_detached import Flash
from tests.commands.test_jlink_missing import (
    OTHER, OTHER_PATH, OTHER_SERIAL, PATH, SERIAL, TWIN, _wrong)
from tests.commands.test_other_commands_random import _command


@pytest.fixture
def stopped(tmp_path):
    """`probe identify` whose J-Link was stopped with Ctrl-C, and its probe leaves at the next look."""
    flash = Flash(tmp_path)
    for name in ("usb", "no-serial", "go"):
        (tmp_path / name).touch()
    flash.env["TAN_TEST_ARGS"] = f"--probe-usb-path {PATH}"
    first = _command(flash, "probe", "first", 60)
    until(lambda: "identify" in flash.kinds() or first.poll() is not None, "the first J-Link")
    first.send_signal(signal.SIGINT)
    out = first.communicate(timeout=WAIT_S)
    assert flash.lines("stops") and first.returncode, out
    flash.env["TAN_TEST_ARGS"] = ""
    (tmp_path / "leaves-now").write_text("0.6")
    return flash


def _children(pid: int) -> list[int]:
    """Of a program on Linux, the last ones first."""
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="ascii") as fh:
            found = [int(n) for n in fh.read().split()]
    except OSError:
        return []
    return [n for child in found for n in (*_children(child), child)]


def _next(flash, what: str, name: str = "next"):
    proc = _command(flash, what, name, 0)
    out, err = proc.communicate(timeout=WAIT_S)
    envelope = json.loads(out)
    codes = [i["code"] for i in envelope["issues"] if i["severity"] == "error"]
    opened = {line.split()[1] for line in flash.lines("opened") if line.startswith(f"{name} ")}
    return proc.returncode, codes, opened, err.decode()


@posix
@pytest.mark.parametrize("what", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_with_two_boards_the_other_one_is_never_opened(stopped, what, other):
    (stopped.folder / "other").write_text(f"{other.usb_path} {other.serial}")
    if other is TWIN:
        stopped.env["TAN_TEST_ARGS"] = f"--probe-serial {SERIAL}"
    code, codes, opened, err = _next(stopped, what)
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()), err
    assert (stopped.folder / "back").exists() and "is not on USB now" in err
    assert not [line for line in stopped.lines("lists") if line == "next"]


@posix
@pytest.mark.parametrize("what", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("option", ["", f"--probe-serial {SERIAL}", f"--probe-usb-path {PATH}"])
def test_the_next_command_gets_its_result(stopped, what, option):
    if option:
        (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    stopped.env["TAN_TEST_ARGS"] = option
    code, codes, opened, err = _next(stopped, what)
    assert (code, codes) == (0, []) and opened == {SERIAL.lstrip("0")}, err
    assert (stopped.folder / "back").exists() and "is not on USB now" in err
    assert not [line for line in stopped.lines("gap") if line.startswith("next")]


@posix
def test_where_tan_cannot_see_usb_the_list_comes_after_the_wait(stopped):
    """As on Windows and macOS: the list of J-Link would show only the other board in that moment."""
    (stopped.folder / "unlisted").touch()
    (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    code, codes, opened, err = _next(stopped, "probe")
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()), err
    assert stopped.lines("lists")[-1] == "next" and not [
        line for line in stopped.lines("gap") if line.startswith("next")]


@posix
@pytest.mark.parametrize("first", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_no_command_writes_to_the_other_board_when_the_first_one_stays_away(stopped, first, other):
    """The first command, and a write after it, which has nothing to wait for."""
    (stopped.folder / "leaves-now").write_text("1e6")
    (stopped.folder / "other").write_text(f"{other.usb_path} {other.serial}")
    if other is TWIN:
        stopped.env["TAN_TEST_ARGS"] = f"--probe-serial {SERIAL}"
    refused = (1, ["flash.probe-ambiguous"], set())
    code, codes, opened, err = _next(stopped, first)
    if first == "probe":
        assert (code, codes, opened) == (0, [], {other.serial.lstrip("0")})
        assert "{}, so tan takes {}. It can be".format(*_wrong(other)) in err
    else:
        assert (code, codes, opened) == refused, err
    for what in ("write", "reset", "raw"):
        code, codes, opened, err = _next(stopped, what, f"{what}-2")
        assert (code, codes, opened) == refused and "tan waits" not in err, err
    # The way out in the message.
    stopped.env["TAN_TEST_ARGS"] = (
        f"--probe-usb-path {OTHER_PATH}" if other is TWIN else f"--probe-serial {OTHER_SERIAL}")
    assert _next(stopped, "write", "chosen")[:3] == (0, [], {other.serial.lstrip("0")})


@posix
@pytest.mark.parametrize("before", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_another_board_after_a_good_command_is_flashed_at_once(tmp_path, before, other):
    """The usual exchange of two boards. A clean end leaves no note."""
    flash = Flash(tmp_path)
    for name in ("usb", "no-serial", "go"):
        (tmp_path / name).touch()
    assert _next(flash, before, "before")[:3] == (0, [], {SERIAL.lstrip("0")})
    assert list(tmp_path.rglob("jlink-notes/*.json")) == []
    (tmp_path / "usb").unlink()
    (tmp_path / "back").write_text(str(time.time() + 1e6))  # nor in the list of J-Link
    (tmp_path / "other").write_text(f"{other.usb_path} {other.serial}")
    code, codes, opened, err = _next(flash, "write")
    assert (code, codes, opened) == (0, [], {other.serial.lstrip("0")}), err
    assert "tan waits" not in err and "has not come back" not in err


def _kill(tan, program=None):
    """tan and all that it started, as by `kill -9` or the memory killer of Linux."""
    for pid in dict.fromkeys([*([program, *_children(program)] if program else ()), *_children(tan.pid), tan.pid]):
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    tan.wait(timeout=WAIT_S)


@posix
@pytest.mark.parametrize("back", [True, False])
@pytest.mark.parametrize("first", ["probe", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_after_a_killed_write_no_command_writes_to_the_other_board(tmp_path, other, first, back):
    """tan and its J-Link are killed in the middle, as by `kill -9` or the memory killer of Linux."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    flash.start(start_new_session=True).half()
    program = json.loads(next(flash.state.glob("tan/jlink-sessions/*/process.json")).read_text())
    _kill(flash.tan, program["pid"])
    assert list(flash.state.rglob("jlink-notes/*.json")) == []
    (tmp_path / "stops").write_text(str(time.time()))  # the killed J-Link cannot log it
    for name in ("no-serial", "go"):
        (tmp_path / name).touch()
    (tmp_path / "leaves-now").write_text("0.6" if back else "1e6")
    (tmp_path / "other").write_text(f"{other.usb_path} {other.serial}")
    option = f"--probe-serial {SERIAL}" if other is TWIN else ""
    flash.env["TAN_TEST_ARGS"] = option
    refused = (1, ["flash.probe-ambiguous"], set())
    # A record with the serial number of this probe, and no proof of the end: a rule of `jlink_lease`.
    reads = (1, ["flash.jlink-still-running"], set()) if other is TWIN else (0, [], {"999000002"})
    code, codes, opened, err = _next(flash, first)
    assert (code, codes, opened) == (refused if back or first == "write" else reads), err
    assert f"The J-Link probe at USB path {PATH} with serial" in err and "is not on USB now" in err
    code, codes, opened, err = _next(flash, "write", "second")
    assert (code, codes, opened) == refused, err


@posix
def test_a_dry_run_gives_the_same_answer(stopped):
    (stopped.folder / "leaves-now").write_text("1e6")
    (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    stopped.env["TAN_TEST_ARGS"] = "--dry-run"
    code, codes, opened, err = _next(stopped, "write")
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()) and "is not on USB now" in err


@posix
@pytest.mark.parametrize("killed", ["write", "read"])
def test_a_session_of_more_than_3_minutes_that_was_killed_protects_the_other_board_too(tmp_path, killed):
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    if killed == "write":
        flash.start(start_new_session=True).half()
        program = json.loads(next(flash.state.glob("tan/jlink-sessions/*/process.json")).read_text())
        _kill(flash.tan, program["pid"])
        (manifest,) = flash.state.glob("tan/flash-backups/2*/manifest.json")
        earlier = (datetime.now(UTC) - timedelta(seconds=200)).strftime("%Y%m%dT%H%M%S.%fZ")
        backup._change(backup.load_record(manifest.parent), created=earlier)
    else:
        first = _command(flash, "probe", "first", 60)
        until(lambda: "identify" in flash.kinds() or first.poll() is not None, "the first J-Link")
        _kill(first)
        (path,) = flash.state.rglob("jlink-notes/*.json")
        data = json.loads(path.read_text(encoding="ascii"))
        path.write_text(json.dumps({**data, "since": data["since"] - 400}), encoding="ascii")
    (tmp_path / "stops").write_text(str(time.time()))
    for name in ("no-serial", "go"):
        (tmp_path / name).touch()
    (tmp_path / "leaves-now").write_text("1e6")
    (tmp_path / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    for n, what in enumerate(("write", "reset", "raw")):
        code, codes, opened, err = _next(flash, what, f"{what}-2")
        assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()), err
        assert ("tan waits" in err) is (n == 0), err
    flash.env["TAN_TEST_ARGS"] = f"--probe-serial {OTHER_SERIAL}"
    assert _next(flash, "write", "chosen")[:3] == (0, [], {"999000002"})


@posix
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_a_write_long_after_a_command_that_only_read_stops_too(tmp_path, other):
    """A write was killed, `tan probe` took the other board, and `tan flash` comes 190 s later."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    flash.start(start_new_session=True).half()
    program = json.loads(next(flash.state.glob("tan/jlink-sessions/*/process.json")).read_text())
    _kill(flash.tan, program["pid"])
    (tmp_path / "stops").write_text(str(time.time()))
    for name in ("no-serial", "go", "alone"):
        (tmp_path / name).touch()
    (tmp_path / "leaves-now").write_text("1e6")
    (tmp_path / "other").write_text(f"{other.usb_path} {other.serial}")
    code, _codes, _opened, err = _next(flash, "probe")
    assert (code == 0) is (other is OTHER) and "so tan takes" in err  # the twin: a rule of `jlink_lease`
    flash.env["TAN_TEST_LATER_S"] = "190"
    code, codes, opened, err = _next(flash, "write", "later")
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()) and "tan waits" not in err, err
    if other is OTHER:
        flash.env["TAN_TEST_ARGS"] = f"--probe-serial {OTHER_SERIAL}"
    else:  # with one serial number for both, the way out has two steps
        flash.env["TAN_TEST_ARGS"] = f"--probe-usb-path {OTHER_PATH}"

        def refused(name):
            (issue,) = [i for i in flash.again(name)[1]["issues"] if i["severity"] == "error"]
            assert issue["code"] == "flash.jlink-still-running"
            return issue["message"]

        # While any J-Link runs on this PC, it can be the one of the write: tan does not ask yet.
        (tmp_path / "another").touch()
        said = refused("another")
        assert "--old-data" not in said and "until no JLinkExe or JLink.exe runs" in said, said
        assert "Then run the same command again." in said
        (tmp_path / "another").unlink()
        said = refused("step")
        assert (answer := re.search(r"`--old-data (other-board:\w+)`", said)), said
        flash.env["TAN_TEST_OLD_DATA"] = answer[1]
    assert _next(flash, "write", "chosen")[:3] == (0, [], {other.serial.lstrip("0")})
