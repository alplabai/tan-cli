# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the board tests and the M55 that J-Link does not halt for a write. `tan flash` halts it in
sessions of its own. Those are no hidden retries, and a flash that did not hold the core, or left it halted, is no
good one. The boot list test runs the real tan against both cores (`tests.commands.test_flash_other_core.Resets`)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tan.core.jlink_session import Again, most
from tests.commands.test_flash_other_core import HALTED, HP, RESET, RUNS
from tests.core.test_other_core import _Chip
from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    SPOT, _area, _no_visible_jlinks, _own_flash_backup_store, _real, _write_session_of_a_test_double,
    bench, blj, blt, pytestmark)
from tests.scripts.test_board_repeat_judge import BACK, CHECK, FREE, GOOD, HALT, HOLD, WRITE
from tests.scripts.test_board_repeat_test import FLASH, _bench, _clean, _run, brt  # noqa: F401

HELD = {"state": "held", "tries": 1}
SILENT = {"state": "not-held", "reason": "no-answer", "tries": 0, "startedByList": False}


def _names(sessions):
    return ",".join(s["session"] for s in sessions)


# ── how many sessions a flash needs ─────────────────────────────────────────


@pytest.mark.parametrize("sessions, core, jlink, repeats", [
    (GOOD, HELD, {}, 0),
    (GOOD[:-1], HELD, {"reset": "not-sent"}, 0),
    ([*GOOD, FREE, CHECK], HELD, {}, 0),  # the reset did not start it, so tan did
    ([*GOOD, CHECK, CHECK], {**HELD, "silentAfterReset": True}, {}, 0),
    ([CHECK] * 3 + [HALT, WRITE, BACK], SILENT, {}, 0),
    ([CHECK, HOLD, HALT, CHECK, WRITE, HALT, CHECK, WRITE, BACK, CHECK], HELD, {"oldDataRetry": {}}, 0),
    # More than that is a repeat, also when every session ended well.
    ([CHECK, *GOOD], HELD, {}, 1),
    ([*GOOD, CHECK], HELD, {}, 1),
    ([CHECK, HOLD, *GOOD], {**HELD, "tries": 2}, {}, 2),
    ([CHECK] * 4 + [HALT, WRITE, BACK], SILENT, {}, 1),
    # A crash, and the next try: the list shows it, and it counts once.
    ([{**CHECK, "outcome": "crashed-before-target", "returncode": -11}, {**CHECK, "attempt": 2}, *GOOD[1:]],
     HELD, {}, 1),
    # A session is missing: nobody knows.
    (GOOD[1:], HELD, {}, None), ([s for s in GOOD if s is not HOLD], HELD, {}, None),
    (GOOD[:-1], HELD, {}, None), ([CHECK] * 2 + [HALT, WRITE, BACK], SILENT, {}, None),
    (GOOD, {"state": "held"}, {}, None), (GOOD, {**HELD, "tries": True}, {}, None), (GOOD, None, {}, None)])
def test_only_what_a_flash_does_not_need_is_a_hidden_retry(sessions, core, jlink, repeats):
    entry = {"id": "m55_he", "status": "ok", "jlink": {"reset": "pin-reset", "otherCore": core, **jlink}}
    envelope = {"issues": [], "data": {
        "connection": {"cause": None, "attempts": sessions}, "entries": [entry]}}
    assert brt.hidden_retries("flash", envelope) == repeats


def test_a_stopped_flash_checks_and_frees_the_core_and_that_is_no_repeat():
    jlink = {"haltCheck": {"tries": 1}, "otherCore": {"state": None, "tries": 1, "released": True}}
    for extra, repeats in ((0, 0), (1, 1)):
        envelope = {"issues": [], "data": {"entries": [{"id": "x", "jlink": jlink}], "connection": {
            "cause": None, "attempts": [CHECK] * extra + [CHECK, HOLD, HALT, CHECK, FREE]}}}
        assert blj.flash_retries(envelope, "ok") == repeats


# ── the board repeat test ───────────────────────────────────────────────────


@pytest.mark.parametrize("case, shown", [
    ({}, "held: 4"),
    ({"otherCore": SILENT, "sessions": _names([CHECK] * 3 + [HALT, WRITE, BACK])},
     "no core answered, and no program for it: 4")])
def test_the_usual_boards_pass(tmp_path, case, shown):
    code, record, text = _run(_bench(tmp_path, flash=case), *FLASH)
    assert code == 3 and record["reasons"] == [], text
    assert f"| The other Cortex-M55 during a flash | {shown} |" in text and "| flash | 3 of 3" in text


LEFT, NOT_HELD = "flash.other-core-left-halted", "flash.other-core-not-held"


@pytest.mark.parametrize("case, why", [
    # A good write, and exit code 0.
    ({"notes": [[LEFT, "warning"]], "otherCore": {"leftHalted": "reset-not-seen", "released": None}},
     "after the flash the other Cortex-M55 may still be halted"),
    ({"notes": [[NOT_HELD, "warning"]], "otherCore": {"state": "not-stopped", "tries": 3}},
     "tan did not hold the other Cortex-M55 during the write"),
    # The words count also without the warning.
    ({"otherCore": {"state": "not-stopped"}}, "tan did not hold the other"),
    ({"otherCore": {"state": "not-known"}}, "tan did not hold the other"),
    ({"otherCore": {**SILENT, "startedByList": True}}, "tan did not hold the other"),
    ({"otherCore": {**SILENT, "startedByList": None}}, "tan did not hold the other"),
    ({"otherCore": {**SILENT, "reason": "another-answer"}}, "tan did not hold the other"),
    ({"set": {"data/entries/0/jlink/otherCore": None}}, "tan did not say whether it held"),
    ({"errors": ["flash.other-core-not-stopped"]}, "tan reported an error")])
def test_a_core_that_was_not_held_or_stays_halted_fails_the_flash_and_ends_the_stage(tmp_path, case, why):
    code, record, text = _run(_bench(tmp_path, flash2=case), *FLASH)
    assert code == 1 and why in text, text
    assert [r["result"] for r in record["runs"] if r["kind"] == "flash"] == ["ok", "failed"]


def test_a_core_that_halted_only_at_the_second_try_is_no_pass(tmp_path):
    again = {"otherCore": {"tries": 2}, "sessions": _names([CHECK, HOLD, *GOOD])}
    code, _record, text = _run(_bench(tmp_path, flash2=again), *FLASH)
    assert code == 1 and "too many hidden retries in the flash runs: 2, at most 0 allowed" in text


# ── the board boot list test, with the real tan ─────────────────────────────


def _cores(record):
    """`jlink.otherCore` of each flash, in the order of the run. The files of the runs in the real list
    replace those of the same name in the area."""
    return [json.loads(Path(r["output"]).read_text())["data"]["entries"][0]["jlink"]["otherCore"]
            for r in record["runs"] if r["kind"] == "flash"]


@pytest.mark.parametrize("after_reset, state, sent", [
    (lambda _starts: RUNS | RESET, "held", {"halt", "check", "release"}),
    # No program for the core: its port may answer nothing.
    (lambda starts: RUNS | RESET if starts else None, "not-held", {"halt", "check", "release"}),
    # The reset does not start a held core, so tan lets it go on.
    (lambda _starts: HALTED | RESET, "held", {"halt", "check", "release"})])
def test_all_groups_pass_and_no_session_is_a_hidden_retry(bench, after_reset, state, sent):  # noqa: F811
    bench.link.after_reset = after_reset
    code, record, text = bench.run(*_real(bench), *SPOT)
    assert code == 4 and bench.holds() == bench.content, text
    assert [r["retries"] for r in record["runs"]] == [0] * len(record["runs"])
    found = _cores(record)
    assert state in {c["state"] for c in found}
    names = {a["session"] for r in record["runs"] if r["kind"] == "flash"
             for a in json.loads(Path(r["output"]).read_text())["data"]["connection"]["attempts"]}
    assert {f"other core {name}" for name in sent} <= names
    # `--no-reset`: the core stays halted, and that is right. It also stays so in the next flash, which stops.
    left = {c.get("leftHalted") for c in found}
    assert "halted-by-earlier-tan" in left and left <= {None, "no-reset", *blj.FOUND_HALTED}
    assert all(c["released"] is not True for c in found if c.get("leftHalted"))


def test_a_silent_port_and_a_bad_list_pass(bench):  # noqa: F811
    """tan cannot know then whether the list starts a program on that core, and warns."""
    bench.link.chip.dead = (HP.address,)
    code, record, text = bench.run(*_area())
    assert code == 4, text
    assert any(NOT_HELD in r["warningCodes"] for r in record["runs"])
    assert "hold" not in bench.link.log


def test_a_core_that_does_not_halt_stops_the_test_before_a_write(bench):  # noqa: F811
    bench.link.chip.halts = False
    code, record, text = bench.run(*_real(bench, "B1"))
    assert code == 1 and "flash.other-core-not-stopped" in text
    assert bench.link.log.count("hold") == most(Again.NO_HALT) and "write" not in bench.link.log
    assert bench.holds() == bench.content and record["runs"][-1]["kind"] == "flash"


def test_a_reset_that_did_not_reach_the_core_fails_and_the_old_content_comes_back(bench):  # noqa: F811
    """A good write with exit code 0. The next flash holds the core again."""
    resets = []

    def after_reset(_starts):
        resets.append(1)
        return HALTED if len(resets) == 2 else RUNS | RESET  # 1: before B2, 2: the first flash of both

    bench.link.after_reset = after_reset
    code, record, text = bench.run(*_real(bench, "B2"))
    assert code == 1 and "after the flash the other Cortex-M55 may still be halted" in text
    assert [r["stage"] for r in record["runs"] if r["kind"] == "flash"] == [
        "preparation", "B2", "way back, m55_hp off", "way back", "way back"]
    [found] = [c for c in _cores(record) if c.get("leftHalted") == "reset-not-seen"]
    assert found["state"] == "held" and bench.holds() == bench.content and bench.hp_crashes == 0


def test_a_stop_that_leaves_the_core_halted_fails(bench):  # noqa: F811
    def fault(n, envelope):
        if n == 1:
            envelope["data"]["entries"][0]["jlink"]["otherCore"].update(
                leftHalted="release-failed", released=None)

    bench.fault = fault
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and "the other Cortex-M55 may still be halted after tan had stopped" in text
    assert bench.holds() == bench.content


@pytest.mark.parametrize("words", [{"state": "not-held", "reason": "another-answer"}, {}])
def test_a_write_without_the_hold_ends_the_test(bench, words):  # noqa: F811
    """Nobody knows whether a program restarted the chip in it."""
    def fault(n, envelope):
        if n == 2:
            envelope["data"]["entries"][0]["jlink"]["otherCore"].update(words)
            envelope["issues"].append({"code": NOT_HELD, "severity": "warning", "message": ""})

    bench.fault = fault
    code, record, text = bench.run(*_real(bench, "B1"))
    assert code == 1 and "tan did not hold the other Cortex-M55 during the write" in text
    assert record["runs"][-1]["kind"] == "flash" and bench.flashes == 2


def test_the_model_of_the_port_is_the_one_of_the_recordings(bench):  # noqa: F811
    assert type(bench.link.chip) is _Chip


def test_the_sessions_of_the_other_core_end_a_wait_too(tmp_path, monkeypatch):
    """The result does not name their transcripts. Without them one long session would seem to run all that time."""
    test, paths = object.__new__(blt.Test), []
    test.longest = 0
    for name, ended in (("flash-sessions", 140), ("other-core-check", 120), ("old", 50)):
        paths.append(tmp_path / f"{name}.log")
        paths[-1].write_text("")
        os.utime(paths[-1], (ended, ended))
    monkeypatch.setattr(blt.time, "time", lambda: 145)
    test._keep_transcripts({"data": {"transcriptPath": str(paths[0])}}, tmp_path / "x", 100)
    assert test.longest == 20
