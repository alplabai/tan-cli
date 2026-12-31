# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: faults while tan holds the other M55, each one as the whole command. And fault tests that are
older than the hold, once more on a board with two cores."""
from __future__ import annotations

import os
import signal

import pytest

from tan.commands import flash_cmd, flash_other_core, flash_sector_guard, flash_stopped, other_core_notes
from tan.commands.flash_options import OldDataAnswer
from tan.core import flow_d_messages as messages
from tan.core.flow_d_messages import State, Write
from tan.core.flow_d_power_advice import check
from tan.core.other_core_board import RESET_MARK
from tan.core.other_core_messages import NO_DEBUGGER, RESET, left_halted
from tan.core.other_core_plan import Why
from tan.envelope import Issue
from tests.commands import test_flash_sector_guard as guard
from tests.commands import test_flash_sector_guard_faults as faults
from tests.commands import test_probe_command as probe
from tests.commands.test_flash_boot_list import NOW, _board
from tests.commands.test_flash_interrupt import _press, default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_other_core import (
    HALTED, HP, LEFT, PROBE, STOPPED, TwoCores, _he, _notes, _other, _raw, _typed,
)
from tests.commands.test_flash_other_core_after import (  # noqa: F401 (fixture)
    EARLIER, KEEP, _next, _refused, tools,
)
from tests.commands.test_flash_probe_selection import C, _probes
from tests.commands.test_flash_sector_guard import _codes, _issue, _jlink, _message
from tests.commands.test_flash_write_guard import _two_slices
from tests.commands.test_other_core_notes import _damaged_record, _open_flash
from tests.core.test_other_core import _Chip

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: Another chip.
STRANGER = "0x5BA02477"


# ── a core that an earlier tan left halted ──────────────────────────────────


@pytest.mark.parametrize("names, sure", [((None, None), True), (PROBE, False)])
def test_a_core_that_an_earlier_tan_halted_stays_halted(tmp_path, monkeypatch, names, sure):
    """This command wrote nothing, and did not halt the core first. This run has no name for its probe, so a note
    with a name can be about another board, and does not say who halted this core."""
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED))
    other_core_notes.halted(names, "m55_hp")
    other_core_notes._own.clear()
    out = _typed(tmp_path, monkeypatch, "no\n")
    assert out[0] == 1 and "write" not in fake.log
    assert "release" not in fake.log and fake.halted and _marks() == [(False, False)]
    assert _other(out)["leftHalted"] == ("halted-by-earlier-tan" if sure else "halted-before-tan")


def test_it_stays_halted_while_that_write_is_open(tmp_path, monkeypatch):
    first = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))
    assert _he(tmp_path, monkeypatch)[0] == 1 and first.halted
    fake = _next(monkeypatch, first, after=lambda _n, _script, _board, text: text.replace("00130003", "01010001"))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": OldDataAnswer(("keep",))})
    assert out[0] == 1 and not {"write", "release"} & set(fake.log) and fake.halted
    assert _other(out)["leftHalted"] == "earlier-write-open" and len(_notes()) == 1
    assert _issue(out, LEFT).message.endswith(KEEP)


#: A probe with a name: a good write closes the record of the failed one only then.
NAMED = {**_probes(C), "probe_usb_path": C.usb_path}
NAMES = (C.serial, C.usb_path)
KEPT = {**NAMED, "old_data": OldDataAnswer(("keep",))}


def _marks():
    """`(halted before, reset sent)` of each note, the quiet one first."""
    return sorted((n.halted_before, n.reset_sent) for n in _notes())


def _stops(line):
    return line.startswith("loadbin")


def test_a_failed_write_to_a_core_that_no_reset_started(tmp_path, monkeypatch, capsys):
    """`--no-reset`, then a `tan reset` that does not start the core, then a failed write: nothing may free the
    core now. The next good write with its reset ends it, because tan had halted that core first."""
    first = TwoCores(monkeypatch)
    assert _he(tmp_path, monkeypatch, probe_kwargs={**NAMED, "no_reset": True})[0] == 0
    other_core_notes.reset_sent(NAMES)
    assert first.halted and _marks() == [(False, True)] and _refused() is None

    first.board = _board(*NOW)  # with the old program, so that the failed write leaves a difference
    bad = _next(monkeypatch, first, stop_at=_stops)
    assert _he(tmp_path, monkeypatch, probe_kwargs=NAMED)[0] == 1 and bad.halted
    assert _marks() == [(False, True), (True, False)] and "keep it switched on" in _refused()
    other_core_notes._own.clear()
    capsys.readouterr()
    other_core_notes.say(NAMES)
    assert EARLIER in capsys.readouterr().err

    good = _next(monkeypatch, bad, pin_reset=HALTED | RESET_MARK)
    out = _he(tmp_path, monkeypatch, probe_kwargs=KEPT)
    assert out[0] == 0, _message(out)
    assert good.log[-3:] == ["look", "release", "look"] and not good.halted
    assert LEFT not in _codes(out) and _other(out)["released"] is True and _notes() == []


@pytest.mark.parametrize("quiet", [False, True])
@pytest.mark.parametrize("how", ["nothing written", "no reset", "no mark"])
def test_what_was_there_before_comes_back(tmp_path, monkeypatch, quiet, how):
    """The core was halted before, and nothing is half written: no new note stays, and an older one is as it was."""
    if quiet:
        other_core_notes.halted((None, None), "m55_hp")
        other_core_notes.reset_sent((None, None))
        other_core_notes._own.clear()
    seen, before = [], [n.path for n in _notes()]
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED), pin_reset=HALTED)
    fake.before = lambda name, *_a: name == "hold" and seen.append((_marks()[-1], bool(_refused())))
    out = _typed(tmp_path, monkeypatch, "no\n") if how == "nothing written" else _he(
        tmp_path, monkeypatch, probe_kwargs={"no_reset": how == "no reset"})
    assert out[0] == (how == "nothing written") and fake.halted and "release" not in fake.log
    assert seen and set(seen) == {((True, False), True)}  # already before HOLD
    assert [n.path for n in _notes()] == before and _marks() == [(False, True)] * quiet
    assert _other(out)["leftHalted"] == "halted-before-tan" and _issue(out, LEFT).message.endswith(NO_DEBUGGER)


def test_a_core_that_a_debugger_halted_is_never_released(tmp_path, monkeypatch):
    """The note of the failed write says `haltedBefore`, so it does not count, also not after `tan reset`."""
    bad = TwoCores(monkeypatch, chip=_Chip(status=HALTED), stop_at=_stops)
    assert _he(tmp_path, monkeypatch, probe_kwargs=NAMED)[0] == 1
    assert _marks() == [(True, False)] and _refused()
    for sent in (False, True):
        if sent:
            other_core_notes.halted(NAMES, "m55_hp", before=True)
            other_core_notes.reset_sent(NAMES)
        good = _next(monkeypatch, bad, pin_reset=HALTED | RESET_MARK)
        out = _he(tmp_path, monkeypatch, probe_kwargs=KEPT)
        assert out[0] == 0, _message(out)
        assert good.halted and "release" not in good.log and _notes() == []
        assert _other(out)["leftHalted"] == "halted-before-tan"


@pytest.mark.parametrize("end", ["no answer", "failed again", "nothing written"])
def test_the_note_stays_while_the_failed_write_is_open(tmp_path, monkeypatch, end):
    """Without a name for the probe, a good write does not close the record of the failed one. There is one active
    note after each command, not one more each time."""
    bad = TwoCores(monkeypatch, chip=_Chip(status=HALTED), stop_at=_stops)
    assert _he(tmp_path, monkeypatch)[0] == 1
    (failed,) = _notes()
    fake = _next(monkeypatch, bad, pin_reset=HALTED | RESET_MARK, stop_at=_stops if end == "failed again" else None,
                 after=lambda _n, _script, _board, text: text.replace(
                     "00130003", "01010001") if end == "nothing written" else None)

    def before(name, _script, _board):
        if end == "no answer" and name == "look" and "write" in fake.log:
            fake.chip.dead = (HP.address,)

    fake.before = before
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": OldDataAnswer(("keep",))})
    assert out[0] == (end != "no answer"), _message(out)
    assert ("write" in fake.log) is (end != "nothing written")
    assert _marks() == [(True, False)] and _notes() != [failed]
    assert "keep it switched on" in _refused()


@pytest.mark.parametrize("left", ["no-reset", "release-failed"])
def test_a_signal_after_an_entry_while_an_earlier_write_is_open(tmp_path, monkeypatch, capsys, left):
    """The signal comes when the entry has ended, and its text must not advise a reset."""
    monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: True)
    fake = TwoCores(monkeypatch, after=lambda _n, _script, _board, text: text.replace(
        "00130003", "01010001") if left == "release-failed" else None)

    def before(name, _script, _board):
        if name == "release":
            fake.chip.dead = (HP.address,)

    def stop(*_a):
        assert flash_stopped._other_core is not None
        raise KeyboardInterrupt

    fake.before, seen = before, []
    show = flash_other_core.OtherCore._show
    monkeypatch.setattr(flash_other_core.OtherCore, "_show", lambda self, **facts: (
        seen.append(facts.get("leftHalted")), show(self, **facts))[1])
    monkeypatch.setattr(flash_cmd.power_advice, "check", stop)
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True}))
    said = capsys.readouterr().err
    assert seen[-1] == left and "The M55-HP may still be halted by tan." in said and "tan reset" not in said


def test_a_j_link_that_still_runs_before_a_raw_write_has_its_own_code(tmp_path, monkeypatch):
    """The last look for one comes when tan saves the record, right before the write."""
    monkeypatch.setattr(flash_sector_guard.SectorGuard, "_save", lambda *_a: (_ for _ in ()).throw(
        flash_sector_guard.Refused(flash_sector_guard.STILL_RUNNING, "a J-Link still runs")))
    fake, out = _raw(tmp_path, monkeypatch)
    assert out[0] == 1 and "write" not in fake.log
    assert "flash.jlink-still-running" in _codes(out) and "flash.backup-store-unusable" not in _codes(out)
    assert "a J-Link still runs" in _message(out)


@pytest.mark.parametrize("record", ["open", "damaged"])
def test_no_way_out_while_a_write_may_be_open(tmp_path, monkeypatch, record):
    """The record comes during this flash, because tan refuses the flash when it cannot read one before."""
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED))

    def before(_n, _script, _board):
        if fake.log[-1] == "look" and "hold" not in fake.log:
            (_open_flash if record == "open" else _damaged_record)()

    fake.before = before
    out = _typed(tmp_path, monkeypatch, "no\n")
    said = _issue(out, LEFT).message
    assert said.endswith("so tan leaves it halted.") and "off and on" not in said


# ── the new data is there, and a J-Link that may still run ──────────────────


@pytest.mark.parametrize("device", ["AE822FA0E5597LS0_M55_HE", "PART_PROFILE"])
def test_all_the_new_data_after_a_failed_session(tmp_path, monkeypatch, device):
    """The entry says to switch the power off and on, so no other message may say to keep it on."""
    fake = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("RSetType"))
    out = _he(tmp_path, monkeypatch, device=device)
    assert out[0] == 1 and fake.log.count("write") == 1
    assert _jlink(out)["failedWrite"]["state"] == "matches" and "switch the board's power off and on" in _message(out)
    said = _issue(out, LEFT).message
    assert said.endswith("The new data is on the board: follow the error of this entry.")
    assert _other(out)["leftHalted"] == "write-not-good" and len(_notes()) == 1
    others = [i.message for i in out[2] if "other-core" in i.code]
    assert len(others) == (2 if device == "PART_PROFILE" else 1)
    assert not [text for text in others if "eep the board switched on" in text or "same command again" in text]


@pytest.mark.parametrize("stop", [messages.STOP_JLINK, messages.STOP_CHECK])
@pytest.mark.parametrize("why", [Why.NO_RESET, Why.RESET_NOT_SEEN, Why.RUNS_UNRESET, Why.RELEASE_FAILED,
                                 Why.HALTED_BEFORE])
def test_no_restart_while_a_j_link_may_still_run(stop, why):
    said = left_halted("m55_hp", why, False, good=True)
    issues, lines = [Issue(LEFT, "warning", said)], [said]
    entries = [{"status": "ok", "message": said}]
    check(entries, lines, issues, [("m55_he", stop)])
    for text in (issues[0].message, lines[0], entries[0]["message"]):
        assert text and "tan reset" not in text and "off and on" not in text and said.startswith(text)
    assert "off and on" in said


@pytest.mark.parametrize("runs", [False, True])
def test_a_signal_while_a_read_may_still_run(monkeypatch, runs):
    monkeypatch.setattr(flash_stopped, "_write", Write(State.WRITTEN, read_runs=runs))
    monkeypatch.setattr(flash_stopped, "_other_core", ("m55_hp", False))
    said = flash_stopped._still_held(State.WRITTEN)
    assert "may still be halted" in said and ("tan reset" in said) is not runs


# ── the port, the probe and the chip ────────────────────────────────────────


def test_a_port_that_is_silent_after_the_first_hold_stops_the_write(tmp_path, monkeypatch):
    """The core was there, so silence is no "nothing there" any more."""
    fake = TwoCores(monkeypatch)
    fake.chip.reset_in_sleep = True

    def before(name, _script, _board):
        if name == "look" and "hold" in fake.log:
            fake.chip.dead = (HP.address,)

    fake.before = before
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.log.count("hold") == 1 and "write" not in fake.log
    assert _codes(out)[0] == STOPPED and _other(out)["state"] == "not-stopped"


def test_another_chip_in_a_session_of_the_hold(tmp_path, monkeypatch):
    """The probe is on another board now: no session follows, so no RELEASE goes to it, and no other entry."""
    _two_slices(monkeypatch)
    fake = TwoCores(monkeypatch)
    real = fake.chip.line

    def line(text):
        said = real(text)
        swapped = "hold" in fake.log and text.startswith("SWDReadDP")
        return said.replace("0x4C013477", STRANGER) if swapped else said

    fake.chip.line = line
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.log == ["look", "hold"], _message(out)
    assert [entry["status"] for entry in out[1]["entries"]] == ["failed", "skipped"]
    assert _other(out)["leftHalted"] == "another-chip" and len(_notes()) == 1
    assert "tan reset" not in _issue(out, LEFT).message  # it would reach the other board


def test_another_chip_in_the_look_after_the_reset(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    real = fake.chip.line

    def line(text):
        said = real(text)
        swapped = "write" in fake.log and text.startswith("SWDReadDP")
        return said.replace("0x4C013477", STRANGER) if swapped else said

    fake.chip.line = line
    out = _he(tmp_path, monkeypatch)
    assert fake.log[-1] == "look" and fake.log.count("look") == 3 and len(_notes()) == 1
    assert (_other(out)["released"], _other(out)["leftHalted"]) == (None, "another-chip")
    said = _issue(out, LEFT).message
    assert "then another chip answered" in said and "Check that the right board is connected" in said
    assert "tan reset" not in said and "off and on" not in said


def test_no_session_follows_a_signal_during_the_write(tmp_path, monkeypatch):
    """Also not the look after the reset, so nobody knows whether the core runs."""
    fake = TwoCores(monkeypatch, before=_press(1, number=signal.SIGTERM))
    out = _he(tmp_path, monkeypatch)
    assert out[1]["interrupted"] == "SIGTERM" and fake.log[-1] == "write"
    assert (_other(out)["released"], _other(out)["leftHalted"]) == (None, "reset-not-seen")
    assert _issue(out, LEFT).message.endswith(RESET) and len(_notes()) == 1


def test_a_ctrl_c_that_tan_waits_out(tmp_path, monkeypatch):
    """The entry goes on to its end, with the look."""
    fake = TwoCores(monkeypatch, before=_press(1))
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.log[-1] == "look" and _other(out)["released"] is True and _notes() == []


# ── tan ends early ──────────────────────────────────────────────────────────


def _breaks(fake, when, error):
    """`error` in the first session with the name `when` after HOLD."""
    def before(_n, _script, _board):
        if "hold" in fake.log and fake.log[-1] == when:
            raise error

    fake.before = before


@pytest.mark.parametrize("error", [RuntimeError("planted"), KeyboardInterrupt(), MemoryError()])
@pytest.mark.parametrize("again", [False, True])
def test_an_early_end_gives_the_core_back_or_says_that_it_may_be_halted(
        tmp_path, monkeypatch, capsys, error, again):
    """`again`: the session of the release breaks, too. Then the user must hear it."""
    fake = TwoCores(monkeypatch)
    _breaks(fake, "check", error)
    first = fake.before

    def before(name, script, board):
        first(name, script, board)
        if again and name == "release":
            raise error

    fake.before = before
    with pytest.raises(type(error)):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    said = capsys.readouterr().err
    assert said.count("The M55-HP may still be halted by tan.") == again
    assert fake.log[-2:] == ["look", "release"] and fake.halted is again and len(_notes()) == again
    assert not again or said.rstrip().endswith(RESET)


@pytest.mark.parametrize("error", [RuntimeError("planted"), KeyboardInterrupt()])
@pytest.mark.parametrize("when", ["check", "after"])
def test_no_reset_is_advised_when_a_write_can_be_half_done(tmp_path, monkeypatch, capsys, error, when):
    """`check`: only an earlier flash is open. `after`: also the write of this run."""
    first = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))
    assert _he(tmp_path, monkeypatch)[0] == 1
    fake = _next(monkeypatch, first, stop_at=lambda line: line.startswith("loadbin"))
    _breaks(fake, when, error)
    capsys.readouterr()
    with pytest.raises(type(error)):
        flash_stopped.run(lambda: _he(
            tmp_path, monkeypatch, probe_kwargs={"old_data": OldDataAnswer(("keep",))}))
    said = capsys.readouterr().err
    assert "The M55-HP was halted before this flash, and tan did not let it go on." in said
    assert "tan reset" not in said and "off and on" not in said and "release" not in fake.log


def test_an_error_at_the_end_says_it_too(tmp_path, monkeypatch, capsys):
    TwoCores(monkeypatch)

    def end(_self):
        raise RuntimeError("planted")

    monkeypatch.setattr(flash_other_core.OtherCore, "_end", end)
    with pytest.raises(RuntimeError, match="planted"):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    assert "The M55-HP may still be halted by tan." in capsys.readouterr().err


# ── the next command ────────────────────────────────────────────────────────


def test_a_read_of_the_board_says_that_the_core_is_halted(tools, monkeypatch, capsys):  # noqa: F811
    other_core_notes.halted(PROBE, "m55_hp")
    other_core_notes._own.clear()
    probe.FakeJlink(monkeypatch, ap="he")
    rc = probe._run(tools, "read", "0x80010000", "4", core="m55_he")[0]
    assert rc == 0 and EARLIER in capsys.readouterr().err


# ── older tests, now with two cores ─────────────────────────────────────────


class _Both(TwoCores):
    """`before` of those tests counts the sessions that connect, as with one core."""

    def __init__(self, monkeypatch, **kw):
        kw.setdefault("board", guard.Board())
        given = kw.pop("before", None)
        super().__init__(monkeypatch, before=lambda n, *rest: (
            given(n, *rest) if given and not isinstance(n, str) else None), **kw)
        _Both.made.append(self)


@pytest.mark.parametrize("module, name, args", [
    (guard, "test_a_failed_check_writes_nothing_and_reads_again", ()),
    (guard, "test_the_second_failed_check_stops_the_run", ()),
    (guard, "test_after_the_second_failed_check_no_other_entry_starts", ()),
    (guard, "test_a_sector_that_cannot_be_read_completely_is_never_guessed", ()),
    (guard, "test_a_core_that_may_run_again_during_the_read_stops_the_run", ("E000EDF0 = 01010001",)),
    (guard, "test_a_write_without_the_answers_of_the_check_is_not_good", ()),
    (guard, "test_jlink_stops_at_any_line_of_the_write", (139,)),
    (guard, "test_jlink_stops_at_any_line_of_the_write", (255,)),
    (faults, "test_a_hidden_first_write_stops_the_second_try", ()),
    (faults, "test_a_check_that_fails_for_another_reason_says_so", ()),
    (faults, "test_a_failed_write_is_never_marked_as_good", ()),
])
def test_the_older_fault_tests(tmp_path, monkeypatch, module, name, args):
    """They hold as before. And tan writes only DHCSR of the other core, never writes without a proof that it is
    held, and lets it go on only when nothing was written."""
    _Both.made = []
    monkeypatch.setattr(module, "JLink", _Both)
    monkeypatch.setattr(flash_other_core, "has_ports", lambda _ctx: True)
    # Their flash device has no core in its name, which costs one more session (`test_flash_other_core`).
    monkeypatch.setattr(flash_other_core.core_proof, "of_device", lambda _device: "m55_he")
    monkeypatch.setattr(guard, "_codes", lambda out: [c for c in _codes(out) if "other-core" not in c])
    monkeypatch.setattr(faults, "_codes", guard._codes)
    getattr(module, name)(tmp_path, monkeypatch, *args)
    assert _Both.made
    for fake in _Both.made:
        assert all(row[:2] == (HP.address, 0xE000EDF0) for row in fake.chip.wrote)
        for at, session in enumerate(fake.log):
            if session == "write":
                assert fake.log[at - 1] == "look" and fake.at[at][1] & 0x20000, fake.log
