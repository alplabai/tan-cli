# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: signals while J-Link writes the MRAM. The first Ctrl-C is ignored, the second one
ends the run and says what the board may hold. After SIGTERM and SIGHUP nothing new starts
(tan-cli#1731). `test_flash_detached.py` does the same with real processes."""
from __future__ import annotations

import json
import os
import re
import signal

import pytest

from tan.cli import _INTERRUPTED_MESSAGE, _interrupted_envelope
from tan.commands import flash_stopped
from tan.core import interrupt_note
from tests.commands import test_flash_atoc_guard as atoc_guard
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_sector_guard import JLink, _flash, _records
from tests.commands.test_flash_write_guard import _two_slices

HOLDS = ("tan was stopped, but J-Link may still be writing, so the board may hold an incomplete "
         "program.")
THEN = ("Any new access can make the probe restart and reset the board. Keep the board switched on "
        "until no JLinkExe or JLink.exe runs on the PC with the probe. Then run the same command "
        "again. If that fails too, tan cannot repair the board: do not switch it off, and contact Alp "
        "Lab support with ")


@pytest.fixture(autouse=True)
def default_sigint():
    """As in a terminal. A test run in the background can have SIGINT ignored."""
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    interrupt_note.added_to("")
    yield
    interrupt_note.added_to("")
    signal.signal(signal.SIGINT, old)


def _press(times, when="loadbin", number=signal.SIGINT):
    def before(_n, script, _board):
        if when in script:
            for _ in range(times):
                signal.raise_signal(number)

    return before


def _envelope():
    envelope = json.loads(_interrupted_envelope())
    assert [i["code"] for i in envelope["issues"]] == ["cli.interrupted"]
    assert envelope["issues"][0]["message"] == envelope["data"]["message"]
    return envelope["data"]["message"]


def test_the_first_ctrl_c_during_the_write_is_ignored(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, before=_press(1))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert _envelope() == _INTERRUPTED_MESSAGE  # a later Ctrl-C has nothing to say about it


def test_after_a_ctrl_c_there_is_no_second_write_session(tmp_path, monkeypatch):
    """The check of the old data failed, which normally starts a second read and write."""
    press = _press(1)

    def before(n, script, board):
        press(n, script, board)
        if n == 1:
            board.poke(0x8057C010, b"\x81")

    fake = JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert "flash.old-data-changed" in [i.code for i in out[2]]
    said = out[1]["entries"][0]["message"]
    assert ("between tan's read and the write, so tan wrote nothing for this entry. tan did not try "
            "again, because you pressed Ctrl-C. Run the same command again.") in said
    assert "two times" not in said and out[1]["entries"][0]["jlink"].get("oldDataRetry") is None


def test_the_second_ctrl_c_ends_the_run_and_says_what_to_do(tmp_path, monkeypatch, capsys):
    JLink(monkeypatch, before=_press(2))
    with pytest.raises(KeyboardInterrupt):
        _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert record.state == "open" and record.jlink_may_run
    log = os.path.join(record.session, "stdout.log")
    wanted = (f"{HOLDS} The data from before this flash is in {record.path}. tan started J-Link as "
              f"PID 4242; its output is in {log}. {THEN}that folder.")
    assert capsys.readouterr().err.splitlines()[-1] == wanted
    assert _envelope() == f"{_INTERRUPTED_MESSAGE}: {wanted}"
    assert _envelope() == _INTERRUPTED_MESSAGE
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.parametrize("when", ["old-8057C000", "now-8057C000"])  # before and after the write
def test_outside_the_write_the_first_ctrl_c_ends_the_run(tmp_path, monkeypatch, capsys, when):
    before = _press(1, when)
    JLink(monkeypatch, before=lambda n, s, b: "loadbin" not in s and before(n, s, b))
    with pytest.raises(KeyboardInterrupt):
        _flash(tmp_path, monkeypatch)
    assert "tan was stopped" not in capsys.readouterr().err
    assert _envelope() == _INTERRUPTED_MESSAGE


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@pytest.mark.parametrize("times", [1, 2])
def test_a_raw_write(tmp_path, monkeypatch, capsys, times):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake, before = raw.FakeJlink(monkeypatch), _press(times)
    real = fake._spawn
    monkeypatch.setattr(raw.flash_cmd, "_spawn_jlink", lambda argv, script, *a, **k: (
        before(0, script, None), real(argv, script, *a, **k))[1])
    if times == 1:
        assert raw._run(tmp_path, raw._specs(paths))[0] == 0
        return
    with pytest.raises(KeyboardInterrupt):
        raw._run(tmp_path, raw._specs(paths))
    assert re.fullmatch(
        re.escape(f"{_INTERRUPTED_MESSAGE}: {HOLDS} tan started J-Link as PID 4242; its output is "
                  "in ") + r"\S+stdout\.log\. " + re.escape(f"{THEN}the output of this run."),
        _envelope())


@pytest.mark.parametrize("stop_at", [None, "RSetType"])  # the write is good, or it fails
def test_after_a_ctrl_c_no_further_entry_starts(tmp_path, monkeypatch, stop_at):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, before=_press(1), stop_at=stop_at and (
        lambda line: line.startswith(stop_at)))
    out = _flash(tmp_path, monkeypatch)
    # The entry itself is still checked.
    assert fake.kinds == ["read", "write"] + ["boot"] * (stop_at is None) + ["compare"]
    assert out[0] == 1 and [e["status"] for e in out[1]["entries"]] == [
        "failed" if stop_at else "ok", "skipped"]
    first, second = (e["id"] for e in out[1]["entries"])
    assert out[1]["entries"][1]["message"] == (
        f"{second}: not started, nothing was written for it, because you pressed Ctrl-C during the "
        f"write of {first}. To write it, flash only the entries that were not started.")
    assert [i.message for i in out[2] if i.code == "flash.entry-failed"][-1].startswith(second)
    assert [r.state for r in _records()] == ["done"]


def test_without_a_ctrl_c_both_entries_are_written(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    JLink(monkeypatch)
    assert [e["status"] for e in _flash(tmp_path, monkeypatch)[1]["entries"]] == ["ok", "ok"]


@pytest.mark.parametrize("stop_at", [None, "RSetType"])  # the write is good, or it fails
def test_after_sigterm_no_check_and_no_further_entry_starts(tmp_path, monkeypatch, stop_at):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, before=_press(1, number=signal.SIGTERM), stop_at=stop_at and (
        lambda line: line.startswith(stop_at)))
    code, data, issues, _lines, _sdk = _flash(tmp_path, monkeypatch)
    assert code == 1 and fake.kinds == ["read", "write"]
    assert data["interrupted"] == "SIGTERM" and "cli.interrupted" in [i.code for i in issues]
    first, second = data["entries"]
    assert second["message"] == (
        f"{second['id']}: not started, nothing was written for it, because tan was told to end "
        f"during the write of {first['id']}. First do what the message for {first['id']} says.")
    if stop_at:
        assert first["jlink"]["failedWrite"]["state"] == "not-read"
        assert "tan was told to end before it could read the board" in first["message"]
    else:
        assert first["status"] == "ok"
        assert first["jlink"]["freshReadback"]["reason"] == "tan was told to end"
    (record,) = _records()
    assert record.state == "open" and not record.jlink_may_run


def test_after_sigterm_the_old_data_is_not_written_again(tmp_path, monkeypatch):
    press = _press(1, number=signal.SIGTERM)

    def before(n, script, board):
        press(n, script, board)
        if n == 1:
            board.poke(0x8057C010, b"\x81")

    fake = JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert "tan did not try again, because tan was told to end." in out[1]["entries"][0]["message"]


@pytest.mark.parametrize("json_mode, code", [(True, 1), (False, 128 + signal.SIGTERM)])
def test_the_exit_status_after_a_signal(json_mode, code):
    assert flash_stopped.exit_status({"interrupted": "SIGTERM"}, json_mode, 1) == code
    assert flash_stopped.exit_status({}, json_mode, 1) == 1


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_after_sigterm_a_raw_write_is_not_read_back(tmp_path, monkeypatch):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake, before = raw.FakeJlink(monkeypatch), _press(1, number=signal.SIGTERM)
    real, scripts = fake._spawn, []

    def spawn(argv, script, *args, **kw):
        scripts.append(script)
        before(0, script, None)
        return real(argv, script, *args, **kw)

    monkeypatch.setattr(raw.flash_cmd, "_spawn_jlink", spawn)
    assert raw._run(tmp_path, raw._specs(paths), readback=True)[0] == 1
    assert "loadbin" in scripts[-1]


# ── before and after the write ──────────────────────────────────────────────


NOTHING = "tan was stopped before the write, so it wrote nothing to the board."
NOT_CHECKED = "tan was stopped after the write, but before all checks were done"


@pytest.mark.parametrize("begin, options, said", [
    (None, {}, NOTHING), (flash_stopped.write_starts, {}, NOT_CHECKED),
    # Another way to flash, or none at all: tan does not know, or there is nothing to say.
    (flash_stopped.cannot_tell, {}, None), (None, {"ram": True}, None),
    (None, {"dry_run": True}, None)])
def test_what_tan_says_outside_the_write_session(capsys, begin, options, said):
    def whole_run(**_options):
        if begin:
            begin()
            flash_stopped.write_starts() if begin is flash_stopped.cannot_tell else None
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(whole_run, **options)
    err, message = capsys.readouterr().err, _envelope()
    assert err.startswith(said) and said in message if said else (
        err == "" and message == _INTERRUPTED_MESSAGE)


def test_a_note_of_the_write_session_is_not_replaced(capsys):
    def whole_run():
        interrupt_note.leave("J-Link goes on")
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(whole_run)
    assert capsys.readouterr().err == "" and _envelope().endswith(": J-Link goes on")


class _Pressed(list):
    """A list of the started programs: Ctrl-C comes at the first one."""

    def append(self, item):
        raise KeyboardInterrupt


def test_a_west_flash_is_not_called_nothing_written(tmp_path, monkeypatch, capsys):
    atoc_guard._project(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(
            lambda: atoc_guard._flash(tmp_path, monkeypatch, replace_atoc=True, spawned=_Pressed()))
    assert "tan was stopped" not in capsys.readouterr().err


@pytest.mark.parametrize("when, said", [("old-8057C000", NOTHING), ("now-8057C000", NOT_CHECKED)])
def test_the_whole_command_says_what_was_written(tmp_path, monkeypatch, capsys, when, said):
    before = _press(1, when)
    JLink(monkeypatch, before=lambda n, s, b: "loadbin" not in s and before(n, s, b))
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _flash(tmp_path, monkeypatch))
    assert said in capsys.readouterr().err
