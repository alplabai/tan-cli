# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: `tan flash`, `--raw` and `--ram` switch off the watchdog of the old program in the
session that writes, and write nothing when that fails. The commands run against a simulated J-Link."""
from __future__ import annotations

import os
import re

import pytest

from tan.commands import flash_stopped, flash_watchdog
from tan.core.watchdog import Watchdog
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED
from tests.commands.test_flash_interrupt import _press, default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_ram import CLEAN_LOAD
from tests.commands import test_flash_ram_no_bus_read as no_bus_read
from tests.commands.test_flash_ram_no_bus_read import ScriptedJlink, _go
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, ARGS, ATOC, ATOC_AT, SPAN, JLink, _codes, _expected, _flash, _issue, _jlink, _message,
    _records,
)
from tests.commands.test_flash_write_guard import _two_slices
from tests.core.test_watchdog import AFTER, GATES, STOP, recorded

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CTRL, LOAD = 0x40100008, 0x40100000
HE_ARGS = ARGS.replace("PART_PROFILE", "AE822FA0E5597LS0_M55_HE")
REFUSED = (
    "tan could not switch off the watchdog of the old program, which can restart the chip during the "
    "write (J-Link: ERROR: Verify failed), so ")
POWER = "Switch the power of the board off and on, then run the same command again."
STAYS_OFF = "The watchdog of the program on the board stays off until the next restart."
RESTART = " To restart the board, run `tan reset`."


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
        "wasRunning": True, "switchedOff": True,
        "nmiPending": None,  # the simulated J-Link does not answer that read
        "afterWrite": {"load": "0xF15A3C2D", "value": "0xF15A3C2D", "ctrl": "0x00000000"}}
    plan = [line.replace("tan-sectors/", "/t/") for line in out[1]["entries"][0]["plan"]["jlinkScript"]]
    assert [ln for ln in plan if ln in lines] == [ln for ln in lines if ln in plan]
    assert {*STOP, *GATES, *AFTER} <= set(plan)
    assert "flash.watchdog-off" not in _codes(out)  # the board was reset


def test_a_dry_run_shows_the_lines(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    out = _he(tmp_path, monkeypatch, dry_run=True)
    script = out[1]["entries"][0]["plan"]["jlinkScript"]
    first = next(n for n, line in enumerate(script) if line.startswith("loadbin"))
    gates = [line.replace("/t/", "tan-sectors/") for line in GATES]
    assert script[first - len(GATES) : first] == gates and set(STOP) < set(script)
    assert fake.kinds == []


@pytest.mark.parametrize("readback", [False, True])
def test_after_no_reset_the_user_hears_that_it_stays_off(tmp_path, monkeypatch, readback):
    JLink(monkeypatch)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True, "readback": readback})
    assert out[0] == 0, _message(out)
    compared = _jlink(out)["verification"] == "readback-verified"
    assert _issue(out, "flash.watchdog-off").message == f"m55_hp: {STAYS_OFF}" + RESTART * compared


@pytest.mark.parametrize("ctrl", [0, 1])
def test_only_a_watchdog_that_was_running_is_told(tmp_path, monkeypatch, ctrl):
    fake = JLink(monkeypatch)
    fake.board.poke(CTRL, bytes([ctrl, 0, 0, 0]))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 0 and _jlink(out)["watchdog"]["wasRunning"] is bool(ctrl)
    assert _codes(out).count("flash.watchdog-off") == ctrl


@pytest.mark.parametrize("stuck, more", [
    (LOAD, flash_watchdog.core.LEFT_OFF), (CTRL, flash_watchdog.core.MAY_BE_OFF)])
def test_ctrl_c_after_a_stop_at_a_gate(tmp_path, monkeypatch, capsys, stuck, more):
    """When LOAD keeps its value, the check of CTRL was good. Ctrl-C comes when tan has judged the
    session."""
    real = flash_stopped.judged

    def judged(*args):
        real(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(flash_stopped, "judged", judged)
    fake = JLink(monkeypatch, board=Board([stuck]))
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    said = capsys.readouterr().err.rstrip("\n")
    assert fake.kinds == ["read", "write"]
    assert "wrote nothing to the board" in said and said.endswith(more)


@pytest.mark.parametrize("bad, states", [(1, ["failed", "skipped"]), (2, ["ok", "failed"])])
def test_no_restart_is_advised_in_a_run_with_an_incomplete_entry(tmp_path, monkeypatch, bad, states):
    """J-Link crashes at the first `loadbin` of write session `bad`. The good entry before it would
    advise `tan reset`, because its watchdog stays off."""
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, stop_at=lambda line: (
        line.startswith("loadbin") and fake.kinds.count("write") == bad))
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True, "readback": True})
    assert out[0] == 1 and fake.kinds.count("write") == bad
    assert [e["status"] for e in out[1]["entries"]] == states
    texts = [*(e["message"] for e in out[1]["entries"]), *(i.message for i in out[2]), *out[3]]
    assert sum(STAYS_OFF in text for text in texts) >= bad - 1
    assert not [t for t in texts if RESTART in t or POWER in t or "needs it, run `tan reset`" in t]


@pytest.mark.parametrize("when, reset, more", [
    ("old-8057C000", True, ""), ("now-8057C000", True, ""), ("now-8057C000", False, f" {STAYS_OFF}")])
def test_ctrl_c_outside_the_write(tmp_path, monkeypatch, capsys, when, reset, more):
    press = _press(1, when)
    JLink(monkeypatch, before=lambda n, s, b: "loadbin" not in s and press(n, s, b))
    options = {} if reset else {"no_reset": True, "readback": True}
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch, probe_kwargs=options))
    said = capsys.readouterr().err
    assert "tan was stopped" in said and said.count("watchdog") == bool(more)
    assert said.rstrip("\n").endswith(more)


def test_ctrl_c_after_a_write_session_that_wrote_nothing(tmp_path, monkeypatch, capsys):
    """The old data changed, and Ctrl-C came during the second read."""
    press = _press(1, "")

    def before(n, script, board):
        if n == 1:
            board.poke(0x80017000, bytes([n]))
        if n == 2:
            press(n, script, board)

    fake = JLink(monkeypatch, before=before)
    with pytest.raises(KeyboardInterrupt):
        flash_stopped.run(lambda: _he(tmp_path, monkeypatch))
    assert fake.kinds == ["read", "write", "read"]
    said = capsys.readouterr().err.rstrip("\n")
    assert "wrote nothing to the board" in said  # the session ended before the gates
    assert said.endswith(flash_watchdog.core.MAY_BE_OFF)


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
    assert " The watchdog of the old program may be off until the next restart." in _message(out)
    assert "tan reset" not in _message(out) and "wrote nothing" not in _message(out)
    assert _jlink(out)["watchdog"]["switchedOff"] is True


@pytest.mark.parametrize("equal", [True, False])
def test_a_reset_during_the_write_is_a_failed_write(tmp_path, monkeypatch, equal):
    def after(_n, script, board, text):
        if "loadbin" in script:
            if not equal:
                board.poke(APP_AT, bytes([APP[0] ^ 1]))
            head, line, rest = text.rpartition("40100000 = F15A3C2D")
            assert line
            return f"{head}40100000 = FFFFFFFF{rest}"
        return None

    fake = JLink(monkeypatch, after=after)
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "compare", *([] if equal else ["halted compare"])]
    assert "the core was reset while J-Link wrote" in _jlink(out)["haltBeforeWrite"]["reason"]
    head, said, seen = _message(out).partition(
        "The core was reset while J-Link wrote: after the write, LOAD = 0xFFFFFFFF, VALUE = 0xF15A3C2D "
        "and CTRL = 0x00000000 in the registers of the watchdog. The write failed")
    assert said and head == "alif_mram_jlink[m55_hp]: "
    if equal:
        assert "it holds all the new data" in seen and "no second flash is needed" in seen
        assert "run the same command again" not in seen
    else:
        assert seen.startswith(" and tan read other data at 0x") and "Keep the board switched on" in seen


# ── --raw ───────────────────────────────────────────────────────────────────

_OFF = recorded("off")
#: The recorded lines, from the first `w4` to the last gate.
OFF = _OFF[_OFF.index("J-Link>w4 "):_OFF.index("J-Link>exit")]


def _raw(tmp_path, monkeypatch, write_out, rc=0, **options):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    text = manifest.read_text(encoding="utf-8").replace("PART}", "PART_HE}")
    manifest.write_text(text, encoding="utf-8")
    jl = raw.FakeJlink(monkeypatch, write_out=write_out, write_rc=rc)
    code, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths), **options)
    entry = data["entries"][0]
    entry["issues"] = [i.message for i in issues if i.code == "flash.watchdog-off"]
    return jl, code, entry


def test_a_raw_write_switches_it_off_first(tmp_path, monkeypatch):
    jl, rc, entry = _raw(tmp_path, monkeypatch, HALTED + OFF + LOADED + DONE)
    assert rc == 0, entry["message"]
    lines = _short(jl.scripts[-1])
    first = next(n for n, line in enumerate(lines) if line.startswith("loadbin"))
    assert lines[first - len(STOP) - len(GATES) : first] == [*STOP, *GATES]
    assert lines[-3:] == [*AFTER, "exit"] and jl.kinds() == ["write"]
    assert entry["jlink"]["watchdog"]["state"] == "off"
    assert entry["issues"] == [f"m55_he: {STAYS_OFF}"]  # no read-back, so no advice to restart


@pytest.mark.parametrize("ctrl", [0, 1])
def test_after_a_raw_write_only_a_watchdog_that_was_running_is_told(tmp_path, monkeypatch, ctrl):
    first = f"J-Link>{STOP[0]}\n40100008 = 0000000{ctrl} \n"
    _jl, rc, entry = _raw(tmp_path, monkeypatch, HALTED + first + OFF + LOADED + DONE)
    assert rc == 0, entry["message"]
    assert entry["jlink"]["watchdog"]["wasRunning"] is bool(ctrl)
    assert entry["issues"] == [f"m55_he: {STAYS_OFF}"] * ctrl


def test_a_dry_run_of_a_raw_write_shows_the_lines(tmp_path, monkeypatch):
    jl, rc, entry = _raw(tmp_path, monkeypatch, "", dry_run=True)
    script = entry["plan"]["jlinkScript"]
    first = next(n for n, line in enumerate(script) if line.startswith("loadbin"))
    assert rc == 0 and jl.kinds() == [] and entry["issues"] == []
    assert script[first - len(STOP) - len(GATES) : first] == [
        *STOP, *(line.replace("/t/", "tan-sectors/") for line in GATES)]


def test_a_raw_write_stops_at_the_gate(tmp_path, monkeypatch):
    stop = recorded("ctrl-set")
    jl, rc, entry = _raw(tmp_path, monkeypatch, HALTED + stop[stop.index("J-Link>w4 "):], 1)
    assert rc == 1 and jl.kinds() == ["write"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert REFUSED in entry["message"] and entry["message"].endswith(POWER)


# ── --ram ───────────────────────────────────────────────────────────────────

#: The first line that changes the core for the new program.
TAKEOVER = "J-Link>exec SetRestartOnClose = 0\n"


def test_a_ram_load_switches_it_off_first(tmp_path, monkeypatch):
    assert CLEAN_LOAD.count(TAKEOVER) == 1
    out = CLEAN_LOAD.replace(TAKEOVER, OFF + TAKEOVER)
    jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch, load_out=out)
    assert rc == 0, entry["message"]
    (script,) = [s for s in jl.scripts if "loadbin" in s]
    lines = _short(script)
    halt, take = lines.index("halt") + 2, lines.index("exec SetRestartOnClose = 0")
    assert lines[halt : halt + len(STOP)] == STOP and lines[take - len(GATES) : take] == GATES
    start = next(n for n, line in enumerate(lines) if line.startswith("setpc"))
    assert lines[start - 2 : start] == [AFTER[0], "w4 0x40100000 0xFFFFFFFF"]
    assert entry["ram"]["watchdog"]["state"] == "off"


class _StopsAtTheGate(ScriptedJlink):
    def _spawn(self, argv, script, *args, **kw):
        out = super()._spawn(argv, script, *args, **kw)
        if self.kind(script) == "load":
            # The recording locks the registers on purpose; tan's line has the value that unlocks.
            stop = recorded("ctrl-set").replace("w4 0x40100C00 0x1\n", f"{STOP[1]}\n")
            out.stdout = out.stdout.partition(TAKEOVER)[0] + stop[stop.index("J-Link>w4 "):]
            out.returncode = 1
        return out


def test_a_ram_load_stops_at_the_gate_and_is_not_repeated(tmp_path, monkeypatch):
    monkeypatch.setattr(no_bus_read, "ScriptedJlink", _StopsAtTheGate)
    jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch)
    kinds = [jl.kind(s) for s in jl.scripts]
    assert rc == 1 and kinds[-2:] == ["load", "release"]
    assert kinds.count("load") == kinds.count("release") == 1
    assert entry["message"] == (
        f"ram_run[m55_he]: {REFUSED}nothing was loaded, and the old program was not changed. The "
        f"watchdog of the old program may be off until the next restart. {POWER}")
    last = jl.scripts[-1].splitlines()  # tan lets the old program run again
    assert last[last.index("connect"):] == ["connect", "go", "mem32 0xE000EDF0, 0x1", "exit"]
    assert "loaded" not in entry["ram"] and entry["ram"]["watchdog"]["state"] == "refused"


def test_a_ram_load_without_the_answers_of_the_gates_fails(tmp_path, monkeypatch):
    _jl, rc, entry, _issues, _data = _go(tmp_path, monkeypatch)
    assert rc == 1 and "did not show before the write that the watchdog was off" in entry["message"]
