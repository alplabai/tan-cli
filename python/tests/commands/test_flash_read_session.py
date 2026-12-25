# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a J-Link that crashes in a session that writes nothing. Measured with J-Link
V9.74: exit status 139 right after the `S/N:` line of a read-back, and the write was good. tan runs
such a session again and says so, by the rules in `flash_read_session` (tan-cli#1693). It never
repeats a write session."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_jlink, flash_read_session
from tests.commands import jlink_double
from tests.commands import test_flash_probe_selection as probes
from tests.commands.flow_d_transcripts import DONE
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import ARMED, DP, _entry, _kinds, _sessions

CRASHED = flash_cmd._Outcome(
    success=False, stdout="SEGGER J-Link Commander V9.74\nS/N: 1\n", returncode=139)
#: The same, with the lines that prove that J-Link crashed before it reached the board.
OPENING = (
    "SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)\n"
    "DLL version V9.74, compiled Sep  2 2026 12:34:24\n\n\n"
    "J-Link Command File read successfully.\nProcessing script file...\n"
    "J-Link>exec DisableAutoUpdateFW\nJ-Link>SelectEmuBySN 999000001\nConnecting to J-Link ...O.K.\n"
    "Firmware: J-Link V13 compiled Aug 26 2026 13:07:02\nHardware version: V13.00\n"
    "J-Link uptime (since boot): 11d 09h 04m 01s\nS/N: 999000001\n")
BEFORE = flash_cmd._Outcome(success=False, stdout=OPENING, returncode=139)
#: Recorded: the chip answers with its ID, but J-Link cannot attach to the core.
WRONG_AP = Path(__file__).parents[1] / "fixtures/jlink_transcripts/V10.16/connect-wrong-ap.txt"
NAMES = {"read": "halt check", "compare": "read-back", "halted compare": "read-back",
         "boot": "boot check"}


def _crash(monkeypatch, kind, times, *, outcome=CRASHED, **kw):
    """The first `times` sessions of this kind end with `outcome`."""
    fake = JLink(monkeypatch, **kw)
    spawn, left = fake._spawn, [outcome] * times

    def crash(argv, script, *a, **k):
        if "ShowEmuList" not in script and _kind(script) == kind and left:
            fake.scripts.append(script)
            return left.pop()
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, crash)
    return fake


def _lockup(_n, script, _board, text):
    return text.replace("01010001", "02190001") if _kind(script) == "compare" else None


@pytest.mark.parametrize("kind", list(NAMES))
def test_a_session_that_crashed_before_the_board_runs_again(tmp_path, monkeypatch, kind):
    kw = {"after": _lockup} if kind == "halted compare" else {}
    fake = _crash(monkeypatch, kind, 1, outcome=BEFORE, **kw)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds.count(kind) == 2 and fake.kinds.count("write") == 1
    assert _codes(out) == ["flash.session-retried"] + (
        ["flash.program-crashed"] if kind == "halted compare" else [])  # the core was in lockup
    (retry,) = _jlink(out)["sessionRetries"]
    assert (retry["session"], retry["exitStatus"]) == (NAMES[kind], "139")
    assert "S/N: 999000001" in Path(retry["transcript"]).read_text(encoding="utf-8")
    issue = _issue(out, "flash.session-retried")
    assert issue.severity == "warning" and issue.message == (
        f"m55_hp: J-Link crashed in the {NAMES[kind]} (exit status 139), and tan ran that session "
        "once more. These sessions write nothing. If it happens often, use another J-Link version.")
    assert _jlink(out)["freshReadback"]["state"] == "verified" and _records()[0].state == "done"


@pytest.mark.parametrize("crash, tries, words", [(BEFORE, 3, " three times"), (CRASHED, 1, "")])
def test_crashes_of_the_halt_check_write_nothing(tmp_path, monkeypatch, crash, tries, words):
    """A crash that may have reached the board can have reset it: nothing follows (tan-cli#1693)."""
    fake = _crash(monkeypatch, "read", 5, outcome=crash)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] * tries and _records() == []
    assert _message(out) == (
        f"alif_mram_jlink[m55_hp]: J-Link crashed{words} in the halt check (exit status 139), so "
        "tan wrote nothing for this entry. The core may still be halted, so that no program runs. "
        "Run the same command again.")


@pytest.mark.parametrize("kind, crash, tries", [
    # The program is complete, so another reset does no harm: once more.
    ("compare", CRASHED, 2), ("compare", BEFORE, 3), ("boot", CRASHED, 1), ("boot", BEFORE, 3),
    # A first read in lockup leaves the good write in doubt.
    ("halted compare", CRASHED, 1), ("halted compare", BEFORE, 3)])
def test_how_often_a_session_after_a_good_write_crashes(tmp_path, monkeypatch, kind, crash, tries):
    fake = _crash(monkeypatch, kind, 5, outcome=crash,
                  after=_lockup if kind == "halted compare" else None)
    _flash(tmp_path, monkeypatch)
    assert fake.kinds.count(kind) == tries and fake.kinds.count("write") == 1


@pytest.mark.parametrize("crash, tries", [(CRASHED, 1), (BEFORE, 3)])
def test_a_read_back_after_a_bad_write_has_no_exception(tmp_path, monkeypatch, crash, tries):
    fake = _crash(monkeypatch, "compare", 5, outcome=crash,
                  stop_at=lambda line: line.startswith("verifybin"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"] + ["compare"] * tries


HUNG = flash_jlink.ReadOutcome(
    False, OPENING, "", -9, timed_out=True, hung=True, idle=True)


@pytest.mark.parametrize("hung, tries", [
    (HUNG, 2), (replace(HUNG, idle=False), 1), (replace(HUNG, stopped=False), 1),
    (replace(HUNG, stdout=OPENING + "J-Link>connect\n"), 1),
    (replace(HUNG, hung=False), 1)],  # the time limit
    ids=["proven", "probe in use", "may still run", "reached the board", "time limit"])
def test_a_hung_halt_check(tmp_path, monkeypatch, hung, tries):
    fake = _crash(monkeypatch, "read", 5, outcome=hung)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] * tries and _records() == []
    if tries == 2:
        assert out[1]["connection"]["cause"] == "jlink-hung"
        assert flash_read_session.HUNG in _issue(out, "flash.session-retried").message


def test_one_hang_of_the_halt_check(tmp_path, monkeypatch):
    fake = _crash(monkeypatch, "read", 1, outcome=HUNG)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "read", "write", "boot", "compare"]
    (row,) = _jlink(out)["sessionRetries"]
    assert (row["exitStatus"], row["reason"]) == (None, flash_read_session.HUNG)


def test_the_serial_number_of_the_list_is_pinned(tmp_path, monkeypatch):
    """Where tan cannot see the USB devices, only that shows that a crash came before the board. The
    write stays as it was."""
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: None})
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    assert [s.startswith(f"SelectEmuBySN {fake.emulators[0]}\nsi SWD\n") for s in fake.scripts] == [
        True, False, True, True]
    log = Path(_jlink(out)["haltCheck"]["transcriptPath"]).read_text(encoding="utf-8")
    assert f"SelectEmuBySN {fake.emulators[0]}\n" in log


def test_a_wrapper_that_shows_one_of_several_probes_keeps_its_probe(tmp_path, monkeypatch):
    """The serial number is not unique there, but the wrapper shows J-Link only one probe."""
    fake = probes._Jlink(monkeypatch, [probes.SHARED], handshake="3-4.2")
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: None})
    assert out[0] == 0
    pinned = [s.startswith(f"SelectEmuBySN {probes.SHARED}\n") for s in fake.writes]
    assert pinned == ["loadbin" not in s for s in fake.writes] and pinned.count(False) == 1


def test_the_time_limits(tmp_path, monkeypatch):
    fake, limits = JLink(monkeypatch), {}

    def spawn(argv, script, timeout, *a, **k):
        if "ShowEmuList" not in script:
            limits[_kind(script)] = timeout
        return fake._spawn(argv, script, timeout, *a, **k)

    jlink_double.put(monkeypatch, spawn)
    assert _flash(tmp_path, monkeypatch)[0] == 0
    del limits["write"]  # it has none that stops J-Link: test_flash_detached.py
    assert limits == {"read": 300, "boot": 300, "compare": 900}


def test_a_halt_check_that_cannot_attach_stops_before_the_write(tmp_path, monkeypatch):
    """The chip ID check sends no `connect`, so only the halt check shows it (tan-cli#1693)."""
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True,
                          halt=flash_cmd._Outcome(success=False, returncode=1,
                                                  stdout=WRONG_AP.read_text(encoding="utf-8")))
    assert out[0] == 1 and "write" not in _kinds(seen) and _kinds(seen)[0] == "id"
    assert "flash.entry-failed" in [i.code for i in out[2]]
    said = _entry(out)["message"]
    assert ("J-Link could not connect to the core with the device PART_PROFILE, so tan wrote nothing for "
            "this entry. Check that this is the part on your board: it is "
            "flash_args.jlink_flash_device in build/system-manifest.yaml") in said, said
    assert "tan reset" not in said and "contact Alp Lab support with" in said
    assert _kinds(seen) == ["id", "halt"], seen


def test_what_is_pinned():
    seen = SimpleNamespace(serial_seen="999000001")
    assert flash_jlink._pinned("si SWD\n", seen) == "SelectEmuBySN 999000001\nsi SWD\n"
    assert flash_jlink._pinned("SelectEmuBySN 7\nsi SWD\n", seen) == "SelectEmuBySN 7\nsi SWD\n"
    for guard in (None, SimpleNamespace(serial_seen=None)):
        assert flash_jlink._pinned("si SWD\n", guard) == "si SWD\n"


def test_two_crashes_of_the_read_back_do_not_blame_the_program(tmp_path, monkeypatch):
    fake = _crash(monkeypatch, "compare", 2)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare", "compare"]
    assert _codes(out) == ["flash.session-retried", "flash.readback-fresh-unconfirmed"]
    said = _issue(out, "flash.readback-fresh-unconfirmed").message
    assert said == (
        "m55_hp: J-Link reported a good write, but tan could not compare the board with the new data, "
        "because J-Link crashed two times. Keep the board switched on and run the same command again. "
        "If J-Link crashes again, use another J-Link version.")
    assert _records()[0].state == "open" and _records()[0].write_good


def test_crashes_of_the_boot_check_keep_the_write_good(tmp_path, monkeypatch):
    def no_halt(_n, script, _board, text):
        return text.replace("J-Link>g\n", "****** Error: Failed to halt CPU.\nJ-Link>g\n") if (
            _kind(script) == "write") else None

    fake = _crash(monkeypatch, "boot", 5, outcome=BEFORE, after=no_halt)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "boot", "boot", "compare"]
    assert _jlink(out)["bootProbe"]["crashed"] is True and _jlink(out)["bootProbe"]["crashes"] == 3
    said = _issue(out, "flash.jlink-reset-unconfirmed").message
    assert "J-Link crashed three times in the boot check; this is no reason to flash again." in said
    assert "low power" not in said


@pytest.mark.parametrize("times", [1, 2, 3])
def test_a_crashed_chip_id_check(tmp_path, monkeypatch, times):
    """It sends no `connect`, so it cannot reset the board: up to three times (tan-cli#1693)."""
    good = flash_cmd._Outcome(success=True, stdout=DP + DONE, returncode=0)
    seen, out = _sessions(
        tmp_path, monkeypatch, id_check=[CRASHED] * times + [good],
        flash_args=ARMED, real_preflight=True)
    assert _kinds(seen).count("id") == min(times + 1, 3) and (out[0] == 0) == (times < 3)
    assert ("write" in _kinds(seen)) == (times < 3)
    assert "flash.session-retried" in [i.code for i in out[2]]
    rows = [r for r in out[1]["connection"]["attempts"] if r["session"] == "chip ID check"]
    assert [(r["attempt"], r["outcome"]) for r in rows] == [
        (n, "ok" if n > times else rows[0]["outcome"]) for n in range(1, min(times + 1, 3) + 1)]
    if times == 3:
        assert out[1]["connection"]["cause"] == "jlink-crashed"
        assert _entry(out)["message"] == (
            "alif_mram_jlink[m55_hp]: J-Link crashed three times in the chip ID check (exit status "
            "139), so tan wrote nothing for this entry. Run the same command again.")


def test_a_crashed_write_is_never_repeated(tmp_path, monkeypatch):
    fake = _crash(monkeypatch, "write", 1)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds.count("write") == 1
    assert "sessionRetries" not in _jlink(out) and "flash.session-retried" not in _codes(out)


@pytest.mark.parametrize("line", ["loadbin a.bin 0x80010000, noreset", "  LoadFile a.hex"])
def test_a_script_that_writes_is_refused_before_it_runs(line):
    ran = []
    with pytest.raises(ValueError, match="the read-back only reads, so tan does not send J-Link"):
        flash_read_session.repeated(
            lambda: ran.append(1), flash_read_session.READ_BACK, f"connect\n{line}\nexit\n",
            None, "m55_hp", {})
    assert ran == []


@pytest.mark.parametrize("outcome", [
    flash_cmd._Outcome(success=False, stdout="S/N: 1\n", returncode=255),  # J-Link may still run
    flash_cmd._Outcome(success=False, stdout="Could not connect.\n" + DONE, returncode=1),
])
def test_only_a_crash_is_repeated(tmp_path, monkeypatch, outcome):
    fake = _crash(monkeypatch, "compare", 1, outcome=outcome)
    out = _flash(tmp_path, monkeypatch)
    assert fake.kinds.count("compare") == 1 and "sessionRetries" not in _jlink(out)
