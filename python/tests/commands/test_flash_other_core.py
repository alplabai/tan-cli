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
from tan.core.ap_access import script as build
from tan.core.ram_run import HP_AP_ADDR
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


class TwoCores(JLink):
    """`JLink` with the debug ports. The write session halts the M55-HE. A reset starts both cores."""

    def __init__(self, monkeypatch, *, chip=None, pin_reset=True, **kw):
        kw.setdefault("board", _board(*NOW))
        super().__init__(monkeypatch, **kw)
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
            self.chip.status[HP.address] = RUNS | RESET
        out.stdout = out.stdout.replace(
            "J-Link>mem32 0xE001E014, 0x1\n", "J-Link>mem32 0xE001E014, 0x1\nE001E014 = 00000049 \n")
        return _with_id(out)

    def _note(self, name):
        self.log.append(name)
        self.at.append((name, self.chip.status[HP.address]))

    @property
    def halted(self):
        return bool(self.chip.status[HP.address] & 0x20000)


def _args(then, app, more=", atoc_unqueryable: true"):
    return (f'{{jlink_flash_device: AE822FA0E5597LS0_M55_HE, slot0_load_address: "0x{app.address:x}", '
            f'atoc: pkg.bin, atoc_address: "0x{REGION.end - len(package(*then)[0]):x}", '
            f"confirm: true{more}}}")


def _he(tmp_path, monkeypatch, then=(DEVICE, NEW_HE, M55_HP), app=NEW_HE, more=", atoc_unqueryable: true", **kw):
    """Flash the program of the M55-HE, so that the M55-HP is the other core."""
    options = {**kw.pop("probe_kwargs", {})}
    return _run(tmp_path, monkeypatch, then, app=app, flash_args=_args(then, app, more),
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
    assert names.count('"other core check"') == 2 and names.count('"other core halt"') == 1


def test_no_session_before_the_write_is_new_but_these(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    _he(tmp_path, monkeypatch)
    assert fake.log.count("write") == 1 and fake.log[fake.log.index("write") - 1] == "look"
    assert fake.log.count("hold") == 1


def test_a_write_without_a_reset_lets_the_core_go_on(tmp_path, monkeypatch):
    """The program of the M55-HP lies in another sector."""
    monkeypatch.setattr(core_sizes, "from_sdk", lambda *_a: {"m55_he": 256.0, "m55_hp": 1024.0})
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0, _message(out)
    assert fake.log[-2:] == ["look", "release"] and not fake.halted
    assert _other(out)["released"] is True and LEFT not in _codes(out) and _notes() == []


@pytest.mark.parametrize("status, left", [(RUNS, False), (RUNS | RESET, True)])
def test_no_release_is_written_to_a_core_that_is_not_held(tmp_path, monkeypatch, status, left):
    """The look before the release finds another state than tan left there."""
    monkeypatch.setattr(core_sizes, "from_sdk", lambda *_a: {"m55_he": 256.0, "m55_hp": 1024.0})
    fake = TwoCores(monkeypatch)

    def before(name, _script, _board):
        if name == "look" and "write" in fake.log:
            fake.chip.status[HP.address] = status

    fake.before = before
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and fake.log[-1] == "look" and "release" not in fake.log
    assert (LEFT in _codes(out)) is left


def test_no_later_entry_starts_when_the_core_does_not_halt(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = TwoCores(monkeypatch)
    fake.chip.halts = False
    out = _he(tmp_path, monkeypatch)
    assert [entry["status"] for entry in out[1]["entries"]] == ["failed", "skipped"]
    assert fake.log.count("hold") == 3 and "write" not in fake.log


def test_without_a_proof_of_the_halted_core_tan_does_not_release(tmp_path, monkeypatch):
    """Then nobody has looked where the program of the other core lies."""
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and fake.halted and "release" not in fake.log
    assert _other(out)["leftHalted"] == "program-place-not-known"


def test_a_program_in_the_written_sectors_stays_halted_without_a_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(flash_other_core.OtherCore, "_runs_from_write", lambda *_a: True)
    fake = TwoCores(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and fake.halted and "release" not in fake.log
    assert _other(out)["stayedHalted"] is True and _other(out)["released"] is False
    assert _issue(out, LEFT).message == (
        "m55_hp: The M55-HP stays halted, because its program lies in the flash memory that this write "
        "changed. `tan reset` starts it again.")
    assert len(_notes()) == 1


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
        "m55_hp: The M55-HP was halted before tan came, so tan leaves it halted.")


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


@pytest.mark.parametrize("typed", ["yes\n", "no\n"])
def test_the_core_runs_while_the_user_types(tmp_path, monkeypatch, typed):
    fake, seen = TwoCores(monkeypatch), []
    real = flash_options.read_line

    def read_line(seconds):
        seen.append(fake.halted)
        return real(seconds)

    monkeypatch.setattr(flash_options, "read_line", read_line)
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    given = OldDataAnswer(may_ask=True, terminal=True)
    out = _he(tmp_path, monkeypatch, (DEVICE, NEW_HE), more="", probe_kwargs={"old_data": given})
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
    assert fake.log == ["look", "hold", "check", "look"]  # no session after the signal
    said = capsys.readouterr().err.rstrip("\n")
    assert said.endswith("The M55-HP may still be halted by tan. `tan reset` starts it again.")
    assert len(_notes()) == 1


def test_a_note_is_there_before_the_hold(tmp_path, monkeypatch):
    fake, seen = TwoCores(monkeypatch), []
    fake.before = lambda name, *_a: name == "hold" and seen.append(len(_notes()))
    _he(tmp_path, monkeypatch)
    assert seen == [1]


# ── `--raw` ─────────────────────────────────────────────────────────────────


class RawTwoCores(raw.FakeJlink):
    def __init__(self, monkeypatch, **kw):
        super().__init__(monkeypatch, **kw)
        self.chip, self.log, self.sent = _Chip(status=RUNS), [], []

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
            return _with_id(super()._spawn(argv, script, *args, **kw))
        return super()._spawn(argv, script, *args, **kw)


def _raw(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(flash_other_core, "port_of", lambda _ctx, _device: HP)
    data, paths = raw._setup(tmp_path, monkeypatch)
    fake = RawTwoCores(monkeypatch, **kw)
    fake.blobs = data
    return fake, raw._run(tmp_path, raw._specs(paths))


def test_raw_holds_the_core_and_leaves_it_halted(tmp_path, monkeypatch):
    fake, out = _raw(tmp_path, monkeypatch)
    assert out[0] == 0, out[1]
    assert fake.log == GOOD and fake.chip.status[HP.address] & 0x20000
    said = _issue(out, LEFT).message
    assert "tan does not know whether its program lies in the flash memory" in said
    assert said.endswith("`tan reset` starts it again.")


def test_a_failed_raw_write_leaves_it_halted(tmp_path, monkeypatch):
    fake, out = _raw(tmp_path, monkeypatch, write_rc=1)
    assert out[0] == 1 and "release" not in fake.log and fake.chip.status[HP.address] & 0x20000
    assert "do not reset it" in _issue(out, LEFT).message
    assert len(fake.sent) > 2  # with the read-back after the failed write
    _names_its_core(fake.sent, "PART")


# ── what the rest needs ─────────────────────────────────────────────────────


def test_only_the_ensemble_e8_has_proven_ports(tmp_path, monkeypatch):
    ctx = type("Ctx", (), {"sdk_root": str(tmp_path), "sku": "S", "silicon": None})()
    device = "AE822FA0E5597LS0_M55_HE"
    monkeypatch.setattr(flash_sector_guard, "size_measured", lambda _ctx: False)
    assert flash_other_core.port_of(ctx, device) is None
    monkeypatch.setattr(flash_sector_guard, "size_measured", lambda _ctx: True)
    assert flash_other_core.port_of(ctx, device) == HP
    assert flash_other_core.port_of(ctx, "AE822FA0E5597LS0_M55_HP").core == "m55_he"
    assert flash_other_core.port_of(ctx, "PART_PROFILE") is None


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


def test_a_reset_that_nobody_saw_keeps_the_note_quiet(tmp_path, capsys):
    other_core_notes.halted(PROBE, "m55_hp")
    other_core_notes.say(PROBE)
    assert capsys.readouterr().err == ""  # the run that made it tells its user itself
    other_core_notes._own.clear()
    other_core_notes.say(PROBE)
    assert "An earlier tan halted the M55-HP" in capsys.readouterr().err
    other_core_notes.say(("999000002", None))
    assert capsys.readouterr().err == ""
    other_core_notes.reset_sent(PROBE, False)
    other_core_notes.say(PROBE)
    assert capsys.readouterr().err == "" and len(_notes()) == 1
    other_core_notes.reset_sent(PROBE, True)
    assert _notes() == []


def test_a_damaged_note_is_no_note():
    other_core_notes.halted(PROBE, "m55_hp")
    (note,) = _notes()
    for text in ("", "{", "[]", json.dumps({"serial": "1"})):
        note.path.write_text(text, encoding="ascii")
        assert _notes() == []
