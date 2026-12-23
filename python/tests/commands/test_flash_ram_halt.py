# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1743: one failed halt does not fail `tan flash --ram`, and nothing is loaded before a
proven one. No hardware: `ScriptedJlink` answers. The failed halts are recorded with J-Link V9.74
and V10.16 (`jlink_halt_failed_m55_*.txt`)."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tan.commands import jlink_runner
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, DONE, HALT_OUT, RELEASE_OUT, _codes, _connect_banner, _run, _setup,
)
from tests.commands.test_flash_ram_session_retry import PRE_CRASH, ScriptedJlink, _kinds
from tests.core.ram_start_transcripts import HALTED, RUNNING, dhcsr

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PROBE = "S/N: 600000000\n"
KEEP = "J-Link>exec SetRestartOnClose = 0\n"
BEFORE = ["preflight", "check"]
FAILED = ("ram_run[m55_he]: nothing was loaded, because the core did not halt in 3 tries, which "
          "happens when its program crashes and restarts all the time. Run `tan reset`, and run "
          "the same command again right after it.")
STILL = " The program on the board may still be halted, and `tan reset` starts it again."


def _recorded(version):
    """The recorded failed halt as the halt check's script shows it: the recording used the short
    `h`, and only V9.74 comes to the line that keeps a core halted."""
    out = (FIXTURES / f"jlink_halt_failed_m55_{version}.txt").read_text(encoding="utf-8")
    out = out.replace("J-Link>mem32 0xE000EDF0 1\nE000EDF0 = 00110001 \n", "", 1)
    out = out.replace("J-Link>h\n", "J-Link>halt\n").replace("0xE000EDF0 1", "0xE000EDF0, 0x1")
    return PROBE + out.replace("J-Link>exit\n", f"{KEEP}J-Link>exit\n")


FAILS = {"v974": (_recorded("v974"), 0), "v1016": (_recorded("v1016"), 1)}
VERSIONS = pytest.mark.parametrize("version", FAILS)
GOOD = (PROBE + HALT_OUT, 0)


def _go(tmp_path, monkeypatch, **kw):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, **kw)
    rc, data, issues, _l, _s = _run(tmp_path)
    return jl, rc, data["entries"][0], issues, data


def test_the_recordings_show_what_each_version_does():
    assert KEEP in FAILS["v974"][0] and "E000EDF0 = 00110003" in FAILS["v974"][0]
    assert KEEP not in FAILS["v1016"][0] and "E000EDF0 =" not in FAILS["v1016"][0]


def test_the_halt_is_proven_and_kept_before_the_load(tmp_path, monkeypatch):
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch)
    assert rc == 0 and _kinds(jl) == [*BEFORE, "halt", "load"]
    halt, load = (s.splitlines() for s in jl.scripts[-2:])
    at = halt.index("connect")
    assert halt[at:] == [
        "connect", "halt", "mem32 0xE000EDF0, 0x1", "exec SetRestartOnClose = 0", "exit"]
    # The load proves it once more before the first write, and lets the core run at its end.
    at = load.index("halt")
    assert load[at + 1] == "mem32 0xE000EDF0, 0x1" and not any(
        ln.startswith(("w4", "WReg", "loadbin")) for ln in load[:at + 2])
    assert not any("SetRestartOnClose" in ln for ln in load)
    assert entry["ram"]["haltCheck"] == {"halted": True, "dhcsr": "0x00130003", "tries": 1}
    assert "sessionRetries" not in entry["jlink"]
    assert "flash.ram-session-retried" not in _codes(issues)
    planned = entry["plan"]["haltCheckScript"]
    assert planned[planned.index("connect"):] == halt[halt.index("connect"):]


@VERSIONS
@pytest.mark.parametrize("fails,words", [(1, "the first try"), (2, "the first 2 tries")])
def test_a_failed_halt_is_tried_again(tmp_path, monkeypatch, version, fails, words):
    jl, rc, entry, issues, data = _go(
        tmp_path, monkeypatch, halt=[*[FAILS[version]] * fails, GOOD])
    assert rc == 0, entry["message"]
    assert _kinds(jl) == [*BEFORE, *["halt"] * (fails + 1), "load"]
    jlink = entry["jlink"]
    assert jlink["sessionRetries"] == [{
        "session": "halt check", "exitStatus": None, "reason": "the core could not be halted",
        "transcript": jlink["transcriptPath"]}] * fails
    assert jlink["retriedSessions"] == ["haltCheck"] and "failedSessions" not in jlink
    assert entry["ram"]["haltCheck"]["tries"] == fails + 1 and entry["ram"]["loaded"]
    [warned] = [i for i in issues if i.code == "flash.ram-session-retried"]
    assert warned.severity == "warning" and warned.message.startswith(
        "m55_he: the haltCheck session failed and passed on a retry (the core did not halt at "
        f"{words}, and haltCheck loads nothing); the J-Link transcript")
    assert data["connection"]["cause"] is None


@VERSIONS
def test_three_failed_halts_load_nothing(tmp_path, monkeypatch, version):
    jl, rc, entry, issues, data = _go(tmp_path, monkeypatch, halt=[FAILS[version]])
    assert rc == 1 and entry["message"] == FAILED
    assert [i.code for i in issues if i.severity == "error"] == ["flash.ram-failed"]
    # V9.74 went on to the line that keeps the core halted, and the halt may still land.
    release = ["release"] if version == "v974" else []
    assert _kinds(jl) == [*BEFORE, *["halt"] * 3, *release]
    assert not any("loadbin" in s or "w4 " in s for s in jl.scripts)
    assert len(entry["jlink"]["sessionRetries"]) == 2
    assert entry["ram"]["haltCheck"]["halted"] is False and entry["ram"]["haltCheck"]["tries"] == 3
    assert "loaded" not in entry["ram"] and data["connection"]["cause"] is None


@pytest.mark.parametrize("answer,why", [
    (HALT_OUT.replace(dhcsr(HALTED), ""), "its DHCSR could not be read"),
    (HALT_OUT.replace(dhcsr(HALTED), dhcsr(0xFFFFFFFF)), "debug access did not answer"),
    (HALT_OUT.replace(DONE, ""), "no 'Script processing completed.' line"),
    (HALT_OUT.replace("0x00300000", "0x00200000"), "attached to the M55-HP core"),
])
def test_an_unproven_halt_for_another_reason_ends_the_run(tmp_path, monkeypatch, answer, why):
    """tan repeats only a halt that J-Link shows to have failed."""
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[(PROBE + answer, 0)])
    assert rc == 1 and why in entry["message"] and "nothing was loaded" in entry["message"]
    assert "flash.ram-failed" in _codes(issues)
    assert _kinds(jl) == [*BEFORE, "halt", "release"] and "sessionRetries" not in entry["jlink"]


@pytest.mark.parametrize("halt", [HALT_OUT, FAILS["v974"][0]])
def test_a_reset_during_the_halt_ends_the_run(tmp_path, monkeypatch, halt):
    """After a reset the core check and the look at the boot list prove nothing any more."""
    answer = halt.replace("J-Link>halt\n", "Trying connect under reset.\nJ-Link>halt\n", 1)
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[(PROBE + answer, 0)])
    assert rc == 1 and "J-Link reset the board on its own" in entry["message"]
    assert _kinds(jl) == [*BEFORE, "halt", "release"]
    assert "flash.ram-reset-fallback" in _codes(issues)


def test_a_load_that_stops_at_the_halt_is_not_repeated(tmp_path, monkeypatch):
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, load=[FAILS["v1016"]])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "load", "release"]
    assert "flash.ram-failed" in _codes(issues) and "started" not in entry["ram"]
    assert STILL not in entry["message"]
    last = jl.scripts[-1].splitlines()
    assert last[last.index("connect"):] == ["connect", "go", "mem32 0xE000EDF0, 0x1", "exit"]


def test_a_load_with_v974_after_a_lost_halt_is_no_success(tmp_path, monkeypatch):
    """V9.74 loads although the halt failed. DHCSR alone shows it, without J-Link's words."""
    load = PROBE + CLEAN_LOAD.replace(dhcsr(HALTED), dhcsr(0x00110003), 1)
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, load=[(load, 0)])
    assert rc == 1 and "flash.ram-failed" in _codes(issues) and "loaded" not in entry["ram"]
    assert ("the core was not proven halted after `halt` (DHCSR reads 0x00110003: S_HALT clear)"
            in entry["message"])
    assert _kinds(jl) == [*BEFORE, "halt", "load"]  # once, and no `go` into a changed core


def test_a_load_that_never_reached_the_board_lets_the_core_run(tmp_path, monkeypatch):
    jl, rc, _entry, _issues, data = _go(tmp_path, monkeypatch, load=[PRE_CRASH])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", *["load"] * 3, "release"]
    assert data["connection"]["cause"] == "jlink-crashed"  # the release does not hide it


@pytest.mark.parametrize("release,told", [
    (RELEASE_OUT, False),
    # recorded words of V9.74 for a core that runs already
    (_connect_banner() + "J-Link>go\n\n****** Error: CPU is not halted\n" + dhcsr(0x01110001)
     + DONE, False),
    (RELEASE_OUT.replace(dhcsr(RUNNING), dhcsr(HALTED)), True),
    (RELEASE_OUT.replace(dhcsr(RUNNING), dhcsr(None)), True),
    (RELEASE_OUT.replace(dhcsr(RUNNING), dhcsr(0xFFFFFFFF)), True),
])
def test_a_core_that_may_still_be_halted_is_told(tmp_path, monkeypatch, release, told):
    _jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, load=[PRE_CRASH], release=[(PROBE + release, 0)])
    assert rc == 1 and entry["message"].endswith(STILL) == told


def test_ctrl_c_between_the_halt_and_the_load_tells_the_state(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        if "loadbin" in script:
            raise KeyboardInterrupt
        return jl._spawn(argv, script, *args, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path)
    assert STILL.strip() in capsys.readouterr().err
