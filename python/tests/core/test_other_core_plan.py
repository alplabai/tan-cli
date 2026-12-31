# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: the decisions about the M55 that a write does not halt, and the words for them. No J-Link."""
from __future__ import annotations

import itertools
from dataclasses import replace

import pytest

from tan.core import other_core as oc
from tan.core import other_core_board as board
from tan.core import other_core_messages as words
from tan.core import other_core_plan as plan
from tan.core.ap_access import script
from tan.core.atoc_table import FLAG_BOOT, FLAG_DEFERRED, AtocEntry, AtocTable
from tan.core.jlink_read_script import NotAllowed, Only, refuse_others
from tan.core.jlink_session import Again, full_script, most
from tan.core.other_core import Result, State
from tan.core.other_core_plan import End, Facts, Next, Why, Write
from tan.core.ram_run import HE_AP_ADDR, HP_AP_ADDR
from tests.core.test_other_core import READ, _Chip

KEEP = "Keep the board switched on and do not reset it; run the same command again."
HP = oc.Port("m55_hp", HP_AP_ADDR, 1024.0)
HE = oc.Port("m55_he", HE_AP_ADDR, 256.0)
STEPS = {"read": oc.read_steps, "hold": oc.hold_steps, "release": oc.release_steps}


# ── before the write ────────────────────────────────────────────────────────


@pytest.mark.parametrize("found, holds, wanted", [
    (Result(State.PROVEN), 0, Next.HOLD),
    (Result(State.PROVEN), 1, Next.HOLD),
    (Result(State.NO_ANSWER, found=board.Port.SILENT), 0, Next.GO_ON),
    (Result(State.NOT_PROVEN, found=board.Port.ANOTHER), 0, Next.GO_ON),
    (Result(State.NOT_PROVEN, found=board.Port.NO_DATA), 0, Next.REFUSE),
    (Result(State.NOT_PROVEN, found=board.Port.UNCLEAR), 0, Next.REFUSE),
    (Result(State.NOT_PROVEN), 0, Next.REFUSE),
    # After a HOLD the core was there, so silence is no "nothing there" any more.
    (Result(State.NO_ANSWER, found=board.Port.SILENT), 1, Next.REFUSE),
    (Result(State.NOT_PROVEN, found=board.Port.ANOTHER), 1, Next.REFUSE),
])
def test_before_a_hold(found, holds, wanted):
    assert plan.before_hold(found, holds) is wanted


@pytest.mark.parametrize("was_reset, steps", [
    (False, [Next.AGAIN] * (board.HOLDS - 1) + [Next.REFUSE]),
    (True, [Next.AGAIN] * (board.HOLDS_AFTER_RESET - 1) + [Next.REFUSE])])
def test_a_core_that_does_not_halt(was_reset, steps):
    bad = Result(State.NOT_PROVEN, was_reset=was_reset)
    assert [plan.after_hold(bad, n + 1) for n in range(len(steps))] == steps
    assert plan.after_hold(Result(State.HALT_TAKEN), 1) is Next.GO_ON


def test_the_loops_can_run_as_often_as_the_board_needs():
    assert most(Again.NO_STATE) >= board.LOOKS
    assert most(Again.NO_HALT) >= max(board.HOLDS, board.HOLDS_AFTER_RESET)


@pytest.mark.parametrize("state", State)
def test_only_the_read_after_the_hold_says_held(state):
    assert (plan.after_check(Result(state)) is Next.GO_ON) == (state is State.HELD)


def _looks(chip, port=HP):
    looks = []
    while (found := oc.settle(looks)) is None:
        looks.append(oc.judge_read(port, chip.run(oc.read_steps(port)), "", 0))
    return found


def test_what_answers_instead_of_the_core():
    assert _looks(_Chip(dead=(HP.address,))).found is board.Port.SILENT
    # An M55, but not with the DTCM size of this core.
    wrong = _looks(_Chip(), oc.Port("m55_hp", HP_AP_ADDR, 256.0))
    assert (wrong.state, wrong.found) == (State.NOT_PROVEN, board.Port.OTHER_SIZE)
    assert plan.before_hold(wrong, 0) is Next.REFUSE
    assert "is 0x00000059" in wrong.reason and "1024 KB" in wrong.reason and "says 256 KB" in wrong.reason


@pytest.mark.parametrize("good, bad", [("0x34770008", "0x24770011"), ("0x411FD220", "0x410FD210")])
def test_something_else_than_an_m55(good, bad):
    """By its IDR or CPUID. Then its size says nothing."""
    for said in (READ.replace(good, bad), READ.replace(good, bad).replace("0x00000059", "0x00000049")):
        look = oc.judge_read(HP, said, "", 0)
        assert (look.state, look.found) == (State.NOT_PROVEN, board.Port.ANOTHER)


@pytest.mark.parametrize("dhcsr, wanted", [
    (0x01010000, State.FREE), (0x03010000, State.FREE), (0x00130003, State.HELD), (0x02130003, State.HELD),
    (0x00010003, State.NOT_PROVEN), (0x00130000, State.NOT_PROVEN)])
def test_the_look_after_a_reset(dhcsr, wanted):
    """The mark of a reset is what tan expects there."""
    assert oc.judge_end(HP, _Chip(status=dhcsr).run(oc.read_steps(HP)), "", 0).state is wanted


def test_the_look_after_a_reset_proves_nothing_without_an_answer():
    silent = _Chip(dead=(HP.address,)).run(oc.read_steps(HP))
    assert oc.judge_end(HP, silent, "", 0).state is State.NOT_PROVEN


@pytest.mark.parametrize("base", [0xE00FF002, 0xE00FE003, 0, 0xFFFFFFFF])
def test_another_base_is_no_proof_and_refuses_the_write(base):
    """All else is this core, so it is there, and tan must not write as if nothing were."""
    said = READ.replace("= 0xE00FF003", f"= 0x{base:08X}")
    assert said.count(f"= 0x{base:08X}") >= 2
    look = oc.judge_read(HP, said, "", 0)
    assert (look.state, look.reason) == (State.NOT_PROVEN, f"BASE is 0x{base:08X}")
    assert plan.before_hold(oc.settle([look] * board.LOOKS), 0) is Next.REFUSE
    assert oc.judge_held(HP, said, "", 0).state is State.NOT_PROVEN


def test_a_port_that_gives_no_data_of_the_core_is_told_apart():
    """M0, state H: a core without power perhaps answers like this."""
    class NoData(_Chip):
        def ap(self, register, value=None):
            if self.select & 0xFF0 == 0xD00 and register == 3 and self.select >> 12:
                self.error = 0x20
                return None
            return super().ap(register, value)

    found = _looks(NoData())
    assert (found.state, found.found) == (State.NOT_PROVEN, board.Port.NO_DATA)
    assert (plan.before_hold(found, 0) is Next.GO_ON) == (board.Port.NO_DATA in board.GOES_ON)


@pytest.mark.parametrize("listed, wanted", [
    (None, None), ([], False), (["M55_HE", None], False), (["m55_he", "M55_HP"], True)])
def test_the_boot_list_starts_the_core(listed, wanted):
    assert plan.starts_it("m55_hp", listed) is wanted


@pytest.mark.parametrize("dhcsr, wanted", [(None, False), (0x03150000, False), (0x00130003, True)])
def test_a_core_that_was_halted_before_tan(dhcsr, wanted):
    assert plan.was_halted(Result(State.PROVEN, dhcsr=dhcsr)) is wanted


# ── the end ─────────────────────────────────────────────────────────────────


SENT = {"reset_sent": True}
#: The first look after the reset, with the mark of a reset and without it.
FREE, HELD, OLD_FREE, OLD_HELD = (
    (State.FREE, True), (State.HELD, True), (State.FREE, False), (State.HELD, False))
NONE, UNCLEAR, SILENT = (None,), (State.NOT_PROVEN,), (State.NO_ANSWER,)


@pytest.mark.parametrize("facts, now, wanted", [
    (Facts(Write.GOOD, **SENT), NONE, (End.LOOK, None)),
    (Facts(Write.GOOD, **SENT, restarted=True), NONE, (End.LOOK, None)),
    (Facts(Write.GOOD, **SENT, reachable=False), NONE, (End.UNKNOWN, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT, halted_before=True, reachable=False), NONE, (End.UNKNOWN, Why.RESET_NOT_SEEN)),
    # The four cases.
    (Facts(Write.GOOD, **SENT), HELD, (End.RELEASE, None)),
    (Facts(Write.GOOD, **SENT), OLD_HELD, (End.STAYS, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT), FREE, (End.RUNS, None)),
    (Facts(Write.GOOD, **SENT), OLD_FREE, (End.UNKNOWN, Why.RUNS_UNRESET)),
    (Facts(Write.GOOD, **SENT, restarted=True), OLD_HELD, (End.STAYS, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT), UNCLEAR, (End.UNKNOWN, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT, halted_before=True), HELD, (End.STAYS, Why.HALTED_BEFORE)),
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan=True), HELD, (End.RELEASE, None)),
    # tan halted it first, but a reset was sent since then: only the mark of the next reset ends that.
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan_once=True), HELD, (End.RELEASE, None)),
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan_once=True), OLD_HELD, (End.STAYS, Why.HALTED_BEFORE)),
    (Facts(Write.UNSURE, **SENT, halted_before=True, by_tan_once=True), HELD, (End.STAYS, Why.WRITE_NOT_GOOD)),
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan_once=True, earlier_open=True), HELD,
     (End.STAYS, Why.EARLIER_WRITE)),
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan=True), OLD_HELD, (End.STAYS, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT, halted_before=True, by_tan=True, earlier_open=True), HELD,
     (End.STAYS, Why.EARLIER_WRITE)),
    (Facts(Write.UNSURE, **SENT), NONE, (End.LOOK, None)),
    (Facts(Write.UNSURE, **SENT, reachable=False), NONE, (End.UNKNOWN, Why.WRITE_NOT_GOOD)),
    (Facts(Write.UNSURE, **SENT), FREE, (End.RUNS, None)),
    (Facts(Write.UNSURE, **SENT), OLD_FREE, (End.UNKNOWN, Why.WRITE_NOT_GOOD)),
    (Facts(Write.UNSURE, **SENT, restarted=True), HELD, (End.STAYS, Why.WRITE_NOT_GOOD)),
    (Facts(Write.UNSURE, **SENT), UNCLEAR, (End.UNKNOWN, Why.WRITE_NOT_GOOD)),
    # No answer, three times.
    (Facts(Write.GOOD, **SENT, starts_nothing=True), SILENT, (End.SILENT, None)),
    (Facts(Write.GOOD, **SENT), SILENT, (End.UNKNOWN, Why.RESET_NOT_SEEN)),
    (Facts(Write.GOOD, **SENT, starts_nothing=True, earlier_open=True), SILENT,
     (End.UNKNOWN, Why.RESET_NOT_SEEN)),
    (Facts(Write.UNSURE, **SENT, starts_nothing=True), SILENT, (End.UNKNOWN, Why.WRITE_NOT_GOOD)),
])
def test_the_end_after_a_reset(facts, now, wanted):
    assert plan.at_end(facts, *now) == wanted


def _end_looks(*said):
    """`judge_end` of READs with these DHCSR values; `None`: no answer."""
    return [oc.judge_end(HP, _Chip(**({"dead": (HP.address,)} if word is None else {"status": word})).run(
        oc.read_steps(HP)), "", 0) for word in said]


RUNNING, STANDING, MARK = 0x01010000, 0x00130003, 0x02000000


@pytest.mark.parametrize("said, wanted", [
    ((None,), None), ((None, None), None), ((None, None, None), (State.NO_ANSWER, False)),
    ((RUNNING,), (State.FREE, False)), ((STANDING | MARK,), (State.HELD, True)),
    # The first look can have cleared the mark, so it only counts when it is there.
    ((None, RUNNING), (State.NOT_PROVEN, False)), ((None, STANDING), (State.NOT_PROVEN, False)),
    ((None, RUNNING | MARK), (State.FREE, True)), ((None, None, STANDING | MARK), (State.HELD, True)),
])
def test_the_looks_at_a_core_without_a_program(said, wanted):
    found = oc.settle_end(_end_looks(*said))
    assert (found and (found.state, found.was_reset)) == wanted


def test_two_kinds_of_silence_after_a_reset_do_not_agree():
    looks = _end_looks(None, None, None)
    looks[1] = replace(looks[1], silence="0x00000000")
    assert oc.settle_end(looks).state is State.NOT_PROVEN


@pytest.mark.parametrize("state, flags, core, wanted", [
    ("ok", FLAG_BOOT, "M55_HE", True), ("ok", FLAG_BOOT, "M55_HP", False), ("ok", FLAG_DEFERRED, "M55_HP", False),
    ("ok", 0, "M55_HP", True), ("ok", FLAG_BOOT, None, True), ("unreadable", FLAG_BOOT, "M55_HE", False)])
def test_the_new_list_starts_nothing_on_the_core(state, flags, core, wanted):
    entry = AtocEntry("a", 0x80000000, 16, 1, flags, "1.0.0", core, 0x80000010, "", None, 0, None, "")
    assert plan.starts_nothing("m55_hp", AtocTable(state, entries=(entry,))) is wanted
    assert not plan.starts_nothing("m55_hp", None)


@pytest.mark.parametrize("facts, wanted", [
    (Facts(Write.GOOD), (End.STAYS, Why.NO_RESET)),
    (Facts(Write.GOOD, reachable=False), (End.STAYS, Why.NO_RESET)),  # it needs no session
    (Facts(Write.GOOD, restarted=True), (End.UNKNOWN, Why.NO_RESET)),
    (Facts(Write.GOOD, halted_before=True), (End.STAYS, Why.HALTED_BEFORE)),
    (Facts(Write.NOTHING, restarted=True), (End.RELEASE, None)),  # it looks first
    (Facts(Write.UNSURE, restarted=True), (End.UNKNOWN, Why.WRITE_NOT_GOOD)),
    (Facts(Write.NOTHING), (End.RELEASE, None)),
    (Facts(Write.NOTHING, **SENT), (End.RELEASE, None)),
    (Facts(Write.NOTHING, earlier_open=True), (End.RELEASE, None)),
    (Facts(Write.NOTHING, halted_before=True), (End.STAYS, Why.HALTED_BEFORE)),
    (Facts(Write.NOTHING, halted_before=True, by_tan=True), (End.STAYS, Why.BY_EARLIER_TAN)),
    (Facts(Write.NOTHING, by_tan=True), (End.RELEASE, None)),  # it ran again, so this command halted it
    (Facts(Write.NOTHING, halted_before=True, by_tan_once=True), (End.STAYS, Why.HALTED_BEFORE)),
    (Facts(Write.NOTHING, halted_before=True, by_tan=True, earlier_open=True),
     (End.STAYS, Why.EARLIER_WRITE)),
    (Facts(Write.NOTHING, reachable=False), (End.UNKNOWN, Why.NO_SESSION)),
    (Facts(Write.UNSURE), (End.STAYS, Why.WRITE_NOT_GOOD)),
    (Facts(Write.UNSURE, reachable=False), (End.STAYS, Why.WRITE_NOT_GOOD)),
])
def test_the_end(facts, wanted):
    assert plan.at_end(facts) == wanted


ALL = [Facts(*row) for row in itertools.product(
    Write, *[(True, False)] * 8)]


@pytest.mark.parametrize("was_reset", [False, True])
@pytest.mark.parametrize("now", [None, State.FREE, State.HELD, State.NO_ANSWER, State.NOT_PROVEN])
def test_a_core_is_only_released_when_that_can_do_no_harm(now, was_reset):
    if was_reset and now not in (State.FREE, State.HELD):
        return
    for facts in ALL:
        if now is not None and not (facts.write is not Write.NOTHING and facts.reset_sent and facts.reachable):
            continue  # tan looks only then
        end, why = plan.at_end(facts, now, was_reset)
        assert (why is None) == (end in (End.RELEASE, End.RUNS, End.LOOK, End.SILENT))
        assert end is not End.RUNS or now is State.FREE and was_reset
        assert end is not End.LOOK or now is None
        assert end is not End.SILENT or now is State.NO_ANSWER and facts.starts_nothing
        if end is End.RELEASE:
            assert facts.reachable
            assert facts.write is Write.NOTHING or facts.write is Write.GOOD and now is State.HELD and was_reset
            by_tan = facts.by_tan or facts.by_tan_once and facts.write is Write.GOOD
            assert not (facts.halted_before and (facts.earlier_open or not by_tan))
        if facts.write is Write.NOTHING:  # tan gives back what this command has halted, and only that
            assert (end is End.RELEASE) is (facts.reachable and not facts.halted_before)
        if end is End.STAYS:
            assert now is State.HELD or not facts.restarted


# ── the words ───────────────────────────────────────────────────────────────


def test_no_reset_is_advised_while_the_board_can_hold_half_a_program():
    for why, earlier, nothing, stays, good in itertools.product(Why, *[(True, False)] * 4):
        said = words.left_halted("m55_hp", why, earlier, nothing, stays, good and not nothing)
        assert stays or "stays halted" not in said and "leaves it halted" not in said
        bad = earlier or why in (Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE)
        assert said.startswith("The M55-HP ")
        assert not (bad or why is Why.ANOTHER_CHIP) or "tan reset" not in said and "off and on" not in said
        if why is Why.HALTED_BEFORE:
            continue
        if earlier:  # to run a good write again does not repair the earlier one
            assert "Keep the board switched on and do not reset it" in said
            again = why is not Why.ANOTHER_CHIP and not (good and not nothing)
            assert (KEEP in said) is again and ("`flash.backup-open`" in said) is not again
        elif why in (Why.WRITE_NOT_GOOD, Why.EARLIER_WRITE):
            assert said.endswith(KEEP)


def test_an_earlier_flash_without_data_has_a_way_out_too():
    """Then there is no `flash.backup-open`."""
    said = words.left_halted("m55_hp", Why.NO_RESET, True, good=True, has_data=False)
    assert said.endswith("did not end well; to repair it, run that `tan flash` again.")


@pytest.mark.parametrize("source, option", [
    ("silicon", "`--core m55_he`."), ("core-name", "`--core m55_he`."),
    ("part-unresolved", "`--core m55_he --sdk-root <alp-sdk checkout>`, so that tan knows the chip."),
    ("scan", "`--core m55_he --build-root <the build root of this board's image>`, so that tan knows the chip.")])
@pytest.mark.parametrize("sure", [True, False])
@pytest.mark.parametrize("is_open", ["", " An earlier flash is open."])
def test_the_refusal_of_a_probe_leads_out(source, option, sure, is_open):
    said = words.probe_refused("m55_hp", "m55_he", source, "/x/note.json", is_open, sure)
    assert f"Run the command again with {option}" in said
    assert "If the board was switched off since then, or this is another board, delete /x/note.json." in said
    assert ("tan reset" in said) is (sure and not is_open) and is_open in said


def test_a_core_that_does_not_answer_is_never_called_not_running():
    said = [words.not_held_line("m55_hp"), *(
        words.not_held("m55_hp", found, listed) for found in board.GOES_ON for listed in (True, False, None))]
    assert not [text for text in said if "not running" in text or "does not run" in text]


# ── the scripts ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("port", [HP, HE], ids=["hp", "he"])
@pytest.mark.parametrize("kind", STEPS)
@pytest.mark.parametrize("probe", [[], ["SelectEmuBySN 000999000001"]])
def test_only_the_whole_scripts_are_allowed(kind, port, probe):
    whole = script([*probe, *oc.HEAD], STEPS[kind](port))
    refuse_others(whole, only=Only.HALTS)
    if kind == "read":
        refuse_others(whole)
    else:
        with pytest.raises(NotAllowed):
            refuse_others(whole)
    lines = whole.splitlines()
    for at in range(len(probe), len(lines)):
        for changed in ([*lines[:at], *lines[at + 1:]], [*lines[:at], lines[at], *lines[at:]]):
            with pytest.raises(NotAllowed):
                refuse_others("\n".join(changed), only=Only.HALTS)


@pytest.mark.parametrize("line", [
    "WriteAP 3 0xA05F0003", "WriteDP 2 0x00200D00", "ReadAP 3", "WriteAP 1 0xE000EDF0"])
def test_a_line_of_them_alone_is_refused(line):
    for only in Only:
        with pytest.raises(NotAllowed):
            refuse_others(f"si SWD\nspeed 1000\n{line}\nexit\n", only=only)


def test_another_port_is_refused():
    with pytest.raises(NotAllowed):
        refuse_others(script(oc.HEAD, oc.hold_steps(oc.Port("m55_hp", 0x00400000, 1024.0))), only=Only.HALTS)


def test_j_link_gets_the_three_lines_before_each_script():
    for steps in STEPS.values():
        sent = full_script(script(oc.HEAD, steps(HP))).splitlines()
        assert sent[:4] == ["exec DisableAutoUpdateFW", "si SWD", "speed 1000", "SWDSelect"]
