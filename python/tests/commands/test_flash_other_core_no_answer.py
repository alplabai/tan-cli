# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: a board whose boot list starts no program on the M55-HP. Its debug port does not answer then, and
each look at it gets the recorded answer (`other-core-read-no-answer.txt`). The simulated board is that of
`test_flash_other_core.py`."""
from __future__ import annotations

import os
import re

import pytest

from tan.commands import flash_other_core, flash_sector_guard, other_core_notes
from tan.core.other_core_messages import RESET as ADVICE
from tests.commands import test_flash_other_core as two
from tests.commands.test_flash_boot_list import DEVICE, M55_HE, M55_HP, NOW, _board
from tests.commands.test_flash_other_core import HP, LEFT, NEW_HE, NOT_HELD, RUNS, TwoCores, _he, _notes, _other
from tests.commands.test_flash_sector_guard import APP_AT, _before_compare, _codes, _issue, _jlink, _message
from tests.core.test_other_core import FILES, _Chip

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: `(command, answer)` from the first command that reaches the board
ANSWERS = re.findall(r"(?ms)^J-Link>([^\n]*)\n(.*?)(?=^J-Link>|\Z)", FILES["read-no-answer"])[3:]
WITH_HP, WITHOUT_HP = (DEVICE, NEW_HE, M55_HP), (DEVICE, NEW_HE)
LISTED = "The boot list of the board starts a program on that core."
EARLIER = "An earlier tan halted the M55-HP of the board on this probe"
NOT_READ = "tan has not read whether the boot list of the board starts a program on that core."


class Recorded(_Chip):
    """While the port of the M55-HP is dead, only the recorded session is possible: a HOLD or a RELEASE fails the
    test."""

    at = 0

    def line(self, line):
        if HP.address not in self.dead or line.startswith("SelectEmuBySN "):
            return super().line(line)
        self.at = 0 if line == ANSWERS[0][0] else self.at + 1
        if line in ("exec DisableAutoUpdateFW", "si SWD", "speed 1000"):
            return ""
        sent, said = ANSWERS[self.at]
        assert line == sent
        return said


def _silent():
    return Recorded(status=RUNS, dead=(HP.address,))


def _dies_after_the_write(monkeypatch):
    """The M55-HP runs and is held for the write. After the reset its port does not answer."""
    fake = TwoCores(monkeypatch, chip=Recorded(status=RUNS))

    def before(name, _script, _board):
        if "write" in fake.log and name == "look":
            fake.chip.dead = (HP.address,)

    fake.before = before
    return fake


def _looks_after(fake):
    after = fake.log[fake.log.index("write"):]
    assert not {"hold", "release"} & set(after)
    return after.count("look")


def test_the_answers_begin_with_the_switch_to_swd():
    assert ANSWERS[0][0] == "SWDSelect" and ANSWERS[-1][0] == "exit"


@pytest.mark.parametrize("listed", [False, True])
def test_no_answer_before_the_write(tmp_path, monkeypatch, listed):
    """tan writes without the hold. Only a list that has a program for the core makes that a warning."""
    fake = TwoCores(monkeypatch, chip=_silent(), board=_board(*NOW) if listed else _board(DEVICE, M55_HE))
    out = _he(tmp_path, monkeypatch, WITH_HP if listed else WITHOUT_HP)
    assert out[0] == 0, _message(out)
    assert fake.log[:5] == ["look", "look", "look", "check", "write"] and _looks_after(fake) == 0
    found = _other(out)
    assert (found["state"], found["reason"], found["startedByList"]) == ("not-held", "no-answer", listed)
    assert [code for code in _codes(out) if "other-core" in code] == [NOT_HELD] * listed
    if listed:
        issue = _issue(out, NOT_HELD)
        assert issue.severity == "warning" and LISTED in issue.message
    assert any("starts no program on it." in line for line in out[3]) is not listed
    assert _notes() == [] and fake.chip.wrote == []


def test_no_answer_and_a_boot_list_that_tan_has_not_read(tmp_path, monkeypatch):
    """`--raw` reads no boot list."""
    monkeypatch.setattr(two, "_Chip", lambda **_kw: _silent())
    fake, out = two._raw(tmp_path, monkeypatch)
    assert out[0] == 0, out[1]
    assert fake.log == ["check", "look", "look", "look", "write"] and fake.chip.wrote == []
    found = _other(out)
    assert (found["state"], found["reason"], found["startedByList"]) == ("not-held", "no-answer", None)
    issue = _issue(out, NOT_HELD)
    assert issue.severity == "warning" and NOT_READ in issue.message
    assert LEFT not in _codes(out) and _notes() == []


def _next():
    """The next command is another process."""
    other_core_notes._own.clear()
    other_core_notes._told.clear()


def _again(tmp_path, monkeypatch, **kw):
    """A flash with a port that gives no answer."""
    _next()
    fake = TwoCores(monkeypatch, chip=_silent(), board=_board(*WITHOUT_HP), **kw.pop("fake", {}))
    out = _he(tmp_path, monkeypatch, WITHOUT_HP, **kw)
    assert "hold" not in fake.log and _other(out)["reason"] == "no-answer"
    return out


def test_a_good_flash_ends_the_note_of_an_earlier_tan(tmp_path, monkeypatch, capsys):
    """tan sends no HOLD, but the reset after the write is as good for that core as `tan reset`."""
    other_core_notes.halted((None, None), "m55_hp")
    out = _again(tmp_path, monkeypatch)
    assert out[0] == 0 and _jlink(out)["reset"] == "pin-reset", _message(out)
    assert EARLIER in capsys.readouterr().err
    assert [note.reset_sent for note in _notes()] == [True]
    assert _again(tmp_path, monkeypatch)[0] == 0
    assert EARLIER not in capsys.readouterr().err


@pytest.mark.parametrize("end", [
    "write failed", "other data", "earlier open", "no reset", "unconfirmed", "J-Link may run", "not sure", "raw"])
def test_every_other_end_keeps_the_note_of_an_earlier_tan(tmp_path, monkeypatch, capsys, end):
    """`other data`: tan reads it after the reset. `not sure`: only one of the two names a probe, so it can be
    another board."""
    other_core_notes.halted(("123456", None) if end == "not sure" else (None, None), "m55_hp")
    if end == "raw":
        _next()
        monkeypatch.setattr(two, "_Chip", lambda **_kw: _silent())
        fake, out = two._raw(tmp_path, monkeypatch)
        assert "hold" not in fake.log and _other(out)["reason"] == "no-answer"
    else:
        if end == "earlier open":
            monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: True)
        if end == "J-Link may run":
            monkeypatch.setattr(flash_sector_guard, "jlink_may_run", lambda _ctx: True)
        fake = {
            "write failed": {"stop_at": lambda line: line.startswith("loadbin")},
            "other data": {"before": _before_compare(APP_AT + 4, b"\x00")},
            "unconfirmed": {"after": lambda _n, script, _board, text: text.replace(
                "J-Link>r\n", "J-Link>r\n****** Error: Failed to halt CPU\n") if "loadbin" in script else None},
        }.get(end, {})
        out = _again(tmp_path, monkeypatch, fake=fake, probe_kwargs={"no_reset": end == "no reset"})
    assert out[0] == (end in ("write failed", "other data")), _message(out)
    assert _jlink(out)["reset"] == {
        "write failed": "unconfirmed", "no reset": "not-sent", "raw": "not-sent",
        "unconfirmed": "unconfirmed"}.get(end, "pin-reset")
    assert EARLIER in capsys.readouterr().err
    assert [note.reset_sent for note in _notes()] == [False]


def test_no_answer_after_a_write_whose_list_starts_nothing_there(tmp_path, monkeypatch):
    """As tan expects it. The next flash of this board goes on, too."""
    fake = _dies_after_the_write(monkeypatch)
    out = _he(tmp_path, monkeypatch, WITHOUT_HP)
    assert out[0] == 0, _message(out)
    assert "hold" in fake.log and _looks_after(fake) == 3
    found = _other(out)
    assert (found["state"], found["silentAfterReset"], found["released"]) == ("held", True, None)
    assert "leftHalted" not in found and not [code for code in _codes(out) if "other-core" in code]
    assert any("The new boot list starts no program on it." in line for line in out[3])
    assert [note.reset_sent for note in _notes()] == [True]

    other_core_notes._own.clear()  # the next command is another process
    fake = TwoCores(monkeypatch, chip=_silent(), board=_board(*WITHOUT_HP))
    out = _he(tmp_path, monkeypatch, WITHOUT_HP)
    assert out[0] == 0 and "hold" not in fake.log and _other(out)["reason"] == "no-answer"
    assert not [code for code in _codes(out) if "other-core" in code]


def test_no_answer_after_a_write_whose_list_starts_the_core(tmp_path, monkeypatch):
    """Then the silence is not expected, and one look is enough for the warning. The flash itself was good."""
    fake = _dies_after_the_write(monkeypatch)
    out = _he(tmp_path, monkeypatch, WITH_HP)
    assert out[0] == 0, _message(out)
    assert "hold" in fake.log and _looks_after(fake) == 1
    found = _other(out)
    assert (found["state"], found["leftHalted"], found["released"]) == ("held", "reset-not-seen", None)
    assert "silentAfterReset" not in found
    issue = _issue(out, LEFT)
    assert issue.severity == "warning" and issue.message.endswith(ADVICE)
    assert [note.reset_sent for note in _notes()] == [False]
