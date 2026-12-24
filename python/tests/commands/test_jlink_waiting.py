# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: what tan says and does while it waits for a detached write that hangs, that a
helper program outlives, or that ends together with tan. `fake_jlink.py` is J-Link."""
from __future__ import annotations

import json
import os
import signal
import threading
from pathlib import Path

import pytest

from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.core import flow_d_messages as messages
from tests.commands.detached_jlink import (  # noqa: F401 -- `write` is a fixture
    PYTHON, WAIT_S, End, new_ticket, sees_all, until, write,
)


@pytest.fixture
def said(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(jd, "_say", lines.append)
    return lines


def _waits(write, got, *, survives=True, mode="write"):
    """tan waits in a thread for a write in the middle: `(thread, result)`."""
    running = jd.start(new_ticket(write, mode), PYTHON)
    running.survives = survives
    result: list[jd.WriteResult] = []
    thread = threading.Thread(target=lambda: result.append(running.wait(got)), daemon=True)
    thread.start()
    until((write.folder / "half").exists, "half of the write")
    return running, thread, result


@pytest.mark.parametrize("survives", [True, False])
def test_a_second_ctrl_c_leaves_only_a_j_link_that_goes_on(write, said, survives):  # noqa: F811
    got: list[int] = []
    _running, thread, result = _waits(write, got, survives=survives)
    first = [s for s in said if "may end J-Link together with tan" in s]
    assert len(first) == (not survives)  # before any Ctrl-C
    got += [signal.SIGINT, signal.SIGINT, signal.SIGINT]
    thread.join(3 if survives else 10 * jd._STEP_S)
    assert thread.is_alive() is not survives
    (note,) = [s for s in said if s.startswith("J-Link goes on")]
    assert ("Press Ctrl-C again to end only tan." in note) is survives
    assert ("another Ctrl-C does nothing" in note) is not survives
    assert any(s.startswith("tan ends, J-Link goes on") for s in said) is survives
    write.go()
    thread.join(WAIT_S)
    assert result[0].end is (End.STILL_RUNNING if survives else End.ENDED)


@pytest.mark.parametrize("survives", [True, False])
def test_a_j_link_without_new_output_is_explained_once(write, said, monkeypatch, survives):  # noqa: F811
    monkeypatch.setattr(jd, "SILENT_S", 0.4)
    running, thread, result = _waits(write, [], survives=survives)
    until(lambda: any("it hangs" in s for s in said), "the text about a J-Link that hangs")
    thread.join(8 * jd._STEP_S)
    (text,) = [s for s in said if "it hangs" in s]
    assert thread.is_alive() and "keep it switched on" in text
    assert str(running.proc.pid) in text and str(running.folder / "stdout.log") in text
    assert ("Press Ctrl-C two times to end only tan first." in text) is survives
    write.go()
    thread.join(WAIT_S)
    assert result[0].end is End.ENDED


def test_output_that_grows_is_no_sign_of_a_hang(write, said, monkeypatch):  # noqa: F811
    monkeypatch.setattr(jd, "SILENT_S", 0.5)
    running, thread, _result = _waits(write, [])
    monkeypatch.setattr(running, "_size", iter(range(10**6)).__next__)
    thread.join(12 * jd._STEP_S)
    assert thread.is_alive() and not any("it hangs" in s for s in said)
    write.go()
    thread.join(WAIT_S)


@sees_all
def test_a_helper_program_is_named_and_may_be_ended(write, said):  # noqa: F811
    running, thread, result = _waits(write, [], mode="background")
    programs, log, over = jd.left_by(running.folder)
    assert not over and f"PID {running.proc.pid} (python" in " ".join(programs)
    write.go()
    until(lambda: any("J-Link itself has ended" in s for s in said), "the text about it")
    programs, log, over = jd.left_by(running.folder)
    (one,) = programs
    (text,) = [s for s in said if "J-Link itself has ended" in s]
    assert over and one in text and "you may end that program" in text
    refusal = messages.session_runs("/old", programs, log, over)
    assert one in refusal and "a program that was started with J-Link" in refusal
    assert "It may still be writing" not in refusal and "you may end that program" in refusal
    (write.folder / "release").touch()
    thread.join(WAIT_S)
    assert result[0].end is End.ENDED


def test_the_refusal_while_j_link_writes_warns_and_shows_a_way_out():
    text = messages.session_runs("/old", ["PID 5 (JLinkExe)"], "/log", False)
    for part in ("It may still be writing", "Keep the board switched on", "PID 5 (JLinkExe)", "/log",
                 "nothing new in its output for 10 minutes, it hangs", "end it yourself"):
        assert part in text
    assert "you may end that program" not in text


@pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")
def test_the_name_of_a_program(tmp_path):
    comm = Path(f"/proc/{os.getpid()}/comm").read_text(encoding="utf-8").strip()
    assert pt.named([os.getpid(), 2**22 + 1]) == [
        f"PID {os.getpid()} ({comm})", f"PID {2**22 + 1}"]


@pytest.mark.parametrize("direct, code, count, first_runs, over", [
    (False, None, False, False, False),  # its tan was killed: a script can still start J-Link
    (False, 255, False, False, False), (False, 0, False, False, True),
    (False, None, True, False, True),
    (True, None, False, False, True), (True, None, False, True, False), (True, 0, False, True, True)])
def test_only_a_write_that_is_provably_over_lets_the_user_end_a_program(
        tmp_path, monkeypatch, direct, code, count, first_runs, over):
    files = {"session.json": {"runId": "x"}, "started": {"direct": direct}, "process.json": {"pid": 7},
             **({} if code is None else {"exited.json": {"returncode": code}})}
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "stdout.log").write_text(
        "J-Link>exit\nScript processing completed.\n", encoding="utf-8")
    (tmp_path / "stderr.log").write_text("TAN_JLINK_STARTS=1\n" if count else "", encoding="utf-8")
    monkeypatch.setattr(jd._Looks, "marked", lambda _self: [7, 8] if first_runs else [8])
    assert jd.left_by(tmp_path)[2] is over


@pytest.mark.parametrize("files, well", [
    ({}, True), ({"started": {}, "process.json": {"started": False}}, True),  # it never ran
    ({"started": {}, "exited.json": {"returncode": 1}}, True),
    ({"started": {}, "exited.json": {"returncode": 255}}, False), ({"started": {}}, False)])
def test_a_session_ended_well_only_when_tan_saw_it(tmp_path, files, well):
    for name, data in files.items():
        (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "stdout.log").write_text("Script processing completed.\n", encoding="utf-8")
    assert jd.ended_well(tmp_path) is well


def test_the_advice_after_ending_a_j_link_does_not_say_at_once():
    text = messages.end_a_hanging_one("")
    assert "at once" not in text and "tan waits until the probe is ready" in text
