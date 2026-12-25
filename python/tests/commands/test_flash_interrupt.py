# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: signals while J-Link writes the MRAM. The first Ctrl-C is ignored, the second one
ends the run and says what the board may hold. After SIGTERM and SIGHUP nothing new starts
(tan-cli#1731). `test_flash_detached.py` does the same with real processes."""
from __future__ import annotations

import dataclasses
import json
import os
import re
import signal
from types import SimpleNamespace

import pytest

from tan.cli import _INTERRUPTED_MESSAGE, _interrupted_envelope
from tan.commands import flash_detached, flash_stopped, jlink_notes
from tan.commands import flash_write_guard as write_guard
from tan.commands.jlink_detached import End
from tan.core import flow_d_messages as messages
from tan.core import interrupt_note
from tan.core.flow_d_messages import State, Write
from tests.commands import jlink_double
from tests.commands import test_flash_atoc_guard as atoc_guard
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_boot_list import NOW_2, THEN_2, _board, _run
from tests.commands.test_flash_boot_list_rounds import _log_once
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
    assert ("The data beside the new program changed before the write, and tan did not read the board "
            "again, because you pressed Ctrl-C. Keep the board switched on") in said
    assert "wrote nothing" not in said
    assert "tried again" not in said and out[1]["entries"][0]["jlink"].get("oldDataRetry") is None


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
    jlink_double.put(monkeypatch, lambda argv, script, *a, **k: (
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
    assert "tan did not read the board again, because tan was told to end." in out[1]["entries"][0]["message"]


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

    jlink_double.put(monkeypatch, spawn)
    assert raw._run(tmp_path, raw._specs(paths), readback=True)[0] == 1
    assert "loadbin" in scripts[-1]


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_a_signal_during_the_second_read_starts_no_second_write(tmp_path, monkeypatch, capsys, name):
    """Other data changed before the write, so J-Link wrote nothing. tan never stops the read that shows
    it, but the signal still counts when that read is good (tan-cli#1693)."""
    if not hasattr(signal, name) or (os.name == "nt" and name != "SIGINT"):
        pytest.skip("no such signal here")
    number, log = getattr(signal, name), _log_once()

    def before(n, script, board):
        log(n, script, board)
        if fake.kinds[-3:] == ["read", "write", "read"]:
            signal.raise_signal(number)

    class Ended(BaseException):
        pass

    def kill(_pid, sent):
        assert sent == number
        raise Ended

    monkeypatch.setattr(flash_stopped.os, "kill", kill)
    old = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=before)
    with pytest.raises(KeyboardInterrupt if name == "SIGINT" else Ended):
        try:
            flash_stopped.run(lambda: _run(tmp_path, monkeypatch, THEN_2))
        finally:
            signal.signal(signal.SIGTERM, old)
    assert fake.kinds == ["read", "write", "read"]
    assert NOTHING in capsys.readouterr().err
    assert [r.state for r in _records()] == ["done"]


# ── before and after the write ──────────────────────────────────────────────


NOTHING = "tan was stopped before the write, so it wrote nothing to the board."
NOT_CHECKED = "tan was stopped after the write, but before all checks were done"


@pytest.mark.parametrize("begin, options, said", [
    (None, {}, NOTHING), (flash_stopped.write_starts, {}, HOLDS),
    # Another way to flash, or none at all: tan does not know, or there is nothing to say.
    (flash_stopped.cannot_tell, {}, None), (None, {"ram": True}, None),
    (None, {"dry_run": True}, None)])
def test_what_tan_says_outside_the_write_session(capsys, begin, options, said):
    def whole_run(**_options):
        if begin:
            begin()
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(whole_run, **options)
    err, message = capsys.readouterr().err, _envelope()
    assert err.startswith(said) and said in message if said else (
        err == "" and message == _INTERRUPTED_MESSAGE)


class _Judged:
    """A write that J-Link calls good or not, and what the verdict of tan is."""

    def __init__(self, success, problem=None, written="unknown", changed=False):
        self.success, self.problem, self.facts = success, problem, {"written": written}
        self.old_data_changed = changed


UNKNOWN = "tan was stopped, but the write is not known to be good, so the board may hold"
#: `(what happened after the start of J-Link, what tan says about it)`, from the start on.
STEPS = [
    ([], HOLDS),
    ([End.UNPROVEN], HOLDS), ([End.STILL_RUNNING], HOLDS),
    ([End.UNPROVEN, _Judged(True)], HOLDS),  # its output counts for nothing
    ([End.NOT_STARTED], NOTHING),
    ([End.ENDED], UNKNOWN), ([End.ENDED, _Judged(False)], UNKNOWN),
    ([End.ENDED, _Judged(True, "the halt is not proven")], UNKNOWN),
    ([End.ENDED, _Judged(False, written="nothing")], NOTHING),
    # Only a second read shows that this wrote nothing.
    ([End.ENDED, _Judged(False, written="nothing", changed=True)], UNKNOWN),
    ([End.ENDED, _Judged(False, written="nothing", changed=True), "read again"], NOTHING),
    ([End.ENDED, _Judged(True)], NOT_CHECKED),
    ([End.ENDED, _Judged(False), "read"], NOT_CHECKED),
    ([End.ENDED, _Judged(True), "differs"], UNKNOWN)]


@pytest.mark.parametrize("steps, said", STEPS)
def test_a_late_signal_says_all_that_can_be_wrong(capsys, steps, said):
    def whole_run():
        flash_stopped.write_starts("/old", "/log")
        for step in steps:
            if step == "read":
                flash_stopped.write_is_there()
            elif step == "read again":
                flash_stopped.wrote_nothing()
            elif step == "differs":
                write_guard.doubt("flash.readback-mismatch", {}, SimpleNamespace(stopped_by=[]), "e")
            elif isinstance(step, End):
                flash_stopped.write_session(step, 77)
            else:
                flash_stopped.judged(step, step)
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(whole_run)
    err = capsys.readouterr().err.rstrip("\n")
    assert err.startswith(said) and _envelope().endswith(f": {err}")
    danger = said in (HOLDS, UNKNOWN)
    assert ("The data from before this flash is in /old." in err) is danger
    assert ("Keep the board switched on" in err) is danger
    assert ("/log" in err) is (said == HOLDS)
    assert ("PID 77" in err) is (said == HOLDS and bool(steps))


def test_a_second_entry_that_did_not_start_changes_nothing():
    flash_stopped.write_starts()
    flash_stopped.write_session(End.ENDED, 1)
    flash_stopped.judged(_Judged(True), _Judged(True))
    flash_stopped.write_starts()
    flash_stopped.write_session(End.NOT_STARTED, None)
    assert flash_stopped._write.state is State.WRITTEN


@pytest.mark.parametrize("state, has, has_not", [
    (State.MAY_WRITE, "it cannot tell whether J-Link has ended", "It waited until"),
    (State.NOT_GOOD, "It waited until J-Link had ended", "cannot tell"),
    (State.WRITTEN, "It waited until J-Link had ended", "Keep the board"),
    (State.NOTHING, "Nothing was written", "It waited until")])
def test_the_text_after_sigterm_follows_the_end_of_the_session(state, has, has_not):
    text = messages.told_to_end("SIGTERM", messages.Write(state, "/old", 7, "/log"))
    assert has in text and has_not not in text
    danger = state in (State.MAY_WRITE, State.NOT_GOOD)
    assert ("Keep the board switched on" in text and "/old" in text) is danger


def test_a_signal_and_an_end_that_nobody_can_prove(tmp_path, monkeypatch):
    """The whole command: what the user reads must not say that J-Link has ended."""
    JLink(monkeypatch, before=_press(1, number=signal.SIGTERM))
    real = flash_detached.jd.run_write
    monkeypatch.setattr(flash_detached.jd, "run_write", lambda *a: dataclasses.replace(
        real(*a), end=End.UNPROVEN))
    issues = _flash(tmp_path, monkeypatch)[2]
    (text,) = [i.message for i in issues if i.code == "cli.interrupted"]
    (record,) = _records()
    assert "cannot tell whether J-Link has ended" in text and str(record.path) in text
    assert "It waited until J-Link had ended" not in text


@pytest.mark.parametrize("times", [1, 2])
def test_ctrl_c_while_tan_reads_the_board_after_a_failed_write(
        tmp_path, monkeypatch, capsys, times):
    """The end of that J-Link could reset the board, so the first one waits (tan-cli#1693)."""
    before = _press(times, "now-8057C000")
    fake = JLink(monkeypatch, before=lambda n, s, b: "loadbin" not in s and before(n, s, b),
                 stop_at=lambda line: line.startswith("RSetType"))
    if times == 1:
        assert flash_stopped.run(lambda: _flash(tmp_path, monkeypatch))[0] == 1
        assert fake.kinds == ["read", "write", "compare"]
        assert "tan waits for it. Press Ctrl-C again" in capsys.readouterr().err
        return
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _flash(tmp_path, monkeypatch))
    (record,) = _records()
    err = capsys.readouterr().err
    assert UNKNOWN in err and f"The data from before this flash is in {record.path}." in err
    assert "tan ends, J-Link goes on (started as PID 4242)." in err
    assert record.write_ended and record.session is None  # a read is no write
    (note,) = jlink_notes._all()
    assert note.reads and not note.ended and note.session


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


@pytest.mark.parametrize("data, erased", [(b"\x81", False), (b"\xff" * 16, True)])
def test_only_the_second_read_shows_that_nothing_was_written(
        tmp_path, monkeypatch, data, erased):
    """The check of the old data failed. Until tan has read the board again, it does not say that it
    wrote nothing."""
    seen = []

    def before(n, _script, board):
        if n == 1:
            board.poke(0x8057C010, data)
        if n in (2, 3):
            seen.append((flash_stopped._write.state, flash_stopped._before.state))

    fake = JLink(monkeypatch, before=before)
    monkeypatch.setattr(flash_stopped, "_write", Write(State.NOTHING))
    out = _flash(tmp_path, monkeypatch)
    assert seen[0][0] is State.NOT_GOOD
    if erased:
        assert out[0] == 1 and fake.kinds == ["read", "write", "read"]
        assert flash_stopped._write.state is State.NOT_GOOD
    else:
        assert out[0] == 0 and seen[1] == (State.MAY_WRITE, State.NOTHING)


def test_two_failed_checks_of_the_old_data_do_not_say_that_nothing_was_written(tmp_path, monkeypatch):
    values = iter(range(0x80, 0x90))

    def before(_n, script, board):
        if "loadbin" in script:
            board.poke(0x8057C010, bytes([next(values)]))

    fake = JLink(monkeypatch, before=before)
    monkeypatch.setattr(flash_stopped, "_write", Write(State.NOTHING))
    assert _flash(tmp_path, monkeypatch)[0] == 1 and fake.kinds.count("write") == 2
    assert flash_stopped._write.state is State.NOT_GOOD
