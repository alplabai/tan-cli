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

HOLDS = "the board may hold an incomplete program. Keep it switched on and do not reset it."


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


def test_the_first_ctrl_c_during_the_write_is_ignored(tmp_path, monkeypatch, capsys):
    fake = JLink(monkeypatch, before=_press(1))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "compare"]
    said = [line for line in capsys.readouterr().err.splitlines() if "Ctrl-C" in line]
    assert len(said) == 1 and said[0].startswith("tan does not stop yet, because J-Link is writing")
    assert said[0].endswith("Press Ctrl-C again to stop all the same.")
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert _envelope() == _INTERRUPTED_MESSAGE  # a later Ctrl-C has nothing to say about it


def test_the_second_ctrl_c_ends_the_run_and_says_what_to_do(tmp_path, monkeypatch, capsys):
    JLink(monkeypatch, before=_press(2))
    with pytest.raises(KeyboardInterrupt):
        _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert record.state == "open" and record.jlink_may_run
    wanted = (f"The write was interrupted, so {HOLDS} The old data is in {record.path}. Run the "
              "same command again.")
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
    assert "The write was interrupted" not in capsys.readouterr().err
    assert _envelope() == _INTERRUPTED_MESSAGE


def test_an_ignored_signal_and_another_thread_are_left_alone():
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    with flash_interrupt.writing(None):
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    signal.signal(signal.SIGINT, signal.default_int_handler)
    seen = []

    def run():
        with flash_interrupt.writing(None):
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
    assert _envelope() == (
        f"{_INTERRUPTED_MESSAGE}: The write was interrupted, so {HOLDS} Run the same command again.")
