# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: Flow D and `--raw` hold the M55 that the write does not halt. The commands run against a
simulated J-Link, and the debug ports are the model of `tests/core/test_other_core.py`."""
from __future__ import annotations

import io
import json
import os
import re
import sys
from pathlib import Path

import pytest

from tan.commands import flash_options, flash_other_core, flash_sector_guard, flash_stopped, jlink_process
from tan.commands import core_sizes, other_core_notes
from tan.commands.flash_options import OldDataAnswer
from tan.core import other_core as oc
from tan.core import flash_backup as backup
from tan.core.ap_access import script as build
from tan.core.other_core_messages import RESET as ADVICE
from tan.core.ram_run import HP_AP_ADDR
from tan.core.sector_pad import Region
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_boot_list import (
    DEVICE, M55_HE, M55_HP, NEW_HP, NOW, REGION, _board, _run, package, updated,
)
from tests.commands.test_flash_interrupt import _press, default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_sector_guard import JLink, _codes, _issue, _jlink, _message, _records
from tests.commands.test_flash_write_guard import _two_slices
from tests.core.test_other_core import _Chip

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

RUNS, RESET, HALTED = 0x01010000, 0x02000000, 0x00130003
HP = oc.Port("m55_hp", HP_AP_ADDR, 1024.0)
NEW_HE = updated(M55_HE)
GOOD = ["look", "hold", "check", "look", "write"]
STOPPED, NOT_HELD, LEFT = (
    "flash.other-core-not-stopped", "flash.other-core-not-held", "flash.other-core-left-halted")
PROBE = ("999000001", None)


def _with_id(out):
    """J-Link names the chip when it connects, and tan compares that with what the READ has read."""
    said, connect = "Found SW-DP with ID 0x4C013477\n", "J-Link>connect\n"
    out.stdout = out.stdout.replace(connect, connect + said) if connect in out.stdout else said + out.stdout
    return out


def _says_size(out, dtcmcr):
    asked = "J-Link>mem32 0xE001E014, 0x1\n"
    out.stdout = out.stdout.replace(asked, f"{asked}E001E014 = {dtcmcr} \n")
    return out


class TwoCores(JLink):
    """`JLink` with the debug ports. The write session halts the M55-HE. A reset starts both cores."""

    def __init__(self, monkeypatch, *, chip=None, pin_reset=True, dtcmcr="00000049", **kw):
        """`dtcmcr`: of the core that J-Link halts. `00000049`: the M55-HE, `00000059`: the M55-HP. `pin_reset`:
        the reset after the write starts the M55-HP, or the DHCSR that it leaves there; `False`: no change."""
        kw.setdefault("board", _board(*NOW))
        super().__init__(monkeypatch, **kw)
        self.dtcmcr = dtcmcr
        self.chip, self.pin_reset, self.log = chip or _Chip(status=RUNS), pin_reset, []
        #: `(name of the session, DHCSR of the M55-HP at its start)`
        self.at = []
        #: `(arguments, script)` of each session that connects
        self.sent = []

    def _spawn(self, argv, script, *args, **kw):
        if "SWDSelect" in script and "DP 2" in script:
            name = "hold" if "0xA05F0003" in script else "release" if "0xA05F0000" in script else "look"
            self._note(name)
            if self.before:
                self.before(name, script, self)
            said = "".join(f"J-Link>{line}\n{self.chip.line(line)}" for line in script.splitlines())
            from tan.commands import flash_cmd
            return flash_cmd._Outcome(success=True, returncode=0, stdout=(
                "SEGGER J-Link Commander V10.16 (Compiled Dec 22 2026 14:34:55)\n" + said))
        if "ShowEmuList" in script:
            return super()._spawn(argv, script, *args, **kw)
        self._note("write" if "loadbin" in script else "check" if (
            "0xE001E014" in script) else "after")
        out = super()._spawn(argv, script, *args, **kw)
        self.sent.append((tuple(argv), script))
        if self.pin_reset and "J-Link>RSetType 2" in out.stdout:
            self.chip.status[HP.address] = RUNS | RESET if self.pin_reset is True else self.pin_reset
        return _with_id(_says_size(out, self.dtcmcr))

    def _note(self, name):
        self.log.append(name)
        self.at.append((name, self.chip.status[HP.address]))

    @property
    def halted(self):
        return bool(self.chip.status[HP.address] & 0x20000)


class Resets(TwoCores):
    """For `tests/scripts`: a reset starts the program that the list on the board has now. `starts()`: does it
    have one for the M55-HP? `after_reset(starts)`: DHCSR of that core then; `None`: its port is silent."""

    def __init__(self, monkeypatch, starts, **kw):
        super().__init__(monkeypatch, pin_reset=False, **kw)
        self.starts, self.after_reset = starts, lambda _starts: RUNS | RESET

    def _spawn(self, argv, script, *args, **kw):
        out = super()._spawn(argv, script, *args, **kw)
        if "J-Link>RSetType 2" in out.stdout:
            self.reset()
        return out

    def reset(self):
        word = self.after_reset(self.starts())
        self.chip.dead, self.chip.status[HP.address] = (HP.address,) if word is None else (), word or 0


def _args(then, app, more=", atoc_unqueryable: true", device="AE822FA0E5597LS0_M55_HE"):
    return (f'{{jlink_flash_device: {device}, slot0_load_address: "0x{app.address:x}", '
            f'atoc: pkg.bin, atoc_address: "0x{REGION.end - len(package(*then)[0]):x}", '
            f"confirm: true{more}}}")


def _he(tmp_path, monkeypatch, then=(DEVICE, NEW_HE, M55_HP), app=NEW_HE, more=", atoc_unqueryable: true", **kw):
    """Flash the program of the M55-HE, so that the M55-HP is the other core."""
    options = {**kw.pop("probe_kwargs", {})}
    named = {"device": kw.pop("device")} if "device" in kw else {}
    return _run(tmp_path, monkeypatch, then, app=app, flash_args=_args(then, app, more, **named),
                probe_kwargs=options, **kw)


def _other(out):
    return _jlink(out)["otherCore"]


def _notes():
    return other_core_notes.of((None, None))


# ── a good write ────────────────────────────────────────────────────────────


def test_the_core_is_held_during_the_write_and_the_reset_starts_it(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0, _message(out)
    assert fake.log[: len(GOOD)] == GOOD
    assert "release" not in fake.log and not fake.halted and _notes() == []
    # The register at the start of the write session: halted, and no reset since the check.
    at = dict(fake.at)["write"]
    assert at & 0x20000 and not at & RESET
    found = _other(out)
    assert (found["core"], found["port"], found["state"], found["tries"], found["released"],
            found["stayedHalted"]) == ("m55_hp", "0x00200000", "held", 1, True, False)
    assert not [code for code in _codes(out) if "other-core" in code or "hp-runs" in code]
    names = json.dumps(out[1]["connection"])
    assert names.count('"other core check"') == 3 and names.count('"other core halt"') == 1
    assert fake.log[-1] == "look" and fake.log[-2] != "write"  # after the check of the new data


def _after_the_reset(tmp_path, monkeypatch, *, leaves=HALTED | RESET, before=None, unconfirmed=False,
                     then=(DEVICE, NEW_HE, M55_HP)):
    """A good write with its reset, which does not start the M55-HP by itself. `leaves`: its DHCSR after that.
    `unconfirmed`: J-Link says that something failed at the reset, so tan does not know whether it was sent."""
    def after(_n, script, _board, text):
        if unconfirmed and "loadbin" in script:
            return text.replace("J-Link>r\n", "J-Link>r\n****** Error: Failed to halt CPU\n")
        return None

    fake, at = TwoCores(monkeypatch, pin_reset=leaves, after=after), []

    def look(name, script, board):
        if "write" in fake.log and name in ("look", "release"):
            at.append(name)
            if before:
                before(fake, at)

    fake.before = look
    return fake, at, _he(tmp_path, monkeypatch, then)


@pytest.mark.parametrize("unconfirmed", [False, True])
@pytest.mark.parametrize("leaves, sessions, left, released, words", [
    (HALTED | RESET, ["look", "release", "look"], None, True, ""),
    # The reset has not reached it: it stands in its old program, and the flash has changed.
    (HALTED, ["look"], "reset-not-seen", False, "It stands in the middle of its old program"),
    (RUNS | RESET, ["look"], None, True, ""),
    # Something let it go on, but not the reset.
    (RUNS, ["look"], "runs-without-a-reset", None, "its old program may be running")])
def test_the_core_after_the_reset(
        tmp_path, monkeypatch, leaves, sessions, left, released, words, unconfirmed):
    """Nobody has measured yet that the reset starts a halted core. Only the mark of a reset in DHCSR shows that
    it has reached the core, so only then may tan let it go on, or say that it runs."""
    fake, at, out = _after_the_reset(tmp_path, monkeypatch, leaves=leaves, unconfirmed=unconfirmed)
    assert out[0] == 0, _message(out)
    assert _jlink(out)["reset"] == ("unconfirmed" if unconfirmed else "pin-reset")
    found = _other(out)
    assert at == sessions and fake.halted is (leaves == HALTED)
    assert (found.get("leftHalted"), found["released"], found["stayedHalted"]) == (
        left, released, released is False)
    assert [n.reset_sent for n in _notes()] == [False] * (left is not None)
    assert (LEFT in _codes(out)) is (left is not None)
    if left:
        said = _issue(out, LEFT).message
        assert words in said and said.endswith(ADVICE)


@pytest.mark.parametrize("bad, sessions", [("silent", 1), ("lost release", 2), ("halts again", 3)])
def test_no_clear_answer_after_the_reset(tmp_path, monkeypatch, bad, sessions):
    def before(fake, at):
        if bad == "silent":
            fake.chip.dead = (HP.address,)
        if bad == "lost release" and at[-1] == "release":
            fake.chip.dead = (HP.address,)
        if bad == "halts again" and len(at) == 3:
            fake.chip.status[HP.address] = HALTED

    _fake, at, out = _after_the_reset(tmp_path, monkeypatch, before=before)
    assert out[0] == 0, _message(out)
    assert at == ["look", "release", "look"][:sessions] and len(_notes()) == 1
    found = _other(out)
    assert (found["released"], found["stayedHalted"], found["leftHalted"]) == (
        None, False, "reset-not-seen" if bad == "silent" else "release-failed")
    said = _issue(out, LEFT).message
    assert "may still be halted" in said and said.endswith(ADVICE)  # the write was good


@pytest.mark.parametrize("answers, looks, left", [
    ({}, 3, None),  # it never answers
    ({2: RUNS}, 2, "reset-not-seen"),  # the first look can have cleared the mark of the reset
    ({3: HALTED}, 3, "reset-not-seen"),
    ({2: RUNS | RESET}, 2, None), ({2: HALTED | RESET}, 4, None)])
def test_a_new_list_that_starts_nothing_on_the_core(tmp_path, monkeypatch, answers, looks, left):
    """Then no answer is what tan expects, but three looks must agree."""
    def before(fake, at):
        status = answers.get(len(at))
        fake.chip.dead = (HP.address,) if status is None and len(at) <= 3 and not fake.chip.back else ()
        if status is not None:
            fake.chip.status[HP.address], fake.chip.back = status, True

    monkeypatch.setattr(_Chip, "back", False, raising=False)
    fake, at, out = _after_the_reset(tmp_path, monkeypatch, before=before, then=(DEVICE, NEW_HE))
    assert out[0] == 0, _message(out)
    assert len(at) == looks and ("release" in at) is (answers.get(2) == HALTED | RESET)
    found = _other(out)
    assert found.get("leftHalted") == left and (LEFT in _codes(out)) is (left is not None)
    quiet = not answers
    assert found["released"] is (None if quiet or left else True)
    assert found.get("silentAfterReset", False) is quiet
    assert any("The new boot list starts no program on it." in line for line in out[3]) is quiet
    # The note stays, but it blocks nothing.
    assert [n.reset_sent for n in _notes()] == ([True] if quiet else [False] if left else [])


@pytest.mark.parametrize("why", ["old list", "earlier open", "no reset"])
def test_no_answer_is_only_good_after_a_good_write_that_starts_nothing_there(tmp_path, monkeypatch, why):
    if why == "earlier open":
        monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: True)
    fake = TwoCores(monkeypatch)

    def before(name, _script, _board):
        if "write" in fake.log and name == "look":
            fake.chip.dead = (HP.address,)

    fake.before = before
    then = (DEVICE, NEW_HE, M55_HP) if why == "old list" else (DEVICE, NEW_HE)
    out = _he(tmp_path, monkeypatch, then, probe_kwargs={"no_reset": why == "no reset"})
    assert out[0] == 0 and LEFT in _codes(out) and [n.reset_sent for n in _notes()] == [False]
    assert "silentAfterReset" not in _other(out)


def test_a_failed_session_after_a_good_write_is_no_exception(tmp_path, monkeypatch):
    fake, real = TwoCores(monkeypatch), flash_other_core.fc._save_session_log

    def save(ctx, entry_id, name, *args):
        if name == "other-core-check" and "write" in fake.log:
            raise OSError(28, "No space left on device")
        return real(ctx, entry_id, name, *args)

    monkeypatch.setattr(flash_other_core.fc, "_save_session_log", save)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and len(_notes()) == 1
    assert (_other(out)["released"], _other(out)["leftHalted"]) == (None, "reset-not-seen")
    assert LEFT in _codes(out)


def test_no_session_before_the_write_is_new_but_these(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    _he(tmp_path, monkeypatch)
    assert fake.log.count("write") == 1 and fake.log[fake.log.index("write") - 1] == "look"
    assert fake.log.count("hold") == 1


@pytest.mark.parametrize("sizes", [{}, {"m55_he": 256.0, "m55_hp": 1024.0}])
def test_a_write_without_a_reset_leaves_the_core_halted(tmp_path, monkeypatch, sizes):
    """The program of the M55-HP lies in another sector. With `sizes`, tan has even proven that."""
    monkeypatch.setattr(core_sizes, "from_sdk", lambda *_a: sizes)
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and fake.halted and "release" not in fake.log and len(_notes()) == 1
    found = _other(out)
    assert (found["state"], found["stayedHalted"], found["released"], found["leftHalted"]) == (
        "held", True, False, "no-reset")
    said = f"m55_hp: The M55-HP is halted and stays halted, because tan sent no reset after this write. {ADVICE}"
    assert _issue(out, LEFT).message == said and any(said in line for line in out[3])


@pytest.mark.parametrize("status, left", [(RUNS, False), (RUNS | RESET, True)])
def test_no_release_is_written_to_a_core_that_is_not_held(tmp_path, monkeypatch, status, left):
    """The look before the release finds another state than tan left there. The user has answered no."""
    fake = TwoCores(monkeypatch)

    def before(name, _script, _board):
        if name == "look" and "check" in fake.log:
            fake.chip.status[HP.address] = status

    fake.before = before
    out = _typed(tmp_path, monkeypatch, "no\n")
    assert out[0] == 1 and fake.log[-1] == "look" and not {"release", "write"} & set(fake.log)
    assert (LEFT in _codes(out)) is left and len(_notes()) == left


def test_no_later_entry_starts_when_the_core_does_not_halt(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = TwoCores(monkeypatch)
    fake.chip.halts = False
    out = _he(tmp_path, monkeypatch)
    assert [entry["status"] for entry in out[1]["entries"]] == ["failed", "skipped"]
    assert fake.log.count("hold") == 3 and "write" not in fake.log


# ── no hold ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("starts_hp", [True, False])
def test_a_silent_port_does_not_stop_the_write(tmp_path, monkeypatch, starts_hp):
    then = (DEVICE, NEW_HE, M55_HP) if starts_hp else (DEVICE, NEW_HE)
    board = _board(*NOW) if starts_hp else _board(DEVICE, M55_HE)
    fake = TwoCores(monkeypatch, chip=_Chip(status=RUNS, dead=(HP.address,)), board=board)
    out = _he(tmp_path, monkeypatch, then)
    assert out[0] == 0, _message(out)
    assert fake.log[:5] == ["look", "look", "look", "check", "write"] and fake.chip.wrote == []
    assert (_other(out)["state"], _other(out)["reason"]) == ("not-held", "no-answer")
    assert (NOT_HELD in _codes(out)) is starts_hp
    assert any("starts no program on it" in line for line in out[3]) is not starts_hp
    assert not [t for t in (*out[3], *(i.message for i in out[2])) if "not running" in t]


def test_a_core_that_does_not_halt_stops_the_write(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    fake.chip.halts = False
    before = {a: bytes(d) for a, d in fake.board.sectors.items()}
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and "write" not in fake.log and "check" not in fake.log
    assert {a: bytes(d) for a, d in fake.board.sectors.items()} == before and _records() == []
    assert _codes(out)[0] == STOPPED and fake.log.count("hold") == 3
    assert "could not prove that the M55-HP is halted in 3 tries" in _message(out)
    assert _other(out)["state"] == "not-stopped"


@pytest.mark.parametrize("when", ["check", "look"])
def test_a_reset_after_the_hold_stops_the_write(tmp_path, monkeypatch, when):
    """The READ directly before the write sees it, also when the core halts again by itself."""
    fake = TwoCores(monkeypatch)

    def before(name, _script, _board):
        held = "hold" in fake.log and "write" not in fake.log
        if held and (name == when if isinstance(name, str) else when == "check"):
            fake.chip.status[HP.address] = HALTED | RESET

    fake.before = before
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and "write" not in fake.log and _codes(out)[0] == STOPPED
    assert "the core was reset" in _message(out) and _records() == []


def test_a_silent_port_after_the_hold_stops_the_write(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)

    def before(name, _script, _board):
        if name == "look" and "hold" in fake.log:
            fake.chip.dead = (HP.address,)

    fake.before = before
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and "write" not in fake.log and _codes(out)[0] == STOPPED
    # tan cannot let the core go on now, and says so.
    assert "may still be halted" in _issue(out, LEFT).message and len(_notes()) == 1


# ── a bad write, and after it ───────────────────────────────────────────────


def _failed(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.log.count("write") == 1
    return fake, out


def test_after_a_failed_write_the_core_stays_halted(tmp_path, monkeypatch):
    fake, out = _failed(tmp_path, monkeypatch)
    assert fake.halted and "release" not in fake.log
    said = _issue(out, LEFT).message
    assert said.endswith("Keep the board switched on and do not reset it; run the same command again.")
    assert "tan reset" not in said and any(said in line for line in out[3])
    assert len(_notes()) == 1


def test_the_next_flash_repairs_it_and_the_core_runs(tmp_path, monkeypatch, capsys):
    fake, _out = _failed(tmp_path, monkeypatch)
    capsys.readouterr()
    other_core_notes._own.clear()  # the next command is another process
    chip, board = fake.chip, fake.board
    again = TwoCores(monkeypatch, chip=chip, board=board)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": OldDataAnswer(("keep",))})
    assert "An earlier tan halted the M55-HP" in capsys.readouterr().err
    assert out[0] == 0, _message(out)
    assert not again.halted and _notes() == []


def test_the_repair_goes_on_when_the_core_cannot_be_held(tmp_path, monkeypatch):
    """An earlier flash is open: a refusal would block the only way to repair the board."""
    monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: True)
    fake = TwoCores(monkeypatch)
    fake.chip.halts = False
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.log.count("write") == 1
    said = _issue(out, NOT_HELD).message
    assert "could not prove that the M55-HP was halted during the write" in said


def test_a_core_that_was_halted_before_stays_halted(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and fake.halted and "release" not in fake.log and _notes() == []
    assert _issue(out, LEFT).message == (
        "m55_hp: The M55-HP was halted before tan came, so tan leaves it halted. If you did not halt it with a "
        "debugger, switch the board's power off and on.")


def _names_its_core(sent, device):
    """With both cores on, J-Link takes the M55-HP for the generic device, and the end of such a session can
    let the held core go on."""
    assert sent
    for argv, script in sent:
        named = re.findall(r"(?m)^device (\S+)$", script)
        named += [value for name, value in zip(argv, argv[1:]) if name == "-device"]
        assert named and set(named) == {device}, script


@pytest.mark.parametrize("options", [{}, {"readback": True}, {"no_reset": True}, {
    "no_reset": True, "readback": True}])
@pytest.mark.parametrize("bad", [None, "loadbin", "savebin", "unread"])
def test_every_session_names_the_core_that_writes(tmp_path, monkeypatch, options, bad):
    """Good and failed writes with their read-backs, and the same command once more after them. `savebin`:
    the read-back finds other data. `unread`: the core runs in the write session."""
    def after(_n, script, simulated, text):
        if bad == "savebin" and "loadbin" in script:
            simulated.poke(NEW_HE.address, b"\x55")
        if bad == "unread" and "loadbin" in script:
            return text.replace("00130003", "01010001")
        return None

    fake = TwoCores(monkeypatch, after=after, stop_at=(
        lambda line: line.startswith("loadbin")) if bad == "loadbin" else None)
    out = _he(tmp_path, monkeypatch, probe_kwargs=options)
    assert (out[0] == 0) is (bad is None) and fake.log.count("write") == 1
    _names_its_core(fake.sent, "AE822FA0E5597LS0_M55_HE")
    again = TwoCores(monkeypatch, chip=fake.chip, board=fake.board)
    _he(tmp_path, monkeypatch, probe_kwargs={**options, "old_data": OldDataAnswer(("keep",))})
    _names_its_core(again.sent, "AE822FA0E5597LS0_M55_HE")


# ── a question, and signals ─────────────────────────────────────────────────


def _typed(tmp_path, monkeypatch, typed):
    """The new boot list starts no program on the M55-HP, so tan asks."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    given = OldDataAnswer(may_ask=True, terminal=True)
    return _he(tmp_path, monkeypatch, (DEVICE, NEW_HE), more="", probe_kwargs={"old_data": given})


@pytest.mark.parametrize("typed", ["yes\n", "no\n"])
def test_the_core_runs_while_the_user_types(tmp_path, monkeypatch, typed):
    fake, seen = TwoCores(monkeypatch), []
    real = flash_options.read_line

    def read_line(seconds):
        seen.append(fake.halted)
        return real(seconds)

    monkeypatch.setattr(flash_options, "read_line", read_line)
    out = _typed(tmp_path, monkeypatch, typed)
    assert seen == [False]
    assert fake.log[:5] == ["look", "hold", "check", "look", "release"]
    if typed == "no\n":
        assert out[0] == 1 and "write" not in fake.log and not fake.halted and _notes() == []
        return
    assert out[0] == 0, _message(out)
    rest = fake.log[5:]
    assert rest[rest.index("hold") - 1] == "look" and rest[rest.index("write") - 1] == "look"


def test_ctrl_c_while_the_core_is_held(tmp_path, monkeypatch, capsys):
    fake, pressed = TwoCores(monkeypatch), []
    press = _press(1, "")

    def before(name, script, board):
        if name == "look" and "hold" in fake.log and not pressed:
            pressed.append(name)
            press(name, script, board)

    fake.before = before
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    # Nothing was written, so tan gives the core back before it ends.
    assert fake.log == ["look", "hold", "check", "look", "look", "release"] and not fake.halted
    said = capsys.readouterr().err
    assert "It lets that core go on, and then ends." in said and "may still be halted" not in said
    assert _notes() == []


def test_a_note_is_there_before_the_hold(tmp_path, monkeypatch):
    fake, seen = TwoCores(monkeypatch), []
    fake.before = lambda name, *_a: name == "hold" and seen.append(len(_notes()))
    _he(tmp_path, monkeypatch)
    assert seen == [1]


# ── `--raw` ─────────────────────────────────────────────────────────────────


class RawTwoCores(raw.FakeJlink):
    """The flash device of these tests names no core, so only the halt check shows which one J-Link halts."""

    def __init__(self, monkeypatch, *, dtcmcr="00000049", **kw):
        super().__init__(monkeypatch, **kw)
        self.chip, self.log, self.sent, self.dtcmcr = _Chip(status=RUNS), [], [], dtcmcr

    def _spawn(self, argv, script, *args, **kw):
        if "SWDSelect" in script and "DP 2" in script:
            self.log.append("hold" if "0xA05F0003" in script else "release" if "0xA05F0000" in script
                            else "look")
            said = "".join(f"J-Link>{line}\n{self.chip.line(line)}" for line in script.splitlines())
            from tan.commands import flash_cmd
            return flash_cmd._Outcome(success=True, returncode=0, stdout=(
                "SEGGER J-Link Commander V10.16 (Compiled Dec 22 2026 14:34:55)\n" + said))
        if "ShowEmuList" not in script:
            self.log.append("write" if "loadbin" in script else "check")
            self.sent.append((tuple(argv), script))
            out = super()._spawn(argv, script, *args, **kw)
            if self.dtcmcr and "0xE001E014" in script:
                out.stdout = f"J-Link>mem32 0xE001E014, 0x1\nE001E014 = {self.dtcmcr} \n{out.stdout}"
            return _with_id(out)
        return super()._spawn(argv, script, *args, **kw)


#: The flash device names no core: the halt check comes first, and once more after the halt.
LATE = ["check", "look", "hold", "check", "look", "write"]
#: `read_back` of `RawTwoCores`: the board does not hold the new data.
OLD_DATA = {0: bytes(2 * raw.SECTOR)}


def _raw(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(flash_other_core, "has_ports", lambda _ctx: True)
    data, paths = raw._setup(tmp_path, monkeypatch)
    fake = RawTwoCores(monkeypatch, **kw)
    fake.blobs = data
    return fake, raw._run(tmp_path, raw._specs(paths))


def test_raw_holds_the_core_and_leaves_it_halted(tmp_path, monkeypatch):
    fake, out = _raw(tmp_path, monkeypatch)
    assert out[0] == 0, out[1]
    assert fake.log == LATE and fake.chip.status[HP.address] & 0x20000
    said = _issue(out, LEFT).message
    # A session of this device can take the held core and let it go on, so tan is not sure.
    assert "or a J-Link session may have let the core go on, so tan does not know" in said
    assert said.endswith(ADVICE) and _other(out)["stayedHalted"] is False


def test_raw_holds_the_core_that_j_link_does_not_halt(tmp_path, monkeypatch):
    fake, out = _raw(tmp_path, monkeypatch, dtcmcr="00000059")
    assert out[0] == 0 and fake.log == LATE
    assert (_other(out)["core"], _other(out)["port"]) == ("m55_he", "0x00300000")
    assert (_other(out)["state"], _other(out)["reason"]) == ("not-held", "core-of-the-write-not-known")
    said = _issue(out, NOT_HELD).message
    assert "tan halted the M55-HE before the write, but cannot prove that it stayed halted" in said


def _other_core_answers(monkeypatch, fake, dtcmcr):
    """The sessions of tan have woken the M55-HP, so from the HOLD on J-Link finds another core."""
    real = fake.chip.line

    def line(text):
        if text == "WriteAP 3 0xA05F0003":
            fake.dtcmcr = dtcmcr
        return real(text)

    monkeypatch.setattr(fake.chip, "line", line)


@pytest.mark.parametrize("dtcmcr", ["00000059", "00000051"], ids=["the other core", "not known"])
@pytest.mark.parametrize("repair", [False, True])
def test_j_link_takes_another_core_after_the_hold(tmp_path, monkeypatch, dtcmcr, repair):
    monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: repair)
    fake = TwoCores(monkeypatch)
    _other_core_answers(monkeypatch, fake, dtcmcr)
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE")
    hold = fake.log.index("hold")
    assert fake.log[hold - 1: hold + 2] == ["look", "hold", "check"]
    assert _other(out)["reason"] == "core-of-the-write-not-known"
    if repair:
        assert out[0] == 0 and _other(out)["state"] == "not-held" and NOT_HELD in _codes(out)
        return
    assert out[0] == 1 and "write" not in fake.log and _codes(out)[0] == STOPPED and _records() == []
    assert "names no core, so J-Link looks for one in each session" in _message(out)
    assert not fake.halted and _notes() == []


def test_the_second_halt_check_fails(tmp_path, monkeypatch):
    """The core that writes does not halt any more: tan writes nothing, and lets the other one go on."""
    fake = TwoCores(monkeypatch, after=lambda _n, _script, _board, text: text.replace(
        "00130003", "01010001") if "hold" in fake.log else None)
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE")
    assert out[0] == 1 and "write" not in fake.log and fake.log[-2:] == ["look", "release"]
    assert not fake.halted and _notes() == [] and _records() == []
    assert "The core did not halt" in _message(out) and STOPPED not in _codes(out)  # the reason of that check


@pytest.mark.parametrize("dtcmcr", [None, "00000051"], ids=["not read", "512 KB"])
def test_raw_without_a_known_core_warns(tmp_path, monkeypatch, dtcmcr):
    fake, out = _raw(tmp_path, monkeypatch, dtcmcr=dtcmcr)
    assert out[0] == 0 and fake.log == ["check", "write"]
    found = _other(out)
    assert (found["core"], found["state"], found["reason"], found["released"]) == (
        None, "not-held", "core-of-the-write-not-known", None)
    said = _issue(out, NOT_HELD).message
    assert "the J-Link flash device names no core" in said and any(said in line for line in out[3])


@pytest.mark.parametrize("dtcmcr", ["00000049", "00000051"])
def test_a_flash_device_without_a_core(tmp_path, monkeypatch, dtcmcr):
    """The same for an ordinary write: `PART_PROFILE`."""
    fake = TwoCores(monkeypatch, dtcmcr=dtcmcr)
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE")
    assert out[0] == 0, _message(out)
    known = dtcmcr == "00000049"
    before = [name for name in fake.log[: fake.log.index("write")] if name != "check"]
    assert before == ["look", "hold", "look"] * known and fake.log[0] == "check"
    assert not known or fake.log[fake.log.index("write") - 4:][:4] == ["look", "hold", "check", "look"]
    # Never `held`: no recorded output of a write session names the core that J-Link took.
    assert (_other(out)["state"], _other(out)["reason"]) == ("not-held", "core-of-the-write-not-known")
    assert NOT_HELD in _codes(out) and not fake.halted and _notes() == []


@pytest.mark.parametrize("options, left", [({}, "runs-without-a-reset"), ({"no_reset": True}, "no-reset")])
def test_a_session_after_the_write_lets_the_core_go_on(tmp_path, monkeypatch, options, left):
    """With such a device name the compare after the write can take the held core, and its end frees it."""
    fake = TwoCores(monkeypatch, pin_reset=False)
    monkeypatch.setattr(fake, "_note", lambda name, real=fake._note: (
        real(name), "write" in fake.log and name in ("check", "after") and fake.chip.status.update(
            {HP.address: RUNS})))
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE", probe_kwargs=options)
    assert out[0] == 0 and "release" not in fake.log and not fake.halted
    found = _other(out)
    assert (found["leftHalted"], found["released"], found["stayedHalted"]) == (left, None, False)
    assert len(_notes()) == 1 and _issue(out, LEFT).message.endswith(ADVICE)


@pytest.mark.parametrize("no_reset", [False, True])
def test_a_good_write_while_an_earlier_one_stays_open(tmp_path, monkeypatch, no_reset):
    """To run the good command again does not repair the earlier flash, and no reset is safe."""
    backup.save_record(
        backup.default_store(os.environ), "m55_he", [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
        {0x80300000: b"\x33" * 0x4000}, probe_serial=None, usb_path="9-9")
    backup.set_jlink_may_run(_records()[0], False)
    TwoCores(monkeypatch, pin_reset=HALTED)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": no_reset})
    assert out[0] == 0 and "flash.backup-open" in _codes(out), _message(out)
    said = _issue(out, LEFT).message
    assert "Keep the board switched on and do not reset it" in said and "`flash.backup-open` says how" in said
    assert "same command again" not in said and "tan reset" not in said and "off and on" not in said


def test_a_failed_raw_write_leaves_it_halted(tmp_path, monkeypatch):
    fake, out = _raw(tmp_path, monkeypatch, write_rc=1, read_back=OLD_DATA)
    assert out[0] == 1 and "release" not in fake.log and fake.chip.status[HP.address] & 0x20000
    assert "do not reset it" in _issue(out, LEFT).message
    assert len(fake.sent) > 2  # with the read-back after the failed write
    _names_its_core(fake.sent, "PART")


# ── what the rest needs ─────────────────────────────────────────────────────


def test_only_the_ensemble_e8_has_proven_ports(tmp_path, monkeypatch):
    ctx = type("Ctx", (), {"sdk_root": str(tmp_path), "sku": "S", "silicon": None})()
    monkeypatch.setattr(flash_sector_guard, "size_measured", lambda _ctx: False)
    assert flash_other_core.port_of(ctx, "m55_he") is None
    monkeypatch.setattr(flash_sector_guard, "size_measured", lambda _ctx: True)
    assert flash_other_core.port_of(ctx, "m55_he") == HP
    assert flash_other_core.port_of(ctx, "m55_hp").core == "m55_he"
    assert flash_other_core.port_of(ctx, None) is None


def test_the_starter_sends_the_lines_that_the_board_test_sends(tmp_path):
    """A stand-in for J-Link that prints the script it gets."""
    exe = tmp_path / "JLinkExe"
    exe.write_text('#!/bin/sh\nfor last; do :; done\ncat "$last"\n', encoding="utf-8")
    exe.chmod(0o755)
    text = (Path(__file__).parents[1] / "fixtures" / "other_core_scripts.txt").read_text(encoding="utf-8")
    known = dict(re.findall(r"(?ms)^# (\w+)\n(.*?)(?=^# |\Z)", text))
    for name, steps in (("READ", oc.read_steps), ("HOLD", oc.hold_steps), ("RELEASE", oc.release_steps)):
        out = jlink_process.spawn(
            ["JLinkExe", "-NoGui", "1", "-CommanderScript"], build(oc.HEAD, steps(HP)), 20.0, str(exe))
        assert out.stdout.splitlines() == known[name].splitlines()


@pytest.mark.parametrize("core, kb, reason", [("m55_hp", 512.0, "1024 KB"), ("m55_hp", 1024.0, None)])
def test_an_m55_with_another_dtcm_size_stops_the_write(tmp_path, monkeypatch, core, kb, reason):
    """The metadata is of another module, or wrong. tan does not touch a core that it cannot name."""
    monkeypatch.setattr(core_sizes, "from_sdk", lambda *_a: {"m55_he": 256.0, core: kb})
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch)
    if reason is None:
        assert out[0] == 0
        return
    assert out[0] == 1 and fake.log == ["look"] * 3 and _codes(out)[0] == STOPPED
    said = _message(out)
    for words in ("DTCMCR of the M55-HP is 0x00000059", reason, "says 512 KB", "`som.sku`"):
        assert words in said, said
    assert LEFT not in _codes(out) and _notes() == []


@pytest.mark.parametrize("repair", [False, True])
def test_j_link_halts_the_core_that_tan_holds(tmp_path, monkeypatch, repair):
    """Then nothing halts the one that the flash device names."""
    monkeypatch.setattr(flash_other_core.OtherCore, "_earlier_open", lambda _self: repair)
    fake = TwoCores(monkeypatch, dtcmcr="00000059")
    out = _he(tmp_path, monkeypatch)
    assert _other(out)["reason"] == "jlink-halts-this-core"
    if repair:
        assert out[0] == 0 and _other(out)["state"] == "not-held"
        said = _issue(out, NOT_HELD).message
        assert "nothing halted the M55-HE during the write" in said and "tan wrote all the same" in said
        return
    assert out[0] == 1 and "write" not in fake.log and _codes(out)[0] == STOPPED
    assert "and not the M55-HE, which the flash device names" in _message(out)
    assert not fake.halted and _notes() == []  # nothing was written, so it goes on
