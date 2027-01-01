# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1743: one failed halt does not fail `tan flash --ram`, and nothing is loaded before a
proven one. No hardware: `ScriptedJlink` answers. The failed halts are recorded with J-Link V9.74
and V10.16 (`jlink_halt_failed_m55_*.txt`)."""
from __future__ import annotations

import os
import signal
import time
from pathlib import Path

import pytest

from tan.commands import flash_ram, flash_ram_sessions, jlink_runner
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, DONE, HALT_OUT, RELEASE_OUT, _codes, _connect_banner, _run, _setup,
    recorded_session,
)
from tests.commands.test_flash_ram_session_retry import (
    POST_CRASH, PRE_CRASH, ScriptedJlink, _kinds,
)
from tests.core.ram_start_transcripts import HALTED, dhcsr
from tests.scripts.test_board_repeat_test import brt

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
PROBE = "S/N: 600000000\n"
KEEP = "J-Link>exec SetRestartOnClose = 0\n"
BEFORE = ["preflight", "check"]
FAILED = ("ram_run[m55_he]: nothing was loaded, because the core did not halt in 3 tries, which "
          "happens when its program crashes and restarts all the time. Write a working program to "
          "the board with `tan flash`, then run this command again. The program on the board runs "
          "on.")
STILL = " The program on the board may still be halted, and `tan reset` starts it again."
CHECKED = STILL.replace("the board", "the core that tan checked")
OTHER = (" The program on the other board may still be halted. Switch that board off and on to "
         "start it again.")
#: the issues of every good run here
USUAL = ["flash.ram-debugger-detach-clears-trcena", "flash.dpidr-preflight-unarmed"]
#: the line and its answer in `HALT_OUT` (V10.16)
KEEP_OK = f"{KEEP}OK (returned: 1)\n"
#: DHCSR in `RELEASE_OUT`
RELEASED = 0x00150001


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
        "connect", "halt", "mem32 0xE000EDF0, 0x1", "exec SetRestartOnClose = 0",
        "mem32 0xE001E014, 0x1", "exit"]
    # The load proves it once more before the first write, and lets the core run at its end.
    at = load.index("halt")
    assert load[at + 1] == "mem32 0xE000EDF0, 0x1" and not any(
        ln.startswith(("w4", "WReg", "loadbin")) for ln in load[:at + 2])
    first = next(n for n, ln in enumerate(load) if ln.startswith("WReg "))
    assert [n for n, ln in enumerate(load) if "SetRestartOnClose" in ln] == [first - 1, load.index("go") - 1]
    assert load[first - 1].endswith("= 0") and load[load.index("go") - 1].endswith("= 1")
    assert entry["ram"]["haltCheck"].pop("coreProof")  # `test_flash_core_proof.py`
    assert entry["ram"]["haltCheck"] == {"halted": True, "dhcsr": "0x00130003", "tries": 1}
    assert "sessionRetries" not in entry["jlink"]
    assert _codes(issues) == USUAL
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
    assert _codes(issues) == ["flash.ram-session-retried", *USUAL]
    warned = issues[0]
    assert warned.severity == "warning" and warned.message.startswith(
        "m55_he: the haltCheck session failed and passed on a retry (the core did not halt at "
        f"{words}, and haltCheck loads nothing); the J-Link transcript")
    assert data["connection"]["cause"] is None


@VERSIONS
def test_three_failed_halts_load_nothing(tmp_path, monkeypatch, version):
    jl, rc, entry, issues, data = _go(tmp_path, monkeypatch, halt=[FAILS[version]])
    assert rc == 1 and entry["message"] == FAILED
    assert _codes(issues) == ["flash.ram-failed"]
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
    (HALT_OUT.replace(KEEP_OK, f"{KEEP}ERROR: Command not found.\n"),
     "J-Link answered `ERROR: Command not found.` to `exec SetRestartOnClose = 0`"),
    (HALT_OUT.replace(KEEP_OK, f"{KEEP}Failed (returned: -1)\n"), "`Failed (returned: -1)`"),
])
def test_an_unproven_halt_for_another_reason_ends_the_run(tmp_path, monkeypatch, answer, why):
    """tan repeats only a halt that J-Link shows to have failed."""
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[(PROBE + answer, 0)])
    assert rc == 1 and why in entry["message"] and "nothing was loaded" in entry["message"]
    assert "flash.ram-failed" in _codes(issues)
    assert _kinds(jl) == [*BEFORE, "halt", "release"] and "sessionRetries" not in entry["jlink"]


WRONG_CHIP = ("0x4C013477", "0x6BA02477")


@pytest.mark.parametrize("change,named,still", [
    (("0x00300000", "0x00200000"), "attached to the M55-HP core",
     STILL.replace("the board", "the M55-HP core")),
    (WRONG_CHIP, "The chip that answered is not the expected one. Check that the project is for this board; "
     "if several boards are connected, choose the probe with --probe-serial, or on Linux with --probe-usb-path.",
     OTHER),
    ((PROBE, "S/N: 600000001\n"), "another probe (serial 600000001)", OTHER),
])
@pytest.mark.parametrize("first", [False, True])
def test_a_halt_at_another_core_or_board_sends_no_go(
        tmp_path, monkeypatch, change, named, still, first):
    """`go` could reach the wrong one again. With V9.74 a failed try before it can still halt the
    checked core."""
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[
        *([FAILS["v974"]] if first else []), ((PROBE + HALT_OUT).replace(*change), 0)])
    assert rc == 1 and named in entry["message"] and "loadbin" not in "".join(jl.scripts)
    assert _kinds(jl) == [*BEFORE, *["halt"] * (1 + first)]
    assert entry["message"].endswith((CHECKED if first else ".") + still)
    assert entry["ram"]["haltCheck"]["halted"] is False and issues[0].severity == "error"


@pytest.mark.parametrize("answer", [
    HALT_OUT, recorded_session("V9.74", "halt-check"),
    # not recorded: what proves the halt is DHCSR, not the words behind this line
    HALT_OUT.replace(KEEP_OK, f"{KEEP}OK (returned: 0)\n"),
    HALT_OUT.replace(KEEP_OK, f"{KEEP_OK}Some new line\n"),
])
def test_only_a_refusal_of_the_setting_ends_the_run(tmp_path, monkeypatch, answer):
    jl, rc, _e, issues, _d = _go(tmp_path, monkeypatch, halt=[(PROBE + answer, 0)])
    assert rc == 0 and _kinds(jl) == [*BEFORE, "halt", "load"] and _codes(issues) == USUAL


@pytest.mark.parametrize("fails", [0, 1, 2])
def test_the_repeat_test_can_count_the_tries(tmp_path, monkeypatch, fails):
    _setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch, halt=[*[FAILS["v974"]] * fails, GOOD])
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0
    rows = [r for r in data["connection"]["attempts"] if r["session"] == "haltCheck"]
    assert [r["attempt"] for r in rows] == list(range(1, fails + 2))
    envelope = {"exitCode": rc, "issues": [{"code": c} for c in _codes(issues)], "data": data}
    assert brt.hidden_retries("ram", envelope) == fails


def test_the_tries_go_on_after_a_repeated_crash(tmp_path, monkeypatch):
    _jl, rc, entry, _i, data = _go(tmp_path, monkeypatch, halt=[PRE_CRASH, FAILS["v974"], GOOD])
    rows = [r for r in data["connection"]["attempts"] if r["session"] == "haltCheck"]
    assert rc == 0 and [r["attempt"] for r in rows] == [1, 2, 3]
    log = Path(entry["jlink"]["transcriptPath"]).read_text(encoding="utf-8")
    assert "## haltCheck (retry) script" in log and "## haltCheck (retry 2) script" in log


@pytest.mark.parametrize("crash,starts", [(POST_CRASH, 1), (PRE_CRASH, 3)])
def test_a_failed_halt_is_not_counted_as_a_crash(tmp_path, monkeypatch, crash, starts):
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, halt=[FAILS["v1016"], crash])
    assert rc == 1 and _kinds(jl).count("halt") == 1 + starts and "crashed" in entry["message"]
    assert ("tries" in entry["message"]) == (starts > 1)
    assert ("on each of 3 tries" in entry["message"]) == (starts > 1)


def test_a_later_try_does_not_hide_that_an_earlier_one_may_still_halt(tmp_path, monkeypatch):
    """V9.74 left the halt pending in the first try; V10.16's answer leaves nothing."""
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, halt=[FAILS["v974"], FAILS["v1016"]])
    assert rc == 1 and _kinds(jl) == [*BEFORE, *["halt"] * 3, "release"]
    assert entry["message"] == FAILED


def test_no_load_beside_a_jlink_that_may_still_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        out.stopped = jl.kind(script) != "halt"
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, _i, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt"]
    entry = data["entries"][0]
    assert entry["ram"]["haltCheck"]["halted"] is False
    assert "the core stays halted" in entry["message"] and entry["message"].endswith(CHECKED)


@pytest.mark.parametrize("halt", [HALT_OUT, FAILS["v974"][0]])
def test_a_reset_during_the_halt_ends_the_run(tmp_path, monkeypatch, halt):
    """After a reset the core check and the look at the boot list prove nothing any more."""
    answer = halt.replace("J-Link>halt\n", "Trying connect under reset.\nJ-Link>halt\n", 1)
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, halt=[(PROBE + answer, 0)])
    assert rc == 1 and entry["message"] == (
        "ram_run[m55_he]: nothing was loaded, because J-Link reset the board while it connected to "
        "halt the core. The board was reset, so Linux, if it was running, restarted too. "
        "The board needs no power "
        "cycle. Run the command again.")
    assert _kinds(jl) == [*BEFORE, "halt", "release"]
    assert "flash.ram-reset-fallback" in _codes(issues)


def test_a_load_that_stops_at_the_halt_is_not_repeated(tmp_path, monkeypatch):
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, load=[FAILS["v1016"]])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "load", "release"]
    assert "flash.ram-failed" in _codes(issues) and "started" not in entry["ram"]
    assert STILL not in entry["message"]
    last = jl.scripts[-1].splitlines()
    assert last[last.index("connect"):] == ["connect", "go", "mem32 0xE000EDF0, 0x1", "exit"]


AT_HALT, _, _REST = CLEAN_LOAD.partition("J-Link>halt\n")
AT_READ = f"{AT_HALT}J-Link>halt\n{_REST.partition(dhcsr(HALTED))[0]}"


@pytest.mark.parametrize("load", [
    (f"{AT_HALT}J-Link>connect\n", 139),
    (f"{AT_HALT}J-Link>halt\n", 139),
    (AT_READ + dhcsr(HALTED), 139),
    (AT_READ, 1),  # an error, and no `Script processing completed.`
])
def test_a_load_cut_off_before_its_first_write_tells_the_halted_core(tmp_path, monkeypatch, load):
    """What a cut-off output does not show can have happened, so no `go` follows it."""
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, load=[(PROBE + load[0], load[1])])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "load"]
    assert _codes(issues) == ["flash.ram-failed"]
    assert entry["message"].endswith(f".{STILL}") and entry["message"].count("tan reset") == 1


@pytest.mark.parametrize("end,status", [("", 139), (DONE, 1)])
def test_a_load_that_wrote_tells_the_state_once(tmp_path, monkeypatch, end, status):
    """`target_state` has the state and the advice, so nothing is added."""
    cut = PROBE + CLEAN_LOAD.partition("J-Link>loadbin")[0] + end
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, load=[(cut, status)])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "load"]
    assert "the previous firmware was halted" in entry["message"]
    assert "may still be halted" not in entry["message"]


def test_the_advice_alone_does_not_replace_the_state(tmp_path, monkeypatch):
    """An active exception names `tan reset` without saying that the core stays halted."""
    cut = PROBE + (AT_READ + dhcsr(HALTED)).replace("IPSR = 000 (NoException)", "IPSR = 003")
    _jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, load=[(cut, 139)])
    assert rc == 1 and "Run `tan reset`, then retry" in entry["message"]
    assert entry["message"].endswith(STILL)


@pytest.mark.parametrize("sent,still", [
    (CLEAN_LOAD, CHECKED),
    (AT_READ, CHECKED + OTHER),
    (AT_READ + DONE, CHECKED),  # J-Link let the other one run again when it ended
    (CLEAN_LOAD.partition("J-Link>loadbin")[0], CHECKED),  # "On that probe: ..." has the state
])
def test_a_load_at_another_probe_leaves_the_checked_core_halted(tmp_path, monkeypatch, sent, still):
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, load=[("S/N: 600000001\n" + sent, 0)])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "load"]
    assert "another probe (serial 600000001)" in entry["message"]
    assert entry["message"].endswith("." + still) and entry["message"].count("still be") == (
        still.count("still be"))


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
    (recorded_session("V9.74", "halt-release"), False),
    # recorded words of V9.74 for a core that runs already
    (_connect_banner() + "J-Link>go\n\n****** Error: CPU is not halted\n" + dhcsr(0x01110001)
     + DONE, False),
    (RELEASE_OUT.replace(dhcsr(RELEASED), dhcsr(HALTED)), True),
    (RELEASE_OUT.replace(dhcsr(RELEASED), dhcsr(None)), True),
    (RELEASE_OUT.replace(dhcsr(RELEASED), dhcsr(0xFFFFFFFF)), True),
    ("J-Link>go\n" + RELEASE_OUT.partition("J-Link>go\n")[2], True),  # no core is named
])
def test_a_core_that_may_still_be_halted_is_told(tmp_path, monkeypatch, release, told):
    _jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, load=[PRE_CRASH], release=[(PROBE + release, 0)])
    assert rc == 1 and entry["message"].endswith(STILL) == told


@pytest.mark.parametrize("change", [
    ("0x00300000", "0x00200000"), WRONG_CHIP, (PROBE, "S/N: 600000001\n")])
def test_a_release_at_another_core_or_board_does_not_count(tmp_path, monkeypatch, change):
    _jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, load=[PRE_CRASH],
                                 release=[((PROBE + RELEASE_OUT).replace(*change), 0)])
    assert rc == 1 and entry["message"].endswith(CHECKED)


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


def test_a_signal_while_tan_reads_the_halt_answer_tells_the_state(tmp_path, monkeypatch, capsys):
    """tan has not judged the session yet, so the core counts as halted."""
    _setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch)

    def interrupted(_out):
        raise KeyboardInterrupt

    monkeypatch.setattr(flash_ram_sessions, "_may_stay_halted", interrupted)
    with pytest.raises(KeyboardInterrupt):
        _run(tmp_path)
    assert STILL.strip() in capsys.readouterr().err


@pytest.mark.parametrize("name,end", [
    ("SIGTERM", "143"), ("SIGHUP", "129"), ("SIGINT", "KeyboardInterrupt()")])
def test_a_signal_between_two_sessions_tells_the_state(tmp_path, monkeypatch, capsys, name, end):
    """No J-Link runs then, so the guard of `jlink_process` is not active."""
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)
    number, before = getattr(signal, name), signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(
        flash_ram, "_load", lambda *_a: os.kill(os.getpid(), number) or time.sleep(5))
    with pytest.raises((SystemExit, KeyboardInterrupt)) as ended:
        _run(tmp_path)
    assert end in (str(ended.value), repr(ended.value)) and _kinds(jl) == [*BEFORE, "halt"]
    assert STILL.strip() in capsys.readouterr().err
    assert signal.getsignal(signal.SIGTERM) == before
