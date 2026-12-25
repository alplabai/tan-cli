# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a J-Link that crashes in a session that writes nothing. Measured with J-Link
V9.74: exit status 139 right after the `S/N:` line of a read-back, and the write was good. tan runs
such a session once more and says so. It never repeats a write session."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_read_session
from tests.commands import jlink_double
from tests.commands.flow_d_transcripts import DONE
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import ARMED, DP, _entry, _kinds, _sessions

CRASHED = flash_cmd._Outcome(
    success=False, stdout="SEGGER J-Link Commander V9.74\nS/N: 1\n", returncode=139)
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
def test_a_crashed_session_that_writes_nothing_runs_once_more(tmp_path, monkeypatch, kind):
    kw = {"after": _lockup} if kind == "halted compare" else {}
    fake = _crash(monkeypatch, kind, 1, **kw)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds.count(kind) == 2 and fake.kinds.count("write") == 1
    assert _codes(out) == ["flash.session-retried"] + (
        ["flash.program-crashed"] if kind == "halted compare" else [])  # the core was in lockup
    (retry,) = _jlink(out)["sessionRetries"]
    assert (retry["session"], retry["exitStatus"]) == (NAMES[kind], "139")
    assert "S/N: 1" in Path(retry["transcript"]).read_text(encoding="utf-8")
    issue = _issue(out, "flash.session-retried")
    assert issue.severity == "warning" and issue.message == (
        f"m55_hp: J-Link crashed in the {NAMES[kind]} (exit status 139), and tan ran that session "
        "once more. These sessions write nothing. If it happens often, use another J-Link version.")
    assert _jlink(out)["freshReadback"]["state"] == "verified" and _records()[0].state == "done"


def test_two_crashes_of_the_halt_check_write_nothing(tmp_path, monkeypatch):
    fake = _crash(monkeypatch, "read", 2)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "read"] and _records() == []
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: J-Link crashed two times in the halt check (exit status 139), so "
        "tan wrote nothing for this entry. The core may still be halted, so that no program runs. "
        "Run the same command again.")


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


def test_two_crashes_of_the_boot_check_keep_the_write_good(tmp_path, monkeypatch):
    def no_halt(_n, script, _board, text):
        return text.replace("J-Link>g\n", "****** Error: Failed to halt CPU.\nJ-Link>g\n") if (
            _kind(script) == "write") else None

    fake = _crash(monkeypatch, "boot", 2, after=no_halt)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "boot", "compare"]
    assert _jlink(out)["bootProbe"]["crashed"] is True
    said = _issue(out, "flash.jlink-reset-unconfirmed").message
    assert "J-Link crashed two times in the boot check; this is no reason to flash again." in said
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
