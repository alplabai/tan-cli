# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the words of the question before a flash that can cost a program."""
from __future__ import annotations

import pytest

from tan.core import boot_list_question as words
from tan.core.atoc_decision import ASK, LOST, NOT_JUDGED, NOT_READABLE, AtocDecision
from tan.core.atoc_table import DAMAGED, EMPTY, UNKNOWN_FORMAT, UNREADABLE, AtocTable
from tan.core.flow_d_messages import (
    STOP_CHIP, STOP_LIST, STOP_PROGRAMS, STOP_QUESTION, STOP_SIGNAL, TOLD_TO_END, not_started,
)


def _lost(*lost, overwritten=(), doubts=(), new=()):
    return words.sentence(AtocTable("ok"), AtocDecision(
        ASK, "", tuple(lost), tuple(overwritten), because=LOST, doubts=tuple(doubts)), new)


@pytest.mark.parametrize("said, sentence", [
    (_lost("m55_he"), "After this flash the board no longer starts m55_he."),
    (_lost("a", "b", "c"), "After this flash the board no longer starts a, b and c."),
    (_lost("m55_he", new=("m55_he",)),
     "After this flash the board starts m55_he from another place or in another way."),
    (_lost(overwritten=("x", "y")), "After this flash x and y must be flashed again, because this "
     "flash overwrites them."),
    (_lost("x", "y", overwritten=("x", "y")), "After this flash the board no longer starts x and y, "
     "and they must be flashed again, because this flash overwrites them."),
    (_lost("DEVICE", overwritten=("DEVICE",), new=("DEVICE",)),
     "After this flash the board has another device configuration (DEVICE)."),
    (_lost("m55_he", doubts=("something",)), "After this flash the board no longer starts m55_he, and "
     "tan cannot tell whether every other program still starts."),
])
def test_a_lost_program_is_named(said, sentence):
    assert said == sentence


@pytest.mark.parametrize("state, why, said", [
    (EMPTY, "", "its boot list reads as empty, and a failed read can look the same"),
    (DAMAGED, "a long reason", "its boot list is damaged"),
    (UNKNOWN_FORMAT, "a long reason", "its boot list has a format that tan does not know"),
    (UNREADABLE, "J-Link crashed two times",
     "its boot list could not be read: J-Link crashed two times"),
])
def test_a_list_that_cannot_be_read(state, why, said):
    assert words.sentence(AtocTable(state, why), AtocDecision(ASK, "", because=NOT_READABLE), ()) == (
        f"tan cannot read which programs this board starts ({said}), so other programs may no longer "
        "start after this flash.")


@pytest.mark.parametrize("doubts, why", [
    ((), "it could not compare the boot lists"), (("one", "two"), "one; two")])
def test_a_list_that_cannot_be_judged(doubts, why):
    decision = AtocDecision(ASK, "", because=NOT_JUDGED, doubts=doubts)
    assert words.sentence(AtocTable("ok"), decision, ()) == (
        f"tan cannot tell whether every program of the board still starts after this flash: {why}.")


def test_only_a_program_of_this_project_can_be_kept_without_core():
    decision = AtocDecision(ASK, "", ("m55_hp", "BOOTLOAD"), because=LOST)
    keep = "To keep m55_hp, run the command without `--core`."
    assert keep in words.refusal("X.", decision, ("m55_hp",))
    assert keep in words.ask("X.", decision, ("m55_hp",), 120)
    assert "--core" not in words.refusal("X.", decision, ()) + words.ask("X.", decision, (), 120)


@pytest.mark.parametrize("because, on", [
    (NOT_READABLE, True), (LOST, False), (NOT_JUDGED, False)])
def test_a_board_with_a_bad_list_must_stay_on(because, on):
    """After a power cycle its cores stay off, and tan cannot reach it."""
    decision = AtocDecision(ASK, "", because=because)
    to = "Keep the board switched on, and to" if on else "To"
    assert words.refusal("X.", decision, ()) == (
        f"X. Nothing was written for this entry. {to} flash anyway, add `--atoc-unqueryable`.")
    for why in (words.NOT_YES, words.no_answer(120)):
        assert words.refusal("X.", decision, (), why) == (
            f"X. Nothing was written for this entry, because {why}. {to} flash anyway, type yes next "
            "time, or add `--atoc-unqueryable`.")


@pytest.mark.parametrize("why, said", [
    (STOP_LIST, "the boot list on the board changed after your answer for m55_hp."),
    (STOP_PROGRAMS, "tan needs an answer about the programs on the board for m55_hp."),
    (STOP_QUESTION, "tan needs an answer about the saved data for m55_hp."),
    (STOP_CHIP, "tan could not confirm that the expected chip was still connected for m55_hp."),
    (STOP_SIGNAL, f"{TOLD_TO_END} during the write of m55_hp."),
])
def test_why_no_other_entry_started(why, said):
    assert not_started("m55_he", "m55_hp", why) == (
        f"m55_he: not started, nothing was written for it, because {said} First do what the message "
        "for m55_hp says.")


def test_after_the_write_the_sentence_speaks_of_the_past():
    assert words.since(_lost("x", overwritten=("x",))) == (
        "Since this flash the board no longer starts x, and it must be flashed again, because this "
        "flash overwrote it.")
