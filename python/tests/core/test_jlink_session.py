# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the J-Link session policy as a table, and the words for each cause."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import jlink_output as jo
from tan.core import jlink_session as js
from tan.core.jlink_session import Cause, Identity, Kind, Outcome, Step
from tan.core.jlink_stop_messages import Cut, interrupted
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH, PRE_TARGET_CRASH_STDERR,
)

BEFORE, AFTER = Outcome.CRASHED_BEFORE_TARGET, Outcome.CRASHED_AFTER_TARGET
HUNG_BEFORE = Outcome.HUNG_BEFORE_TARGET
UNTOUCHED = {BEFORE: 3, HUNG_BEFORE: 2}
#: kind -> {outcome: tries in all}; every outcome that is not listed is never repeated.
TRIES = {
    Kind.IDENTIFY: {BEFORE: 3, AFTER: 3, Outcome.TIMED_OUT: 2, Outcome.PROBE_LOST: 2,
                    Outcome.PROBE_NOT_OPENED: 2, Outcome.HUNG: 2, HUNG_BEFORE: 2},
    Kind.ATTACH: UNTOUCHED,
    Kind.READ: UNTOUCHED,
    Kind.RAM_LOAD: UNTOUCHED,
    Kind.MRAM_WRITE: {},
    Kind.RESET: {},
}
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"


@pytest.mark.parametrize("connects", [False, True])
@pytest.mark.parametrize("kind", Kind)
@pytest.mark.parametrize("outcome", Outcome)
def test_the_policy_table(kind, outcome, connects):
    if outcome is Outcome.OK:
        assert js.next_step(kind, outcome, 1, connects=connects) is Step.DONE
        return
    tries = TRIES[kind].get(outcome, 1)
    if connects and outcome not in UNTOUCHED:  # whatever its kind, `connect` can reset the board
        tries = 1
    for n in range(1, 5):
        want = Step.RETRY if n < tries else Step.STOP
        assert js.next_step(kind, outcome, n, connects=connects) is want


@pytest.mark.parametrize("kind", Kind)
@pytest.mark.parametrize("outcome", [o for o in Outcome if o is not Outcome.OK])
def test_what_bars_every_repeat(kind, outcome):
    for identity in Identity:
        assert js.next_step(kind, outcome, 1, identity=identity) is Step.STOP
    assert js.next_step(kind, outcome, 1, stopped=False) is Step.STOP
    assert js.next_step(kind, outcome, 1, reset_seen=True) is Step.STOP


def test_connects():
    assert js.connects("si SWD\nConnect\nexit\n")
    assert not js.connects("exec InhibitConnectRetries = 1\nSWDReadDP 0\n")


@pytest.mark.parametrize("outcomes,read_back,state", [
    ([Outcome.OK], True, "done"), ([BEFORE, Outcome.OK], True, "done"),
    ([Outcome.OK], False, "unknown"), ([], False, "not-started"), ([BEFORE], False, "not-started"),
    ([Outcome.JLINK_NOT_STARTED], False, "not-started"), ([AFTER], True, "unknown"),
    ([BEFORE, AFTER], False, "unknown"), ([Outcome.TIMED_OUT], False, "unknown"),
    ([Outcome.FAILED], False, "unknown"),
])
def test_the_write_state(outcomes, read_back, state):
    assert js.write_state(Kind.MRAM_WRITE, outcomes, read_back=read_back) == state
    assert js.write_state(Kind.READ, outcomes) is None


def test_the_command_limit_leaves_room_for_a_longer_session():
    assert js.command_limit_s(300.0) == 900.0 and js.command_limit_s(5000.0) > 5000.0


# ── sorting an attempt ──────────────────────────────────────────────────────


@pytest.mark.parametrize("args,kw,outcome", [
    ((PRE_TARGET_CRASH, PRE_TARGET_CRASH_STDERR, 139), {}, BEFORE),
    ((POST_TARGET_CRASH, "", 139), {}, AFTER),
    ((PRE_TARGET_CRASH, "", 0xC0000005), {}, BEFORE),
    (("", "", 139), {}, AFTER),  # no output proves nothing
    (("", "", 7), {}, AFTER),  # every try of the wrapper crashed
    (("", "could not spawn", -1), {"started": False}, Outcome.JLINK_NOT_STARTED),
    ((CONNECTED_BANNER, "", -1), {"timed_out": True}, Outcome.TIMED_OUT),
    ((PRE_TARGET_CRASH, "", -1), {"timed_out": True}, Outcome.TIMED_OUT),
    ((PRE_TARGET_CRASH, "", -1), {"timed_out": True, "hung": True}, Outcome.HUNG),
    ((PRE_TARGET_CRASH, "", -1), {"timed_out": True, "hung": True, "idle": True}, HUNG_BEFORE),
    # it went on while tan stopped it
    ((POST_TARGET_CRASH, "", -1), {"timed_out": True, "hung": True, "idle": True}, Outcome.HUNG),
    (("Script processing completed.\n", "", 0), {}, Outcome.OK),
    (("", "", 0), {"problem": "no completion line"}, Outcome.FAILED),
    (("Cannot connect to J-Link.\n", "", 1), {}, Outcome.PROBE_NOT_OPENED),
    (("No emulators connected.\n", "", 1), {}, Outcome.PROBE_LOST),
    (("Cannot connect to J-Link.\n", "", 1), {"probe_seen": False}, Outcome.NO_PROBE),
    (("S/N: 1\nCannot connect to J-Link.\n", "", 1), {}, Outcome.FAILED),  # it was opened
    (("Connecting to J-Link ...FAILED: Cannot connect to the probe/programmer.\n", "", 0),
     {"problem": "x"}, Outcome.PROBE_BUSY),
    (("Connecting to J-Link ...FAILED\n", "", 0), {"problem": "x"}, Outcome.PROBE_NOT_OPENED),
    (("VTref=0.000V\nCannot connect to target.\n", "", 1), {}, Outcome.NO_TARGET_POWER),
    (("VTref=1.780V\nCannot connect to target.\n", "", 1), {}, Outcome.CORE_UNREACHABLE),
    (("", "", 1), {}, Outcome.FAILED),
])
def test_classify(args, kw, outcome):
    assert js.classify(*args, **kw) is outcome


@pytest.mark.parametrize("ending", [
    {"returncode": 0}, {"returncode": 139}, {"returncode": -1, "timed_out": True}])
def test_a_refused_firmware_block_stops_everything(ending):
    """SYNTHETIC: the recorded answer to an unknown `exec`, below this one."""
    text = PRE_TARGET_CRASH.replace("AutoUpdateFW\n", "AutoUpdateFW\nERROR: Command not found.\n")
    outcome = js.classify(text, "", **ending)
    assert outcome is Outcome.FIRMWARE_BLOCK_FAILED
    assert js.next_step(Kind.IDENTIFY, outcome, 1) is Step.STOP


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_a_recorded_failed_connect_is_not_a_lost_probe(version):
    """The session selects no probe, so its healthy part has `J-Link connection not
    established yet`. On 2725d5c5 that made it a lost probe, repeated three times, and each
    try can reset the board."""
    text = (RECORDED / version / "connect-wrong-ap.txt").read_text(encoding="utf-8")
    problem = jo.session_problem(jo.read(text))
    assert js.classify(text, "", 0, problem=problem) is Outcome.CORE_UNREACHABLE


def test_the_recorded_crashes():
    """Only a probe selected with `SelectEmuBySN` makes the place of the crash certain."""
    crash = {n: (RECORDED / "V9.74" / f"crash-{n}.txt").read_text(encoding="utf-8")
             for n in ("open", "flash-ram")}
    assert js.classify(crash["flash-ram"], "", 139) is BEFORE
    assert js.classify(crash["open"], "", 139) is AFTER


def test_a_crash_with_newer_exec_result_lines_is_placed_the_same():
    """SYNTHETIC: the V10.16 result line in a recorded V9.74 crash."""
    text = PRE_TARGET_CRASH.replace("AutoUpdateFW\n", "AutoUpdateFW\nOK (returned: 0)\n")
    assert text != PRE_TARGET_CRASH and js.classify(text, "", 139) is BEFORE


def test_identity_in():
    facts = jo.read(CONNECTED_BANNER)
    assert js.identity_in(facts, "0x0BE12477") is Identity.WRONG_CHIP
    assert js.identity_in(facts, "0x4C013477") is None and js.identity_in(facts, None) is None
    # A wrapper started J-Link twice, and the second time another board answered.
    twice = jo.read(CONNECTED_BANNER + "Found SW-DP with ID 0x0BE12477\n")
    assert js.identity_in(twice, "0x4C013477") is Identity.WRONG_CHIP
    hp = "AP[2] (APAddr 0x00200000): AHB-AP\nAP[2]: Core found\n"
    assert js.identity_in(jo.read(hp), None) is Identity.HP_CORE


# ── what is sent, what is said ──────────────────────────────────────────────


def test_the_command_line_and_the_preamble():
    assert js.session_argv(("-ExitOnError", "1")) == [
        "JLinkExe", "-NoGui", "1", "-ExitOnError", "1", js.SCRIPT_OPTION]
    assert js.full_script("exit\n") == "exec DisableAutoUpdateFW\nexit\n"
    assert all(js.time_limit_s(kind) > 0 for kind in Kind)


@pytest.mark.parametrize("options", [
    ("-CommandFile", "x"), ("-SelectEmuBySN", "1"), ("-speed",), ("-device", "-AutoConnect")])
def test_other_options_are_refused(options):
    with pytest.raises(ValueError):
        js.session_argv(options)


def _result(kind, outcome, text="", tries=1, **kw):
    rows = tuple(js.Attempt("x", kind, n + 1, outcome, 139) for n in range(tries))
    return js.SessionResult(kind, outcome, js.cause_of(outcome), rows, None, (jo.read(text),),
                            **{"limit_s": 75.0, "write_state": js.write_state(kind, [outcome]),
                               "problem": "why", "program": "/x/JLinkExe", **kw})


@pytest.mark.parametrize("outcome", [o for o in Outcome if js.cause_of(o)])
def test_every_cause_has_a_cause_and_a_next_step(outcome):
    text = _result(Kind.READ, outcome, "VTref=0.100V\n").message()
    if outcome in (Outcome.TIMED_OUT, Outcome.HUNG, HUNG_BEFORE):  # tan stopped J-Link: what that can do
        reset = js.PROBABLY_RESET if outcome is Outcome.TIMED_OUT else js.MAY_BE_RESET
        assert f" {reset} " in text
        text = text.replace(f" {reset}", "")
    text = text.replace(" It is not proven that it never reached the board.", "")
    assert len(text.split(". ")) == 2 and text.endswith(".") and "\n" not in text


def test_the_messages_of_a_session_that_may_have_changed_the_board():
    crash = _result(Kind.MRAM_WRITE, AFTER, returncode=139).message()
    assert "crashed (exit 139)" in crash and "write state is unknown" in crash
    assert "on each of 3 tries" in _result(Kind.IDENTIFY, AFTER, tries=3).message()
    for outcome in (AFTER, Outcome.TIMED_OUT):
        assert "End the J-Link process" in _result(Kind.READ, outcome, stopped=False).message()


@pytest.mark.parametrize("outcome", [BEFORE, AFTER, Outcome.TIMED_OUT])
def test_a_reset_says_whether_its_command_was_seen(outcome):
    none = _result(Kind.RESET, outcome, "J-Link>exec DisableAutoUpdateFW\n").message()
    if outcome is Outcome.TIMED_OUT:  # J-Link was stopped, so its last output may be lost
        assert none.endswith(js.MAYBE_IN_RESET)
    else:
        assert none.endswith("No reset command was seen in the output of J-Link, so run the "
                             "command again.")
    held = _result(Kind.RESET, outcome, "J-Link>r0\nJ-Link>sleep 100\n").message()
    assert held.endswith(js.MAYBE_IN_RESET) and "No reset command" not in held
    sent = _result(Kind.RESET, outcome, "J-Link>r0\nJ-Link>sleep 100\nJ-Link>r1\n").message()
    assert "may already have been sent" in sent and "held in reset" not in sent


def test_a_pulse_that_may_not_have_ended_says_what_to_do():
    assert "held in reset" in js.MAYBE_IN_RESET and "run `tan reset` again" in js.MAYBE_IN_RESET
    cut = _result(Kind.RESET, Outcome.TIMED_OUT, stopped=False).message()
    assert "End the J-Link process" in cut and cut.endswith(js.MAYBE_IN_RESET)
    assert interrupted(Kind.RESET, True, True) == (
        f"tan was interrupted and stopped J-Link. {js.MAYBE_IN_RESET}")


def test_only_a_proven_stop_is_called_one():
    assert "and tan stopped it." in _result(Kind.READ, Outcome.TIMED_OUT).message()
    unsure = _result(Kind.READ, Outcome.TIMED_OUT, certain=False).message()
    assert "tan stopped" not in unsure and "whether a J-Link still runs" in unsure
    assert interrupted(Kind.READ, True, True) == (
        "tan was interrupted and stopped J-Link. The board will probably restart in a few seconds, and Linux "
        "with it.")
    for stopped, certain, said in ((True, False, "whether a J-Link still runs"),
                                   (False, True, "could not stop all of it")):
        text = interrupted(Kind.READ, stopped, certain)
        assert said in text and text.endswith(js.MAY_BE_RESET)
    for kind in (Kind.IDENTIFY, Kind.ATTACH, Kind.RAM_LOAD, Kind.MRAM_WRITE):  # not measured
        assert interrupted(kind, True, True) == (
            "tan was interrupted and stopped J-Link. The board may have been reset.")


@pytest.mark.parametrize("cut,read,pulse", [
    (Cut.NOT_STARTED, "tan was interrupted before it started J-Link.", ""),
    (Cut.ENDED, "tan was interrupted after the J-Link program had ended.", js.MAYBE_IN_RESET),
    (Cut.DONE, "tan was interrupted after J-Link had finished its commands, and stopped the program "
               "that still ran. The board may have been reset.", js.MAYBE_IN_RESET),
    (Cut.SILENT, "tan was interrupted and stopped the J-Link program or its wrapper, which had "
                 "printed nothing yet. The board may have been reset.", js.MAYBE_IN_RESET)])
def test_an_interrupt_says_only_what_is_known(cut, read, pulse):
    assert interrupted(Kind.READ, True, True, cut) == read
    assert interrupted(Kind.RESET, True, True, cut).endswith(pulse)
    if cut is not Cut.NOT_STARTED:  # a part that may still run counts more
        assert "could not stop all of it" in interrupted(Kind.READ, False, True, cut)


def test_a_stopped_j_link_may_have_reset_the_board():
    """Recorded: the probe can restart then, and the board reboots. Only stops while J-Link read data
    were measured, so only there tan says `probably`."""
    assert js.PROBABLY_RESET in _result(Kind.READ, Outcome.TIMED_OUT).message()
    for kw in ({"certain": False}, {"stopped": False}, {"refused": True}):
        assert js.MAY_BE_RESET in _result(Kind.READ, Outcome.TIMED_OUT, **kw).message()
    for kind in (Kind.IDENTIFY, Kind.ATTACH):
        assert js.MAY_BE_RESET in _result(kind, Outcome.TIMED_OUT).message()
    assert js.MAY_BE_RESET in _result(Kind.READ, AFTER, killed=True).message()
    assert js.MAY_BE_RESET not in _result(Kind.READ, AFTER).message()  # it ended by itself
    assert js.MAY_BE_RESET in _result(Kind.MRAM_WRITE, Outcome.TIMED_OUT).message()
    assert js.MAY_BE_RESET not in _result(Kind.RESET, Outcome.TIMED_OUT).message()  # a pulse
    assert js.MAY_BE_RESET in _result(Kind.RESET, Outcome.TIMED_OUT, refused=True).message()


def test_the_next_step_after_the_time_limit():
    """tan-cli#1745: after a stop, waiting was enough in every run, and the next command waits."""
    late = "The J-Link program did not finish within 75 s and tan stopped it."
    replug = "Unplug the probe, plug it in and run the command again."
    again = ("Run the command again, and tan first waits until the probe is stable; only if the result "
             "is the same, unplug the probe and plug it in.")
    assert _result(Kind.READ, Outcome.TIMED_OUT).message() == (
        f"{late} The board will probably restart in a few seconds, and Linux with it. {again}")
    for kind in (Kind.IDENTIFY, Kind.ATTACH):
        assert _result(kind, Outcome.TIMED_OUT).message() == (
            f"{late} The board may have been reset. {again}")
    # The probe check timed out, after tan had waited and tried again.
    for kind in Kind:
        assert _result(kind, Outcome.TIMED_OUT, refused=True).message() == (
            f"{late} The board may have been reset. {replug}")
    # Stops of sessions that change the board were not measured.
    assert _result(Kind.RAM_LOAD, Outcome.TIMED_OUT).message() == (
        f"{late} The board may have been reset. {replug}")


@pytest.mark.parametrize("kw", [{}, {"certain": False}, {"stopped": False}])
def test_no_advice_to_write_again_or_to_unplug_after_a_stopped_change(kw):
    pulse = _result(Kind.RESET, Outcome.TIMED_OUT, **kw).message()
    write = _result(Kind.MRAM_WRITE, Outcome.TIMED_OUT, **kw).message()
    for text in (pulse, write):
        assert "nplug" not in text and js.RUN_AGAIN not in text and js.PROBABLY_RESET not in text
    assert pulse.endswith(js.MAYBE_IN_RESET)
    if "stopped" in kw:
        assert js.SURVIVOR in write
    else:
        assert write.endswith("The board may have been reset. The write state is unknown and tan does not "
                              "write twice, so read the memory back before you run the command again.")


def test_a_hang_names_the_version_and_the_next_step():
    banner = "SEGGER J-Link Commander V9.74 (Compiled x)\n"
    assert _result(Kind.RAM_LOAD, Outcome.HUNG, banner).message() == (
        "J-Link V9.74 printed nothing for 75 s and showed no sign of the board, so tan stopped it. "
        "It is not proven that it never reached the board. The board may have been reset. Run "
        "`tan reset`, then run the command again, and update the J-Link software.")
    assert _result(Kind.RAM_LOAD, HUNG_BEFORE, banner, tries=2).message() == (
        "J-Link V9.74 hung before it reached the board on each of 2 tries and tan stopped it after "
        "75 s without output. The board may have been reset. Run the command again, and update the "
        "J-Link software.")
    # An ID session has a limit for all of it, so there the number is no silence.
    for refused, kind in ((False, Kind.IDENTIFY), (True, Kind.READ)):  # or the probe check
        proven, seen = (_result(kind, outcome, banner, limit_s=62.0, refused=refused).message()
                        for outcome in (HUNG_BEFORE, Outcome.HUNG))
        assert "and tan stopped it after 62 s. The" in proven
        assert "J-Link V9.74 showed no sign of the board within 62 s, so tan" in seen
    unknown = _result(Kind.READ, Outcome.HUNG).message()
    assert unknown.startswith("The J-Link program printed nothing for 75 s and showed no sign of ")
    assert "update" not in unknown
    unsure = _result(Kind.READ, Outcome.HUNG, banner, certain=False).message()
    assert "tan stopped" not in unsure and "whether a J-Link still runs" in unsure
    left = _result(Kind.READ, Outcome.HUNG, banner, stopped=False).message()
    assert "End the J-Link process" in left and js.MAY_BE_RESET in left
    for text in (unknown, unsure, left):  # only the proven case is called a hang
        assert "hung" not in text and "showed no sign of the board" in text


@pytest.mark.parametrize("version,update", [("9.40", True), ("9.74", True), ("9.75", False),
                                            ("10.16", False)])
def test_only_a_version_that_may_hang_gets_the_advice_to_update(version, update):
    """The hangs on record are of V9.74."""
    banner = f"SEGGER J-Link Commander V{version} (Compiled x)\n"
    for outcome in (Outcome.HUNG, HUNG_BEFORE):
        text = _result(Kind.READ, outcome, banner).message()
        assert f"J-Link V{version} " in text and ("update the J-Link" in text) is update
    rows = (js.Attempt("read", Kind.READ, 1, HUNG_BEFORE, -1),
            js.Attempt("read", Kind.READ, 2, Outcome.OK, 0))
    seen = (jo.read(banner), jo.read(CONNECTED_BANNER))
    note = js.retries(js.SessionResult(Kind.READ, Outcome.OK, None, rows, None, seen))
    assert f"J-Link V{version} hung" in note and ("update the J-Link" in note) is update


def test_a_windows_crash_is_named_in_hex():
    assert "crashed (exit 0xC0000005)" in _result(Kind.READ, AFTER, returncode=0xC0000005).message()


@pytest.mark.parametrize("version,advice", [
    ("V9.40", "J-Link V9.40 is older than the versions that Alp Lab recommends, so install V9.46 or "
              "newer."),
    ("V9.74", "J-Link V9.74 crashes now and then when it opens the probe, so install a newer one."),
])
def test_a_crash_of_a_known_bad_version_says_what_to_install(version, advice):
    text = f"SEGGER J-Link Commander {version} (Compiled x)\n"
    assert _result(Kind.READ, AFTER, text).message().endswith(advice)


def test_causes():
    assert js.cause_of(Outcome.OK) is None and js.cause_of(Outcome.FAILED) is None
    assert js.cause_of(Outcome.OK, Identity.WRONG_CHIP) is None
    assert js.cause_of(Outcome.FAILED, Identity.WRONG_CHIP) is Cause.WRONG_CHIP
    assert {js.cause_of(o) for o in Outcome} | {
        Cause.WRONG_CHIP, Cause.CHIP_NOT_ANSWERING, Cause.JLINK_MISSING, None} == {*Cause, None}


# ── hidden repeats ──────────────────────────────────────────────────────────


def _rows(*rows):
    attempts = tuple(js.Attempt(*r[:5], starts=r[5] if len(r) > 5 else 1) for r in rows)
    return js.retries(js.SessionResult(Kind.READ, Outcome.OK, None, attempts, None))


def test_every_repeat_is_reported():
    check, read = "probe check before read", Kind.READ
    ok = (check, Kind.IDENTIFY, 1, Outcome.OK, 0)
    assert _rows(ok, ("read", read, 1, Outcome.OK, 0)) is None
    text = _rows((check, Kind.IDENTIFY, 1, Outcome.TIMED_OUT, -1),
                 (check, Kind.IDENTIFY, 2, Outcome.OK, 0), ("read", read, 1, Outcome.OK, 0))
    assert text == ("JLinkExe timed out in the probe check before the read session, so tan ran the "
                    "same script again (2 tries in all); tan stopped J-Link after its time limit, "
                    "so the board may have been reset")
    assert "started J-Link 3 times in the read session" in _rows(
        ok, ("read", read, 1, Outcome.OK, 0, 3))
    assert "every try crashed (exit 7)" in _rows(ok, ("read", read, 1, AFTER, 7))


def test_a_repeated_hang_names_the_version_and_the_advice():
    rows = (js.Attempt("read", Kind.READ, 1, HUNG_BEFORE, -1),
            js.Attempt("read", Kind.READ, 2, Outcome.OK, 0))
    seen = (jo.read(PRE_TARGET_CRASH), jo.read(CONNECTED_BANNER))
    text = js.retries(js.SessionResult(Kind.READ, Outcome.OK, None, rows, None, seen))
    assert text.startswith(
        "JLinkExe hung before it reached the board in the read session, so tan ran the same script "
        "again (2 tries in all); tan stopped J-Link, so the board may have been reset; "
        "J-Link V9.74 hung, so update the J-Link software")


@pytest.mark.parametrize("first,last,said,note", [
    ((HUNG_BEFORE, -1), (BEFORE, 139), "crashed (exit 139) in the last of 2 tries.",
     "JLinkExe hung before it reached the board in the read session, so tan ran the same script "
     "again (2 tries in all), and the last try crashed (exit 139); "),
    ((BEFORE, 139), (HUNG_BEFORE, -1), "before it reached the board in the last of 2 tries and",
     "JLinkExe crashed (exit 139) in the read session, so tan ran the same script again (2 tries "
     "in all), and the last try hung before it reached the board"),
    ((BEFORE, 139), (BEFORE, 134), "crashed (exit 134) in the last of 2 tries.",
     "(2 tries in all), and the last try crashed (exit 134)"),
    ((BEFORE, 139), (BEFORE, 139), "crashed (exit 139) on each of 2 tries.", "(2 tries in all)"),
])
def test_different_ends_are_not_called_the_same(first, last, said, note):
    rows = tuple(js.Attempt("read", Kind.READ, n, *end) for n, end in enumerate((first, last), 1))
    result = js.SessionResult(
        Kind.READ, last[0], js.cause_of(last[0]), rows, None, (jo.read(PRE_TARGET_CRASH),) * 2,
        returncode=last[1])
    assert said in result.message() and note in js.retries(result)
    assert ("the last try" in js.retries(result)) is (first != last)


def test_a_note_names_every_end_that_led_to_a_repeat():
    text = _rows(("read", Kind.READ, 1, HUNG_BEFORE, -1), ("read", Kind.READ, 2, BEFORE, 139),
                 ("read", Kind.READ, 3, Outcome.OK, 0))
    assert text.startswith(
        "JLinkExe hung before it reached the board and then crashed (exit 139) in the read "
        "session, so tan ran the same script again (3 tries in all)")


def test_a_refusal_beside_a_running_j_link_is_no_repeat():
    check, kind = "probe check before read", Kind.IDENTIFY
    blocked = (check, kind, 1, Outcome.JLINK_NOT_STOPPED, None, 0)
    assert _rows((check, kind, 1, Outcome.OK, 0), blocked) is None and _rows(blocked) is None
    assert _rows((check, kind, 1, AFTER, 139), (check, kind, 2, Outcome.OK, 0), blocked) == (
        "JLinkExe crashed (exit 139) in the probe check before the read session, so tan ran the "
        "same script again (2 tries in all)")


def test_a_second_look_at_usb_is_not_called_a_j_link_start():
    check, kind = "probe check before read", Kind.IDENTIFY
    where = "in the probe check before the read session"
    lost = (Outcome.PROBE_LOST, None, 0)
    usb = f"the probe was missing on USB {where}, so tan checked USB again"
    assert _rows((check, kind, 1, *lost), (check, kind, 2, Outcome.OK, 0)) == usb
    assert _rows((check, kind, 1, *lost), (check, kind, 2, *lost)) == usb
    assert _rows((check, kind, 1, AFTER, 139), (check, kind, 2, *lost)) == (
        f"JLinkExe crashed (exit 139) {where}, so tan checked USB again")
    assert _rows((check, kind, 1, *lost), (check, kind, 2, AFTER, 139),
                 (check, kind, 3, Outcome.OK, 0)) == (
        f"{usb}; JLinkExe crashed (exit 139) {where}, so tan ran the same script again (2 tries "
        "in all)")


def test_a_hang_and_one_repeat_fit_into_two_minutes():
    """tan-cli#1693: V9.74 printed up to the `S/N:` line of an ID session and then nothing. The
    slowest healthy start on record took 49 s (tan-cli#1462), a whole healthy command 5.9 s."""
    from tan.commands import jlink_process as jp

    limit = js.time_limit_s(Kind.IDENTIFY)
    stop = jp._TERM_GRACE_S + 3 * jp._KILL_GRACE_S  # the signals, the reaping, the output
    wait = js.RETRY_DELAY_S + js.RECOVERY_POLLS * js.RECOVERY_POLL_S
    assert limit >= 1.5 * 49 and limit + stop + wait + 2 * 5.9 <= 120
    assert js.next_step(Kind.IDENTIFY, Outcome.TIMED_OUT, 1) is Step.RETRY
    assert js.next_step(Kind.IDENTIFY, Outcome.TIMED_OUT, 2) is Step.STOP


def test_the_other_time_limits_stay_long():
    assert {k: js.time_limit_s(k) for k in Kind if k is not Kind.IDENTIFY} == {
        Kind.ATTACH: 180.0, Kind.READ: 300.0, Kind.RAM_LOAD: 900.0, Kind.MRAM_WRITE: 900.0,
        Kind.RESET: 180.0}
    assert js.command_limit_s(900.0) == 1440.0


def test_a_write_and_a_reset_are_never_ended_early():
    """One number for "J-Link hung", and never for a session that must not be stopped."""
    assert js.HANG_LIMIT_S == js.time_limit_s(Kind.IDENTIFY)
    assert js.ENDED_WHEN_HUNG == {Kind.ATTACH, Kind.READ, Kind.RAM_LOAD}
