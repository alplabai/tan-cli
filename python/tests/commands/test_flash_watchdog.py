# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: `tan flash`, `--raw` and `--ram` switch off the watchdog of the old program in the
session that writes, and write nothing when that fails. The commands run against a simulated J-Link."""
from __future__ import annotations

import os
import re

import pytest

from tan.commands import flash_watchdog
from tan.core.watchdog import Watchdog
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED
from tests.commands.test_flash_ram import CLEAN_LOAD
from tests.commands import test_flash_ram_no_bus_read as no_bus_read
from tests.commands.test_flash_ram_no_bus_read import ScriptedJlink, _go
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, ARGS, ATOC, ATOC_AT, SPAN, JLink, _expected, _flash, _jlink, _message, _records,
)
from tests.core.test_watchdog import AFTER, GATES, STOP, recorded

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CTRL, LOAD = 0x40100008, 0x40100000
HE_ARGS = ARGS.replace("PART_PROFILE", "AE822FA0E5597LS0_M55_HE")
REFUSED = (
    "tan could not switch off the watchdog of the old program, which can restart the chip during the "
    "write (J-Link: ERROR: Verify failed), so ")
POWER = "Switch the power of the board off and on, then run the same command again."


@pytest.fixture(autouse=True)
def _metadata(monkeypatch):
    monkeypatch.setattr(
        flash_watchdog, "of_core",
        lambda _ctx, core: Watchdog(core, LOAD) if core == "m55_he" else None)


def _he(tmp_path, monkeypatch, **kw):
    return _flash(tmp_path, monkeypatch, flash_args=HE_ARGS, **kw)


def _short(script):
    return [re.sub(r"\S*tan-(?:sectors|ram)-\w+/", "/t/", line) for line in script.splitlines()]


# ── Flow D ──────────────────────────────────────────────────────────────────


def test_a_flow_d_write_switches_it_off_first(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    before = fake.board.read(*SPAN)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0, _message(out)
    assert fake.board.read(*SPAN) == _expected(before, (APP_AT, APP), (ATOC_AT, ATOC))
    assert fake.kinds == ["read", "write", "boot", "compare"]  # the same starts as before
    assert not any("w4 " in s or "0x4010" in s for s in (fake.scripts[0], *fake.scripts[2:]))
    lines = _short(fake.scripts[1])
    halt, load = lines.index("mem32 0xE000EDF0, 0x1") + 1, next(
        n for n, line in enumerate(lines) if line.startswith("loadbin"))
    assert lines[halt : halt + len(STOP)] == STOP and lines[load - len(GATES) : load] == GATES
    assert lines[-6:] == [*AFTER, "RSetType 2", "r", "g", "exit"]
    assert _jlink(out)["watchdog"] == {
        "state": "off", "core": "m55_he", "type": "arm-cmsdk-apb", "base": "0x40100000",
        "switchedOff": True, "afterWrite": {"load": "0xF15A3C2D", "ctrl": "0x00000000"}}


def test_the_read_back_in_the_write_session_still_works(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"readback": True})
    assert out[0] == 0, _message(out)
    assert fake.kinds == ["read", "write", "boot", "compare"]
    assert _jlink(out)["watchdog"]["state"] == "off"


def test_an_unknown_watchdog_changes_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and "w4 " not in fake.scripts[1]
    assert _jlink(out)["watchdog"] == {"state": "not-known", "core": None}


@pytest.mark.parametrize("stuck", [CTRL, LOAD])
def test_a_register_that_does_not_change_stops_the_flash(tmp_path, monkeypatch, stuck):
    fake = JLink(monkeypatch, board=Board([stuck]))
    before = fake.board.read(*SPAN)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.board.read(*SPAN) == before
    assert fake.kinds == ["read", "write"]  # no second write session and no read-back
    assert _message(out) == (
        f"alif_mram_jlink[m55_hp]: {REFUSED}tan wrote nothing for this entry. {POWER}")
    assert _jlink(out)["watchdog"]["state"] == "refused"
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"
    assert [r.state for r in _records()] == ["done"]


@pytest.mark.parametrize("line", [*STOP, *GATES[:3], AFTER[0]])
def test_a_crash_at_a_line_of_the_watchdog_is_never_a_second_write(tmp_path, monkeypatch, line):
    wanted = line.replace("/t/", "")
    fake = JLink(monkeypatch, stop_at=lambda sent: re.sub(r" \S*/", " ", sent) == wanted)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds.count("write") == 1
    assert _jlink(out)["watchdog"]["state"] != "refused" and POWER not in _message(out)


def _changes(*sessions):
    """A program changes the old data before these sessions."""
    def before(n, _script, board):
        if n in sessions:
            board.poke(0x80017000, bytes([n]))
    return before


def test_the_second_round_after_changed_data_switches_it_off_again(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, before=_changes(1))
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0, _message(out)
    assert fake.kinds == ["read", "write", "read", "write", "boot", "compare"]
    assert all(STOP[1] in s for s in fake.scripts if "loadbin" in s)


def test_old_data_that_changes_twice_does_not_promise_that_nothing_was_written(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, before=_changes(1, 3))
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds.count("write") == 2
    assert flash_watchdog.core.LEFT_OFF not in _message(out)
    assert _jlink(out)["watchdog"]["switchedOff"] is True


def test_a_reset_during_the_write_is_a_failed_write(tmp_path, monkeypatch):
    def after(_n, script, _board, text):
        if "loadbin" in script:
            head, line, rest = text.rpartition("40100000 = F15A3C2D")
            assert line
            return f"{head}40100000 = FFFFFFFF{rest}"
        return None

    fake = JLink(monkeypatch, after=after)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "compare"]
    assert "the core was reset while J-Link wrote" in _jlink(out)["haltBeforeWrite"]["reason"]


# ── --raw ───────────────────────────────────────────────────────────────────

_OFF = recorded("off")
#: The recorded lines, from the first `w4` to the last gate.
OFF = _OFF[_OFF.index("J-Link>w4 "):_OFF.index("J-Link>exit")]


def _raw(tmp_path, monkeypatch, write_out, rc=0):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    text = manifest.read_text(encoding="utf-8").replace("PART}", "PART_HE}")
    manifest.write_text(text, encoding="utf-8")
    jl = raw.FakeJlink(monkeypatch, write_out=write_out, write_rc=rc)
    code, data, _issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    return jl, code, data["entries"][0]


def test_a_raw_write_switches_it_off_first(tmp_path, monkeypatch):
    jl, rc, entry = _raw(tmp_path, monkeypatch, HALTED + OFF + LOADED + DONE)
    assert rc == 0, entry["message"]
    lines = _short(jl.scripts[-1])
    first = next(n for n, line in enumerate(lines) if line.startswith("loadbin"))
    assert lines[first - len(STOP) - len(GATES) : first] == [*STOP, *GATES]
    assert lines[-3:] == [*AFTER, "exit"] and jl.kinds() == ["write"]
    assert entry["jlink"]["watchdog"]["state"] == "off"


def test_a_raw_write_stops_at_the_gate(tmp_path, monkeypatch):
    stop = recorded("ctrl-set")
    jl, rc, entry = _raw(tmp_path, monkeypatch, HALTED + stop[stop.index("J-Link>w4 "):], 1)
    assert rc == 1 and jl.kinds() == ["write"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert REFUSED in entry["message"] and entry["message"].endswith(POWER)


# ── --ram ───────────────────────────────────────────────────────────────────


def test_a_ram_load_switches_it_off_first(tmp_path, monkeypatch):
    out = CLEAN_LOAD.replace("J-Link>loadbin ", f"{OFF}J-Link>loadbin ", 1)
    jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch, load_out=out)
    assert rc == 0, entry["message"]
    (script,) = [s for s in jl.scripts if "loadbin" in s]
    lines = _short(script)
    halt, load = lines.index("halt") + 2, next(
        n for n, line in enumerate(lines) if line.startswith("loadbin"))
    assert lines[halt : halt + len(STOP)] == STOP and lines[load - len(GATES) : load] == GATES
    assert entry["ram"]["watchdog"]["state"] == "off"


class _StopsAtTheGate(ScriptedJlink):
    def _spawn(self, argv, script, *args, **kw):
        out = super()._spawn(argv, script, *args, **kw)
        if self.kind(script) == "load":
            stop = recorded("ctrl-set")
            out.stdout = out.stdout.partition("J-Link>loadbin ")[0] + stop[stop.index("J-Link>w4 "):]
            out.returncode = 1
        return out


def test_a_ram_load_stops_at_the_gate_and_is_not_repeated(tmp_path, monkeypatch):
    monkeypatch.setattr(no_bus_read, "ScriptedJlink", _StopsAtTheGate)
    jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch)
    assert rc == 1 and sum("loadbin" in s for s in jl.scripts) == 1
    assert entry["message"] == (
        f"ram_run[m55_he]: {REFUSED}nothing was loaded, and the previous firmware was halted. {POWER}")
    assert "loaded" not in entry["ram"] and entry["ram"]["watchdog"]["state"] == "refused"


def test_a_ram_load_without_the_answers_of_the_gates_fails(tmp_path, monkeypatch):
    _jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch)
    assert rc == 1 and "did not show before the write that the watchdog was off" in entry["message"]
