# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: faults while tan holds the other M55, each one as the whole command. And fault tests that are
older than the hold, once more on a board with two cores."""
from __future__ import annotations

import os
import signal

import pytest

from tan.commands import flash_other_core, flash_stopped, other_core_notes
from tan.commands.flash_options import OldDataAnswer
from tan.core.other_core_messages import RESET
from tests.commands import test_flash_sector_guard as guard
from tests.commands import test_flash_sector_guard_faults as faults
from tests.commands import test_probe_command as probe
from tests.commands.test_flash_interrupt import _press, default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_other_core import (
    HALTED, HP, LEFT, PROBE, STOPPED, TwoCores, _he, _notes, _other, _typed,
)
from tests.commands.test_flash_other_core_after import EARLIER, KEEP, _next, tools  # noqa: F401 (fixture)
from tests.commands.test_flash_sector_guard import _codes, _issue, _message
from tests.commands.test_flash_write_guard import _two_slices
from tests.core.test_other_core import _Chip

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: Another chip.
STRANGER = "0x5BA02477"


# ── a core that an earlier tan left halted ──────────────────────────────────


@pytest.mark.parametrize("names, sure", [((None, None), True), (PROBE, False)])
def test_a_core_that_an_earlier_tan_halted_goes_on(tmp_path, monkeypatch, names, sure):
    """Its note says who halted it, nothing is written now, and no write is open. This run has no name for its
    probe, so a note with a name can be about another board, and tan leaves the core as it found it."""
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED))
    other_core_notes.halted(names, "m55_hp")
    other_core_notes._own.clear()
    out = _typed(tmp_path, monkeypatch, "no\n")
    assert out[0] == 1 and "write" not in fake.log
    assert ("release" in fake.log) is sure and fake.halted is not sure and len(_notes()) == (not sure)
    assert sure or _other(out)["leftHalted"] == "halted-before-tan"


def test_it_stays_halted_while_that_write_is_open(tmp_path, monkeypatch):
    first = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))
    assert _he(tmp_path, monkeypatch)[0] == 1 and first.halted
    fake = _next(monkeypatch, first, after=lambda _n, _script, _board, text: text.replace("00130003", "01010001"))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": OldDataAnswer(("keep",))})
    assert out[0] == 1 and not {"write", "release"} & set(fake.log) and fake.halted
    assert _other(out)["leftHalted"] == "earlier-write-open" and len(_notes()) == 1
    assert _issue(out, LEFT).message.endswith(KEEP)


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
def test_every_early_end_says_that_the_core_may_be_halted(tmp_path, monkeypatch, capsys, error):
    fake = TwoCores(monkeypatch)
    _breaks(fake, "check", error)
    with pytest.raises(type(error)):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    said = capsys.readouterr().err
    assert said.count("The M55-HP may still be halted by tan.") == 1 and said.rstrip().endswith(RESET)
    assert "release" not in fake.log and len(_notes()) == 1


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
    assert "The M55-HP may still be halted by tan." in said and "tan reset" not in said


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
