# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: Ctrl-C while J-Link writes the MRAM. The first one is ignored, the second one ends
the run and says what the board may hold."""
from __future__ import annotations

import json
import os
import signal
import threading

import pytest

from tan.cli import _INTERRUPTED_MESSAGE, _interrupted_envelope
from tan.commands import flash_interrupt
from tan.core import interrupt_note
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


def _press(times, when="loadbin"):
    def before(_n, script, _board):
        if when in script:
            for _ in range(times):
                signal.raise_signal(signal.SIGINT)

    return before


def _envelope():
    envelope = json.loads(_interrupted_envelope())
    assert [i["code"] for i in envelope["issues"]] == ["cli.interrupted"]
    assert envelope["issues"][0]["message"] == envelope["data"]["message"]
    return envelope["data"]["message"]


@pytest.mark.parametrize("windows", [False, True])
def test_the_first_ctrl_c_during_the_write_is_ignored(tmp_path, monkeypatch, capsys, windows):
    monkeypatch.setattr(flash_interrupt, "_WAITS", not windows)
    fake = JLink(monkeypatch, before=_press(1))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    said = [line for line in capsys.readouterr().err.splitlines() if "Ctrl-C" in line]
    assert said == [
        # Python tells tan only after J-Link has ended.
        "You pressed Ctrl-C while J-Link wrote the flash. tan now checks what the board holds; "
        "press Ctrl-C again to stop without this check." if windows else
        "tan does not stop yet, because J-Link is writing the flash and the board could be left "
        "with an incomplete program. Press Ctrl-C again to stop all the same."]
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
    wanted = f"{HOLDS} The data from before this flash is in {record.path}. {THEN}that folder."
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


def test_an_ignored_signal_and_another_thread_are_left_alone():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with flash_interrupt.writing(None, "m55_hp", []):
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    signal.signal(signal.SIGINT, signal.default_int_handler)
    seen = []

    def run():
        with flash_interrupt.writing(None, "m55_hp", []):
            seen.append(signal.getsignal(signal.SIGINT))

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    assert seen == [signal.default_int_handler]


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
        assert "tan does not stop yet" in capsys.readouterr().err
        return
    with pytest.raises(KeyboardInterrupt):
        raw._run(tmp_path, raw._specs(paths))
    assert _envelope() == f"{_INTERRUPTED_MESSAGE}: {HOLDS} {THEN}the output of this run."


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
