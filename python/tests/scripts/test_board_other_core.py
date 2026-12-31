# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the board tests and the M55 that J-Link does not halt for a write. `tan flash` halts it in
sessions of its own. Those are no hidden retries, and a flash that did not hold the core, or left it halted, is no
good one. The boot list test runs the real tan against both cores (`tests.commands.test_flash_other_core.Resets`)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tan.core.jlink_session import Again, most
from tests.commands.test_flash_other_core import HALTED, HP, RESET, RUNS
from tests.core.test_other_core import _Chip
from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    SPOT, _area, _no_visible_jlinks, _own_flash_backup_store, _real, _write_session_of_a_test_double,
    bench, blj, blt, pytestmark)
from tests.scripts.test_board_repeat_judge import BACK, CHECK, FREE, GOOD, HALT, HOLD, WRITE
from tests.scripts.test_board_repeat_test import FLASH, _bench, _clean, _flash_case, _run, brt  # noqa: F401

brj = sys.modules[brt.judge.__module__]  # board_repeat_judge.py
HELD = {"state": "held", "tries": 1}
SILENT = {"state": "not-held", "reason": "no-answer", "tries": 0, "startedByList": False, "released": None}
#: No core answers after the reset. Right only when the boot list starts none there.
QUIET = {"released": None, "silentAfterReset": True, "startedByList": False}
LEFT, NOT_HELD = "flash.other-core-left-halted", "flash.other-core-not-held"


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


# ── what the list of sessions shows, and what tan must say ──────────────────


def _envelope(sessions, *entries, warned=0):
    return {"issues": [{"code": LEFT, "severity": "warning", "message": ""}] * warned, "data": {
        "connection": {"cause": None, "attempts": sessions},
        "entries": [{"id": f"e{n}", "status": "ok", "jlink": {"reset": "pin-reset", **e}}
                    for n, e in enumerate(entries)]}}


BEFORE, ONE = GOOD[:4], {"otherCore": HELD}
AGAIN = [*BEFORE, WRITE, HALT, CHECK, WRITE, BACK, CHECK]
BAD_CHECK = {**CHECK, "outcome": "failed", "returncode": 1}


@pytest.mark.parametrize("sessions, entries, held", [
    (GOOD, [ONE], True), ([*GOOD, FREE, CHECK], [ONE], True),
    ([CHECK, HOLD, FREE, *GOOD], [ONE], True),  # the core ran while the user typed the answer
    (AGAIN, [{**ONE, "oldDataRetry": {}}], True), (GOOD * 2, [ONE, ONE], True),
    ([*[CHECK] * 3, HALT, WRITE, BACK, *GOOD], [{"otherCore": SILENT}, ONE], True),
    ([CHECK, HALT, CHECK, WRITE, HOLD, BACK, CHECK], [ONE], False),  # the halt after the write
    ([CHECK, CHECK, HOLD, HALT, WRITE, BACK, CHECK], [ONE], False),  # no check after the halt
    ([*GOOD[:3], BAD_CHECK, *GOOD[4:]], [ONE], False),
    ([*BEFORE, HOLD, *GOOD[4:]], [ONE], False), ([*BEFORE, FREE, *GOOD[4:]], [ONE], False),
    ([CHECK, HOLD, FREE, CHECK, WRITE, BACK, CHECK], [ONE], False),
    ([s for s in GOOD if s is not HOLD], [ONE], False),
    # Two writes: the second one needs a check of its own, and each entry a halt of its own.
    ([*BEFORE, WRITE, HALT, WRITE, BACK, CHECK], [{**ONE, "oldDataRetry": {}}], False),
    ([*GOOD, HALT, CHECK, WRITE, BACK, CHECK], [ONE, ONE], False),
    (AGAIN, [ONE], False)])  # more writes than the entries have
def test_the_core_is_held_at_each_write_session(sessions, entries, held):
    assert (brj.order_problem(_envelope(sessions, *entries)) is None) is held


@pytest.mark.parametrize("sessions, entries", [
    (GOOD, [{**ONE, "oldDataRetry": {}}]), (GOOD, [ONE, ONE]), ([s for s in GOOD if s is not WRITE], [ONE]),
    ([], [ONE]), (None, [ONE])])
def test_a_list_without_all_writes_is_not_known_and_so_no_pass(sessions, entries):
    entries = [{**e, "otherCore": {**HELD, "released": True}} for e in entries]
    envelope = _envelope(sessions, *entries)
    assert brj.order_problem(envelope) is None and brj.end_problem(envelope) is None
    assert brt.hidden_retries("flash", envelope) is None
    # What tan says without the list is judged all the same.
    assert brj.end_problem(_envelope(sessions, *entries[:-1], ONE)) == brj.NOT_SAID


RUNS_AGAIN = {**HELD, "released": True}
STAYS = {**HELD, "released": False, "stayedHalted": True, "leftHalted": "no-reset"}
NO_RESET = {"reset": "not-sent"}


@pytest.mark.parametrize("sessions, entry, warned, good", [
    (GOOD, {"otherCore": RUNS_AGAIN}, 0, True), ([*GOOD, FREE, CHECK], {"otherCore": RUNS_AGAIN}, 0, True),
    ([*GOOD[:-1], CHECK, FREE], {**NO_RESET, "otherCore": RUNS_AGAIN}, 0, True),
    ([*GOOD, CHECK, CHECK], {"otherCore": {**HELD, **QUIET}}, 0, True),
    (GOOD[:-1], {**NO_RESET, "otherCore": STAYS}, 1, True),
    (GOOD[:-1], {**NO_RESET, "otherCore": STAYS}, 0, False),
    # None of the three, or two of them.
    (GOOD, {"otherCore": HELD}, 0, False), (GOOD, {"otherCore": {**HELD, "released": None}}, 0, False),
    (GOOD, {"otherCore": {**HELD, "released": False, "stayedHalted": True}}, 0, False),
    (GOOD, {"otherCore": {**STAYS, "released": True}}, 1, False),
    (GOOD, {"otherCore": {**HELD, **QUIET, "released": True}}, 0, False),
    (GOOD, {"otherCore": {**HELD, "released": "yes"}}, 0, False),
    (GOOD, {"otherCore": {"state": "held", "tries": 0}}, 0, False), (GOOD, {}, 0, False),
    # The list starts a program there, or tan does not know it.
    *((GOOD, {"otherCore": {**HELD, **QUIET, "startedByList": word}}, 0, False) for word in (True, None)),
    (GOOD, {"otherCore": {**HELD, "released": None, "silentAfterReset": True}}, 0, False),
    # `released`, but no session shows it.
    (GOOD[:-1], {"otherCore": RUNS_AGAIN}, 0, False), (GOOD, {**NO_RESET, "otherCore": RUNS_AGAIN}, 0, False)])
def test_tan_says_what_became_of_the_core(sessions, entry, warned, good):
    assert (brj.end_problem(_envelope(sessions, entry, warned=warned)) is None) is good


@pytest.mark.parametrize("core", [RUNS_AGAIN, {**HELD, **QUIET}])
def test_a_core_cannot_run_and_stay_halted(core):
    sessions = [*GOOD, CHECK, CHECK] if "silentAfterReset" in core else GOOD
    for stayed, problem in ((False, None), (True, brj.NOT_SAID)):
        assert brj.end_problem(_envelope(sessions, {"otherCore": {**core, "stayedHalted": stayed}})) == problem


@pytest.mark.parametrize("sessions, second, good", [
    ([*GOOD, HOLD], None, False), ([*GOOD, HOLD, CHECK], None, True),
    (GOOD * 2, RUNS_AGAIN, True), ([*GOOD[:-1], *GOOD], RUNS_AGAIN, False),  # the only check is of the next entry
    ([*GOOD, HOLD, *GOOD], RUNS_AGAIN, False),
    ([*GOOD, *[CHECK] * 3, HALT, WRITE, BACK], SILENT, True),
    ([*GOOD[:-1], *[CHECK] * 3, HALT, WRITE, BACK], SILENT, False),
    ([*GOOD, HALT, WRITE, BACK], {"state": "not-known", "tries": 0}, True)])
def test_only_a_check_of_this_entry_after_the_last_halt_shows_that_the_core_runs(sessions, second, good):
    entries = [{"otherCore": core} for core in (RUNS_AGAIN, second) if core]
    assert (brj.end_problem(_envelope(sessions, *entries)) is None) is good


def test_each_entry_needs_its_own_warning():
    entries = [{**NO_RESET, "otherCore": STAYS}] * 2
    assert brj.end_problem(_envelope(GOOD[:-1] * 2, *entries, warned=2)) is None
    assert brj.end_problem(_envelope(GOOD[:-1] * 2, *entries, warned=1)) == brj.NOT_SAID


def test_only_the_first_flash_may_replace_a_list_that_starts_a_program_there():
    """`startedByList` is about the list before the flash."""
    envelope = _envelope([*GOOD, CHECK, CHECK], {"otherCore": {**HELD, **QUIET, "startedByList": True}})
    assert brj.end_problem(envelope, first=True) is None and brj.end_problem(envelope) == brj.NOT_SAID


@pytest.mark.parametrize("sessions, core, warned, before, good", [
    ([*BEFORE, FREE], {"released": True}, 0, False, True),
    (BEFORE, {"leftHalted": "halted-before-tan"}, 1, False, True),
    (BEFORE, {"leftHalted": "halted-by-earlier-tan"}, 1, True, True),
    (BEFORE, {"leftHalted": "halted-by-earlier-tan"}, 1, False, False),
    (BEFORE, {"leftHalted": "halted-by-earlier-tan"}, 0, True, False),
    (BEFORE, {"leftHalted": "no-reset"}, 1, True, False), (BEFORE, {"released": None}, 0, True, False),
    (BEFORE, {"released": True}, 0, False, False), ([*BEFORE, FREE, HOLD], {"released": True}, 0, False, False)])
def test_a_stop_gives_the_core_back_or_says_who_halted_it(sessions, core, warned, before, good):
    """`before`: the flash before it in this run left the core halted."""
    envelope = _envelope(sessions, {"reset": None, "otherCore": {"state": None, "tries": 1, **core}}, warned=warned)
    problem, halted = blj.other_core_problem(envelope, False, False, before)
    assert (problem is None) is good and halted is ("leftHalted" in core)


@pytest.mark.parametrize("sessions, fits", [(GOOD, True), ([s for s in GOOD if s is not HOLD], False)])
def test_a_judged_flash_has_the_right_order(tmp_path, sessions, fits):
    """The boot list test judges the end of the flash itself (`may_stay`), but not the order."""
    envelope, image, _held = _flash_case(tmp_path)
    envelope["data"]["connection"]["attempts"] = sessions
    envelope["data"]["entries"][0]["jlink"]["otherCore"].update(released=None)
    for may_stay, reason in ((True, "" if fits else brj.NO_ORDER), (False, brj.NOT_SAID if fits else brj.NO_ORDER)):
        assert brt.judge("flash", 0, envelope, image, {1: "x"}, may_stay=may_stay)[1] == reason


# ── the board repeat test ───────────────────────────────────────────────────


@pytest.mark.parametrize("case, shown, code", [
    ({}, "held: 4", 3),
    ({"otherCore": SILENT, "sessions": _names([CHECK] * 3 + [HALT, WRITE, BACK])},
     "no core answered, and no program for it: 4", 2),
    ({"otherCore": QUIET, "sessions": _names([*GOOD, CHECK, CHECK])}, "held: 4", 2)])
def test_the_flashes_of_the_usual_boards_are_good(tmp_path, case, shown, code):
    """Without a program for the core they test nothing about it (test_board_other_core_tested.py)."""
    got, record, text = _run(_bench(tmp_path, flash=case), *FLASH, "--without-other-core")
    assert got == code and len(record["reasons"]) == (code == 2) and "failed" not in text, text
    assert f"| The other Cortex-M55 during a flash | {shown} |" in text and "| flash | 3 of 3" in text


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
    ({"otherCore": {"leftHalted": "reset-not-seen", "released": None}},
     "after the flash the other Cortex-M55 may still be halted"),
    # Exit code 0, no warning, and `held`.
    ({"otherCore": {"released": False, "stayedHalted": True}}, "tan did not say how it left"),
    ({"otherCore": {"released": None}}, "tan did not say how it left"),
    ({"otherCore": {**QUIET, "startedByList": True}, "sessions": _names([*GOOD, CHECK, CHECK])},
     "tan did not say how it left"),
    *(({"sessions": _names(sessions)}, "does not show that the other Cortex-M55 was held") for sessions in (
        [CHECK, HALT, CHECK, WRITE, HOLD, BACK, CHECK], [CHECK, CHECK, HOLD, HALT, WRITE, BACK, CHECK],
        [*BEFORE, FREE, *GOOD[4:], CHECK])),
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


def _says(number, *, warned=False, without=None, **words):
    """Flash `number` says this about the other core. `without`: the name of sessions that are not in its list."""
    def fault(n, envelope):
        if n != number:
            return
        core = envelope["data"]["entries"][0]["jlink"]["otherCore"]
        core.pop("leftHalted", None)
        core.update(words)
        envelope["issues"] = [i for i in envelope["issues"] if i["code"] != LEFT] + warned * [
            {"code": LEFT, "severity": "warning", "message": ""}]
        rows = envelope["data"]["connection"]["attempts"]
        rows[:] = [r for r in rows if r["session"] != without]
    return fault


NOTHING_SAID, NO_FREE = {"released": None, "stayedHalted": True}, "other core release"


@pytest.mark.parametrize("group, fault, why", [
    # After `--no-reset`, in a flash of the preparation and in a counted one.
    ("B1", _says(1, **NOTHING_SAID), "tan did not say how it left"),
    ("B1", _says(2, **NOTHING_SAID), "tan did not say how it left"),
    ("B1", _says(2, released=True), "tan did not say how it left"),
    ("B1", _says(2, released=True, stayedHalted=False), "does not show that the other Cortex-M55 runs again"),
    # The first flash of B3 stops before its write, and no flash came before it.
    ("B3", _says(1, without=NO_FREE, **NOTHING_SAID), "tan did not say how it left"),
    ("B3", _says(1, without=NO_FREE, warned=True, leftHalted="halted-by-earlier-tan", **NOTHING_SAID),
     "but the flash before had not"),
    ("B2", _says(2, released=None, silentAfterReset=True, startedByList=False), "the list starts a program on it")])
def test_tan_leaves_the_core_in_another_state_than_it_says(bench, group, fault, why):  # noqa: F811
    bench.fault = fault
    code, _record, text = bench.run(*_real(bench, group))
    assert code == 1 and why in text and bench.holds() == bench.content, text


def test_a_write_without_a_halt_in_the_list_ends_the_test(bench):  # noqa: F811
    bench.fault = _says(2, warned=True, without="other core halt", leftHalted="no-reset", released=False)
    code, record, text = bench.run(*_real(bench, "B1"))
    assert code == 1 and "does not show that the other Cortex-M55 was held" in text and bench.flashes == 2
    assert record["runs"][-1]["kind"] == "flash"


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
