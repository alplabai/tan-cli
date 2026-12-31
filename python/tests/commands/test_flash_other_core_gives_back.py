# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: a flash that writes nothing leaves the other M55 as it found it. tan lets a core go on that this
command has halted, and never one that was halted before it. Each test runs the whole command."""
from __future__ import annotations

import os
import signal
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from tan.commands import flash_cmd, flash_other_core, flash_stopped, other_core_notes, run_cmd
from tan.core.other_core_messages import FLASH_OR_RESET, NO_DEBUGGER
from tan.core.run import RunAction
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT
from tests.commands.test_flash_boot_list import DEVICE
from tests.commands.test_flash_interrupt import default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_other_core import (
    HALTED, LEFT, NEW_HE, TwoCores, _he, _notes, _other, _raw, _typed)
from tests.commands.test_flash_other_core_after import _next
from tests.commands.test_flash_sector_guard import _codes, _issue, _message
from tests.commands.test_run_command import _app
from tests.core.test_other_core import _Chip

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")


class _Ended(BaseException):
    """In place of the end by a signal."""


def _marks():
    return [(n.core, n.halted_before, n.reset_sent) for n in _notes()]


# ── how the core came to be halted ──────────────────────────────────────────


def _no_reset(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch)
    assert _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})[0] == 0
    return fake


def _raw_write(tmp_path, monkeypatch):
    (tmp_path / "raw").mkdir()
    fake, out = _raw(tmp_path / "raw", monkeypatch)
    assert out[0] == 0
    # That run knows the names of its probe, and the next one of this file has none for the same probe.
    [note] = _notes()
    other_core_notes.clear((note.serial, note.usb_path))
    other_core_notes.halted((None, None), note.core, before=note.halted_before)
    return TwoCores(monkeypatch, chip=fake.chip)


def _reset_not_seen(tmp_path, monkeypatch):
    fake = TwoCores(monkeypatch, pin_reset=HALTED)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and _other(out)["leftHalted"] == "reset-not-seen"
    return fake


def _by_a_debugger(tmp_path, monkeypatch):
    """The first flash says `halted-before-tan`, and leaves no note."""
    fake = TwoCores(monkeypatch, chip=_Chip(status=HALTED))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and _other(out)["leftHalted"] == "halted-before-tan"
    return fake


def _without_a_note(_tmp_path, monkeypatch):
    return TwoCores(monkeypatch, chip=_Chip(status=HALTED))


BY_TAN = [_no_reset, _raw_write, _reset_not_seen]
FOUND = [*BY_TAN, _by_a_debugger, _without_a_note]


# ── how the flash stops before its write ────────────────────────────────────


def _question(tmp_path, monkeypatch, _fake):
    return _typed(tmp_path, monkeypatch, "no\n")


def _question_without_a_terminal(tmp_path, monkeypatch, _fake):
    return _he(tmp_path, monkeypatch, (DEVICE, NEW_HE), more="")


def _halt_check(tmp_path, monkeypatch, fake):
    fake.after = lambda _n, _script, _board, text: text.replace("00130003", "01010001")
    return _he(tmp_path, monkeypatch)


def _last_check(tmp_path, monkeypatch, fake):
    """tan cannot save the record, right before the write."""
    monkeypatch.setattr("tan.commands.flash_sector_guard.SectorGuard._save", lambda *_a: (_ for _ in ()).throw(
        OSError("planted")))
    return _he(tmp_path, monkeypatch)


STOPS = [_question, _question_without_a_terminal, _halt_check, _last_check]


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("found", FOUND)
def test_a_core_that_was_halted_before_stays_halted(tmp_path, monkeypatch, found, stop):
    first = found(tmp_path, monkeypatch)
    before, fake = _marks(), _next(monkeypatch, first)
    assert first.halted and before == [("m55_hp", False, False)] * (found in BY_TAN)
    out = stop(tmp_path, monkeypatch, fake)
    assert out[0] == 1 and "hold" in fake.log and not {"write", "release"} & set(fake.log), _message(out)
    assert fake.halted and _marks() == before
    held = _other(out)
    assert (held["stayedHalted"], held["released"]) == (True, False)
    said = _issue(out, LEFT).message
    if found in BY_TAN:
        assert held["leftHalted"] == "halted-by-earlier-tan" and said == (
            "m55_hp: The M55-HP was already halted by an earlier tan, and this flash wrote nothing, so tan leaves "
            f"it halted. {FLASH_OR_RESET}")
    else:
        assert held["leftHalted"] == "halted-before-tan" and said.endswith(NO_DEBUGGER)


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("stale", [False, True])
def test_a_core_that_this_flash_has_halted_goes_on(tmp_path, monkeypatch, stop, stale):
    """`stale`: a note of an earlier tan, but the core runs: somebody has switched the board off and on."""
    fake = TwoCores(monkeypatch)
    if stale:
        other_core_notes.halted((None, None), "m55_hp")
        other_core_notes._own.clear()
    out = stop(tmp_path, monkeypatch, fake)
    assert out[0] == 1 and "hold" in fake.log and "write" not in fake.log, _message(out)
    assert not fake.halted and _notes() == [] and _other(out)["released"] is True and LEFT not in _codes(out)


@pytest.mark.parametrize("found", [None, *BY_TAN])
def test_a_flash_that_stops_at_the_chip_id_does_not_touch_the_core(tmp_path, monkeypatch, found):
    first = found(tmp_path, monkeypatch) if found else TwoCores(monkeypatch)
    before, at, fake = _marks(), first.halted, _next(monkeypatch, first)
    out = _he(tmp_path, monkeypatch, more=', atoc_unqueryable: true, expect_dpidr: "0x0BE12477"')
    assert out[0] == 1 and "0x0BE12477" in _message(out)
    assert not {"hold", "release", "write"} & set(fake.log)
    assert fake.halted is at and _marks() == before


@pytest.mark.parametrize("found", [None, _no_reset])
def test_a_dry_run_does_not_touch_the_core(tmp_path, monkeypatch, found):
    first = found(tmp_path, monkeypatch) if found else TwoCores(monkeypatch)
    before, at, fake = _marks(), first.halted, _next(monkeypatch, first)
    out = _he(tmp_path, monkeypatch, dry_run=True)
    assert out[0] == 0 and fake.log == [] and fake.halted is at and _marks() == before


def test_a_good_flash_with_its_reset_ends_it(tmp_path, monkeypatch):
    """The way out that the message names: tan lets the core go on, although an earlier command halted it."""
    fake = _next(monkeypatch, _no_reset(tmp_path, monkeypatch), pin_reset=HALTED | 0x02000000)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and "release" in fake.log and not fake.halted and _notes() == []


# ── a signal or an error before the write ───────────────────────────────────


def _at(fake, when, do):
    """`do()` once in the session `when`. `look`: the one before the write."""
    done = []

    def before(_n, _script, _board):
        if not done and fake.log[-1] == when and (when == "hold" or "hold" in fake.log):
            done.append(when)
            do()

    fake.before = before


def _tan_flash(tmp_path, monkeypatch, **kw):
    return flash_stopped.run(lambda: _he(tmp_path, monkeypatch, **kw))


def _tan_run(tmp_path, monkeypatch, json_mode=False, **kw):
    """`tan run --flash`, after its build."""
    real = flash_cmd._run

    def flash(**_options):
        with monkeypatch.context() as patch:
            patch.setattr(flash_cmd, "_run", real)
            return _he(tmp_path, monkeypatch, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(run_cmd, "_build", lambda **_kw: (0, {"schemaVersion": "1", "slices": [], "warnings": []}, []))
        patch.setattr(run_cmd, "decide_run_action", lambda *_a, **_k: RunAction.FLASH)
        patch.setattr(flash_cmd, "_run", flash)
        return run_cmd._run(build_root=str(tmp_path), sdk_root=None, sdk_root_for_stamp=None, board_yaml=None,
                            flash=True, core=None, json_mode=json_mode)


def _ends(monkeypatch, tmp_path, fake, when, name, command=_tan_flash, **options):
    """The whole command with a signal in the session `when`. tan must end by this signal."""
    number, killed = getattr(signal, name), []

    def kill(_pid, sent):
        killed.append(sent)
        raise _Ended

    monkeypatch.setattr(flash_stopped.os, "kill", kill)
    if when:
        _at(fake, when, lambda: signal.raise_signal(number))
    old = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        with pytest.raises(KeyboardInterrupt if name == "SIGINT" else _Ended):
            command(tmp_path, monkeypatch, probe_kwargs=options)
    finally:
        signal.signal(signal.SIGTERM, old)
    assert killed == [number] * (name != "SIGINT")


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("when", ["hold", "check", "look"])
def test_a_signal_before_the_write_gives_the_core_back(tmp_path, monkeypatch, capsys, name, when):
    fake = TwoCores(monkeypatch)
    _ends(monkeypatch, tmp_path, fake, when, name)
    assert "write" not in fake.log and not fake.halted and _notes() == []
    said = capsys.readouterr().err
    assert "tan wrote nothing since it halted the M55-HP. It lets that core go on, and then ends." in said
    assert "halted by tan" not in said and "before the write, so it wrote nothing to the board" in said


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("found", FOUND)
def test_a_signal_leaves_a_core_halted_that_was_halted_before(tmp_path, monkeypatch, capsys, name, found):
    first = found(tmp_path, monkeypatch)
    before, fake = _marks(), _next(monkeypatch, first)
    capsys.readouterr()
    _ends(monkeypatch, tmp_path, fake, "look", name)
    assert fake.log[-1] == "look" and not {"write", "release"} & set(fake.log)
    assert fake.halted and _marks() == before
    assert capsys.readouterr().err.rstrip("\n").endswith(
        "The M55-HP was halted before this flash, and tan did not let it go on. "
        + (FLASH_OR_RESET if found in BY_TAN else NO_DEBUGGER))


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("bad", [False, True])
def test_a_signal_after_the_start_of_the_write_frees_nothing(tmp_path, monkeypatch, capsys, name, bad):
    """In the session after a good write, or at the end of a failed one: during the sessions after that tan does not
    end. `bad`: the text must not advise a restart, either. The mark in the record of the write prevents the
    release, too, so it is off here."""
    facts = flash_other_core.OtherCore._facts
    monkeypatch.setattr(flash_other_core.OtherCore, "_facts", lambda self: replace(facts(self), reachable=True))
    fake = TwoCores(monkeypatch, stop_at=(lambda line: line.startswith("loadbin")) if bad else None)
    if bad:
        monkeypatch.setattr("tan.commands.flash_sector_guard.SectorGuard.settle", lambda *_a, **_k: (
            signal.raise_signal(getattr(signal, name))))
    _ends(monkeypatch, tmp_path, fake, None if bad else "after", name, no_reset=True)
    assert "write" in fake.log and "release" not in fake.log and fake.halted and len(_notes()) == 1
    assert flash_stopped._ends_by is None  # at once, not after the end of the entry
    said = capsys.readouterr().err
    assert "The M55-HP may still be halted by tan." in said and ("tan reset" in said) is not bad


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_a_second_signal_ends_tan_at_once(tmp_path, monkeypatch, capsys, name):
    """In the release that the first one started. Then the user hears that the core may be halted."""
    fake = TwoCores(monkeypatch)

    def before(_n, _script, _board):
        if fake.log[-1] in ("check", "release"):
            signal.raise_signal(getattr(signal, name))

    fake.before = before
    _ends(monkeypatch, tmp_path, fake, None, name)
    assert fake.log == ["look", "hold", "check", "look", "release"] and fake.halted and len(_notes()) == 1
    assert "The M55-HP may still be halted by tan." in capsys.readouterr().err


def test_a_ctrl_c_after_an_entry_of_another_kind(tmp_path, monkeypatch):
    """`flash_stopped` does not know what that one has written. For this board only this entry counts."""
    fake = TwoCores(monkeypatch)
    _at(fake, "look", lambda: signal.raise_signal(signal.SIGINT))
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: (flash_stopped.cannot_tell(), _he(tmp_path, monkeypatch)))
    assert "write" not in fake.log and not fake.halted and _notes() == []


def test_no_release_while_a_j_link_may_still_run(tmp_path, monkeypatch, capsys):
    """tan could not stop the J-Link that the signal has interrupted."""
    fake = TwoCores(monkeypatch)

    def press():
        monkeypatch.setattr("tan.commands.jlink_notes.still_run", lambda *_a: "a J-Link still runs")
        raise KeyboardInterrupt

    _at(fake, "look", press)
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    assert fake.log[-1] == "look" and fake.halted and len(_notes()) == 1
    assert "The M55-HP may still be halted by tan." in capsys.readouterr().err


def test_a_signal_during_a_write_that_wrote_nothing(tmp_path, monkeypatch):
    """tan waits for J-Link, which proves that it wrote nothing. SIGTERM must not leave the core halted then."""
    fake = TwoCores(monkeypatch)
    real = fake.board.run

    def run(script, **kw):
        """The core that writes does not halt, so J-Link ends the script there."""
        text, status = real(script, **kw)
        return (text.partition("J-Link>h\n")[0] + STOPPED_AT_HALT, 1) if "loadbin" in script else (text, status)

    fake.board.run = run
    _at(fake, "write", lambda: signal.raise_signal(signal.SIGTERM))
    out = _he(tmp_path, monkeypatch)
    assert out[1]["interrupted"] == "SIGTERM"
    assert out[1]["entries"][0]["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert fake.log[-2:] == ["look", "release"] and not fake.halted and _notes() == []


@pytest.mark.parametrize("when", ["look", "after"])
def test_sigquit_says_that_the_core_may_be_halted(tmp_path, monkeypatch, capsys, when):
    """`jlink_process` ends tan with 131 when it comes during a session (on Windows Ctrl-Break, with 149)."""
    fake = TwoCores(monkeypatch)

    def quit_():
        raise SystemExit(131)

    _at(fake, when, quit_)
    with pytest.raises(SystemExit) as end:
        _tan_flash(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    said = capsys.readouterr().err
    assert end.value.code == 131 and fake.halted is (when == "after") and len(_notes()) == (when == "after")
    assert said.count("The M55-HP may still be halted by tan.") == (when == "after")
    assert when == "after" or "tan was" not in said and "written" not in said  # as before: `jlink_process` says it


def test_a_failed_write_without_its_block_is_not_called_nothing_written(tmp_path, monkeypatch):
    fake, real = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin")), flash_other_core.OtherCore._end

    def end(self):
        assert self._jlink().pop("haltBeforeWrite")["written"] != "nothing"
        real(self)

    monkeypatch.setattr(flash_other_core.OtherCore, "_end", end)
    out = _tan_flash(tmp_path, monkeypatch)
    assert out[0] == 1 and "write" in fake.log and "release" not in fake.log and fake.halted
    assert _other(out)["leftHalted"] == "write-not-good"


# ── `tan run --flash` ───────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("when", ["look", "after"])
def test_a_signal_ends_tan_run_as_it_ends_tan_flash(tmp_path, monkeypatch, capsys, name, when):
    fake = TwoCores(monkeypatch)
    _ends(monkeypatch, tmp_path, fake, when, name, _tan_run, no_reset=True)
    written, said = when == "after", capsys.readouterr().err
    assert ("write" in fake.log, fake.halted, len(_notes())) == (written, written, written)
    assert ("The M55-HP may still be halted by tan." in said) is written
    assert ("It lets that core go on, and then ends." in said) is not written


@pytest.mark.parametrize("name", [None, "SIGINT", "SIGTERM"])
def test_a_signal_during_the_write_of_tan_run(tmp_path, monkeypatch, name):
    """tan waits for J-Link. The result is that of `tan flash`, with the text of the build before it."""
    outs = []
    for number, command in enumerate((_tan_flash, _tan_run)):
        folder, fake = tmp_path / str(number), TwoCores(monkeypatch)
        folder.mkdir()
        if name:
            _at(fake, "write", lambda: signal.raise_signal(getattr(signal, name)))
        with monkeypatch.context() as patch:
            old = signal.signal(signal.SIGTERM, signal.SIG_DFL)
            try:
                outs.append(command(folder, patch)[:4])
            finally:
                signal.signal(signal.SIGTERM, old)
        assert "write" in fake.log
    flashed, ran = outs
    assert ran[0] == flashed[0] and set(ran[1]) == set(flashed[1])
    assert ran[1].get("interrupted") == flashed[1].get("interrupted") == ("SIGTERM" if name == "SIGTERM" else None)
    assert [i.code for i in ran[2]] == [i.code for i in flashed[2]] and len(ran[3]) >= len(flashed[3])


@pytest.mark.parametrize("form", ["text", "json"])
def test_tan_run_keeps_its_exit_code_after_a_signal(monkeypatch, form):
    """`tan flash` has 128 + signal in text mode, `tan run` has not."""
    monkeypatch.setattr(run_cmd, "_run", lambda **_kw: (1, {"interrupted": "SIGTERM"}, [], ["the end"]))
    out = CliRunner().invoke(_app(), ["run", "--flash", "--format", form])
    assert out.exit_code == 1 and ("the end" if form == "text" else '"interrupted":"SIGTERM"') in out.output
