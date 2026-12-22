# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the J-Link session policy as a table, and the words for each cause."""
from __future__ import annotations

import pytest

from tan.core import jlink_output as jo
from tan.core import jlink_session as js
from tan.core.jlink_session import Cause, Identity, Kind, Outcome, Step
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH, PRE_TARGET_CRASH_STDERR,
)

BEFORE, AFTER = Outcome.CRASHED_BEFORE_TARGET, Outcome.CRASHED_AFTER_TARGET
TRANSIENT = {BEFORE, AFTER, Outcome.TIMED_OUT, Outcome.PROBE_LOST}
#: kind -> {outcome: tries in all}; every outcome that is not listed is never repeated.
TRIES = {
    Kind.IDENTIFY: {o: 3 for o in TRANSIENT},
    Kind.READ: {o: 3 for o in TRANSIENT},
    Kind.RAM_LOAD: {BEFORE: 3},
    Kind.MRAM_WRITE: {BEFORE: 2},
    Kind.RESET: {},
}


@pytest.mark.parametrize("kind", Kind)
@pytest.mark.parametrize("outcome", Outcome)
def test_the_policy_table(kind, outcome):
    if outcome is Outcome.OK:
        assert js.next_step(kind, outcome, 1) is Step.DONE
        return
    again = Step.IDENTIFY_THEN_RETRY if kind is Kind.MRAM_WRITE else Step.RETRY
    tries = TRIES[kind].get(outcome, 1)
    for n in range(1, 5):
        assert js.next_step(kind, outcome, n) is (again if n < tries else Step.STOP)


@pytest.mark.parametrize("kind", Kind)
@pytest.mark.parametrize("outcome", [o for o in Outcome if o is not Outcome.OK])
def test_the_wrong_chip_the_hp_core_or_a_survivor_bars_every_repeat(kind, outcome):
    for identity in Identity:
        assert js.next_step(kind, outcome, 1, identity=identity) is Step.STOP
    assert js.next_step(kind, outcome, 1, stopped=False) is Step.STOP


@pytest.mark.parametrize("outcome", [o for o in Outcome if o is not Outcome.OK])
def test_a_read_that_halts_the_core_is_repeated_only_before_the_target(outcome):
    want = Step.RETRY if outcome is BEFORE else Step.STOP
    assert js.next_step(Kind.READ, outcome, 1, halts=True) is want


@pytest.mark.parametrize("outcomes,state", [
    ([Outcome.OK], "done"), ([BEFORE, Outcome.OK], "done"), ([], "not-started"),
    ([BEFORE], "not-started"), ([BEFORE, BEFORE], "not-started"), ([AFTER], "unknown"),
    ([BEFORE, AFTER], "unknown"), ([Outcome.TIMED_OUT], "unknown"), ([Outcome.FAILED], "unknown"),
])
def test_the_write_state(outcomes, state):
    assert js.write_state(Kind.MRAM_WRITE, outcomes) == state
    assert js.write_state(Kind.READ, outcomes) is None


# ── sorting an attempt ──────────────────────────────────────────────────────


@pytest.mark.parametrize("args,kw,outcome", [
    ((PRE_TARGET_CRASH, PRE_TARGET_CRASH_STDERR, 139), {}, BEFORE),
    ((POST_TARGET_CRASH, "", 139), {}, AFTER),
    (("", "", 139), {}, AFTER),  # no output proves nothing
    (("", "could not spawn", -1), {"started": False}, Outcome.JLINK_MISSING),
    ((CONNECTED_BANNER, "", -1), {"timed_out": True}, Outcome.TIMED_OUT),
    (("Script processing completed.\n", "", 0), {}, Outcome.OK),
    (("", "", 0), {"problem": "no completion line"}, Outcome.FAILED),
    (("Cannot connect to J-Link.\n", "", 1), {}, Outcome.PROBE_LOST),
    (("Cannot connect to J-Link.\n", "", 1), {"probe_seen": False}, Outcome.NO_PROBE),
    (("VTref=0.000V\nCannot connect to target.\n", "", 1), {}, Outcome.NO_TARGET_POWER),
    (("VTref=1.780V\nCannot connect to target.\n", "", 1), {}, Outcome.CORE_UNREACHABLE),
    (("", "", 1), {}, Outcome.FAILED),
])
def test_classify(args, kw, outcome):
    assert js.classify(*args, **kw) is outcome


def test_a_crash_with_newer_exec_result_lines_is_placed_the_same():
    """SYNTHETIC wording of V9.88 and later in a recorded V9.74 crash."""
    text = PRE_TARGET_CRASH.replace("AutoUpdateFW\n", "AutoUpdateFW\nOK (returned: 0)\n")
    assert text != PRE_TARGET_CRASH and js.classify(text, "", 139) is BEFORE


def test_identity_in():
    facts = jo.read(CONNECTED_BANNER)
    assert js.identity_in(facts, "0x0BE12477") is Identity.WRONG_CHIP
    assert js.identity_in(facts, "0x4C013477") is None and js.identity_in(facts, None) is None
    hp = "AP[2] (APAddr 0x00200000): AHB-AP\nAP[2]: Core found\n"
    assert js.identity_in(jo.read(hp), None) is Identity.HP_CORE


# ── what is sent, what is said ──────────────────────────────────────────────


def test_the_command_line_and_the_preamble():
    assert js.session_argv(("-ExitOnError", "1")) == [
        "JLinkExe", "-NoGui", "1", "-ExitOnError", "1", js.SCRIPT_OPTION]
    assert js.full_script("exit\n") == "exec DisableAutoUpdateFW\nexit\n"
    assert all(js.time_limit_s(kind) > 0 for kind in Kind)


def _result(kind, outcome, text="", tries=1, **kw):
    rows = tuple(js.Attempt("x", kind, n + 1, outcome, 139) for n in range(tries))
    return js.SessionResult(kind, outcome, js.cause_of(outcome), rows, None, (jo.read(text),),
                            limit_s=60.0, write_state=js.write_state(kind, [outcome]), **kw)


def test_no_power_has_the_voltage_and_the_next_step():
    assert _result(Kind.READ, Outcome.NO_TARGET_POWER, "VTref=0.000V\n").message() == (
        "The probe works, but the board has no power (target voltage 0.0 V). Switch the board "
        "on and run the command again.")


@pytest.mark.parametrize("outcome", [o for o in Outcome if js.cause_of(o)])
def test_every_cause_has_a_cause_and_a_next_step(outcome):
    text = _result(Kind.READ, outcome, "VTref=0.100V\n").message()
    assert len(text.split(". ")) == 2 and text.endswith(".") and "\n" not in text


def test_the_messages_of_a_session_that_may_have_changed_the_board():
    crash = _result(Kind.MRAM_WRITE, AFTER, returncode=139).message()
    assert "crashed (exit 139)" in crash and "write state is unknown" in crash
    assert "may already have been sent" in _result(Kind.RESET, Outcome.TIMED_OUT).message()
    assert "may already" not in _result(Kind.RESET, BEFORE).message()
    assert "on each of 3 tries" in _result(Kind.READ, AFTER, tries=3).message()
    assert "End the J-Link process" in _result(Kind.READ, Outcome.TIMED_OUT, stopped=False).message()


def test_a_crash_of_a_known_bad_version_says_what_to_install():
    text = "SEGGER J-Link Commander V9.40 (Compiled x)\n"
    assert "install V9.46 or newer" in _result(Kind.READ, AFTER, text).message()


def test_causes():
    assert js.cause_of(Outcome.OK) is None and js.cause_of(Outcome.FAILED) is None
    assert js.cause_of(Outcome.FAILED, Identity.WRONG_CHIP) is Cause.WRONG_CHIP
    assert {js.cause_of(o) for o in Outcome} | {Cause.WRONG_CHIP, None} == {*Cause, None}
