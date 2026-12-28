# SPDX-License-Identifier: Apache-2.0
"""`tan flash --ram` on the J-Link module (tan-cli#1693): `data.connection`, which board the
load must prove, and what is never repeated. No hardware: `FakeJlink` answers."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from tan.commands import flash_ram, jlink_runner
from tan.commands.flash_ram_sessions import retried_warning
from tan.commands.jlink_process import Spawned
from tan.core import ram_run
from tests.commands.test_flash_ram import (
    CLEAN_LOAD,
    E8_BANKS,
    SERIAL,
    FakeJlink,
    _codes,
    _run,
    _setup,
)
from tests.core.jlink_crash_transcripts import PRE_TARGET_CRASH

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

BRIDGE_ID = "0x0BE12477"


def _aen(monkeypatch, silicon="alif:ensemble:e8"):
    """The project's SoM resolves to this part."""
    def apertures(_ctx, core, silicon_out=None):
        if silicon_out is not None:
            silicon_out.append(silicon)
        return ram_run.apertures_for(core, E8_BANKS)

    monkeypatch.setattr(flash_ram, "_load_apertures", apertures)


def _loads_answer(monkeypatch, jl, out):
    """`out` for every load session, the stock answers for the others."""
    def spawn(argv, script, *a, **kw):
        stock = jl._spawn(argv, script, *a, **kw)
        return out if jl.kind(script) == "load" else stock

    monkeypatch.setattr(jlink_runner, "spawn", spawn)


def test_the_attempts_are_named_in_the_connection_report(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    connection = data["connection"]
    assert connection["cause"] is None
    rows = [(a["session"], a["kind"], a["attempt"], a["outcome"]) for a in connection["attempts"]]
    own = [r for r in rows if not r[0].startswith("probe check before ")]
    assert own == [("preflight", "identify", 1, "ok"), ("coreCheck", "read", 1, "ok"),
                   ("haltCheck", "read", 1, "ok"), ("ram-load", "ram-load", 1, "ok"),
                   ("read", "read", 1, "ok")]
    assert [r[0] for r in rows[::2]] == [f"probe check before {r[0]}" for r in own]
    # One transcript for the whole run.
    log = connection["transcriptPath"]
    assert log == data["entries"][0]["jlink"]["transcriptPath"]
    with open(log, encoding="utf-8") as fh:
        text = fh.read()
    assert all(f"## {name} script" in text for name in ("preflight", "coreCheck", "ram-load", "read"))


@pytest.mark.parametrize("part,source", [("e8", "part"), ("e7", "measured")])
def test_the_known_id_is_expected_for_the_e8_only(tmp_path, monkeypatch, part, source):
    """`0x4C013477` was measured on the E8. Another Ensemble part is measured, with a warning. Such a
    run needs a proven access port first (tan-cli#1753), which the manifest of `_setup` gives here."""
    _setup(tmp_path, monkeypatch)
    _aen(monkeypatch, f"alif:ensemble:{part}")
    FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    jlink = data["entries"][0]["jlink"]
    assert (jlink["expectedDpidr"], jlink["expectedDpidrSource"]) == ("0x4C013477", source)
    assert ("flash.dpidr-preflight-unarmed" in _codes(issues)) == (source == "measured")


def test_another_chip_than_the_e8_is_refused_before_the_load(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _aen(monkeypatch)
    jl = FakeJlink(monkeypatch, dpidr=BRIDGE_ID)
    rc, data, _issues, _l, _s = _run(tmp_path)
    assert rc == 1 and [jl.kind(s) for s in jl.scripts] == ["preflight"]
    assert data["connection"]["cause"] == "wrong-chip"
    assert BRIDGE_ID in data["entries"][0]["message"]


def test_a_chip_that_does_not_answer(tmp_path, monkeypatch):
    """The common wording, and what tan refused."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, dpidr="ERROR")
    rc, data, _issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.order == ["list", "preflight"]
    assert data["connection"]["cause"] == "chip-not-answering"
    assert ("The probe works, but the chip does not answer. Check that a board is connected and "
            "switched on, and check the debug cable, then run the command again. Nothing was "
            "loaded.") in data["entries"][0]["message"]


def test_an_id_tan_cannot_find_says_nothing_about_the_board(tmp_path, monkeypatch):
    """SYNTHETIC: a newer J-Link words the answer differently."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, dpidr="[4C013477]")
    rc, data, _issues, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert rc == 1 and jl.order == ["list", "preflight"]
    assert data["connection"]["cause"] is None
    assert "tan could not find the chip's ID in the output of J-Link. Run the command" in message
    assert data["connection"]["transcriptPath"] in message and "cable" not in message


def test_the_id_of_the_e8_satisfies_the_require_switch(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _aen(monkeypatch)
    monkeypatch.setenv("ALP_FLASH_REQUIRE_DPIDR", "1")
    FakeJlink(monkeypatch)
    assert _run(tmp_path)[0] == 0


def test_the_load_must_show_the_id_that_was_read_first(tmp_path, monkeypatch):
    """No known ID: the one the preflight read counts, and another one fails the load."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace("0x4C013477", BRIDGE_ID))
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert jl.order.count("load") == 1 and data["connection"]["cause"] == "wrong-chip"


@pytest.mark.parametrize("gone,named", [
    ("Found SW-DP with ID 0x4C013477\n", "no SW-DP ID"), (None, "no `S/N:` line"),
])
def test_a_load_that_does_not_prove_its_board_fails(tmp_path, monkeypatch, gone, named):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    text = f"S/N: {SERIAL.lstrip('0')}\n{CLEAN_LOAD.replace(gone, '')}" if gone else CLEAN_LOAD
    _loads_answer(monkeypatch, jl, Spawned(stdout=text, returncode=0))
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert named in data["entries"][0]["message"] and jl.order.count("load") == 1


def test_a_load_that_hangs_is_reported_and_not_repeated(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    _loads_answer(monkeypatch, jl, Spawned(
        stdout=f"S/N: {SERIAL.lstrip('0')}\n", returncode=-9, timed_out=True, killed=True))
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert jl.order.count("load") == 1 and data["connection"]["cause"] == "timed-out"
    assert "did not finish within 900 s" in data["entries"][0]["message"]


HUNG = Spawned(PRE_TARGET_CRASH.replace("600000000", SERIAL.lstrip("0")), timed_out=True,
               hung=True, killed=True)


@pytest.mark.parametrize("kind,session", [
    ("check", "coreCheck"), ("load", "load"), ("read", "consoleRead")])
def test_a_hang_before_the_target_is_repeated_and_told(tmp_path, monkeypatch, kind, session):
    _setup(tmp_path, monkeypatch)
    jl, answers = FakeJlink(monkeypatch), [replace(HUNG, idle=True)]

    def spawn(argv, script, *a, **kw):
        stock = jl._spawn(argv, script, *a, **kw)
        return answers.pop() if answers and jl.kind(script) == kind else stock

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    jlink = data["entries"][0]["jlink"]
    assert [jl.kind(s) for s in jl.scripts].count(kind) == 2
    assert jlink["retriedSessions"] == [session] and "preTargetCrashRetries" not in jlink
    assert jlink["preTargetHangRetries"] == [
        {"session": session, "attempt": 1, "jlinkVersion": "V9.74"}]
    assert "hung-before-target" in [a["outcome"] for a in data["connection"]["attempts"]]
    [note] = [i for i in issues if i.code == "flash.ram-session-retried"]
    assert (f"J-Link V9.74 hung in {session} before it reached the board, so the failed attempt "
            "loaded and read nothing; tan stopped it, so the board may have been reset; update the "
            "J-Link software") in note.message
    jlink["preTargetHangRetries"][0]["jlinkVersion"] = "V10.16"  # no hang of it is on record
    text = retried_warning("ram_run", data["entries"][0])
    assert "J-Link V10.16 hung in" in text and "update the J-Link" not in text


def test_a_load_ended_early_says_to_reset_the_board(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    _loads_answer(monkeypatch, jl, HUNG)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert jl.order.count("load") == 1 and data["connection"]["cause"] == "jlink-hung"
    assert data["entries"][0]["message"].endswith(
        "Run `tan reset`, then run the command again, and update the J-Link software. The program "
        "on the board may still be halted, and `tan reset` starts it again.")


def test_a_wrong_jlink_path_is_named_and_nothing_starts(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    wrong = str(tmp_path / "nowhere" / "JLinkExe")
    rc, data, _issues, _l, _s = _run(tmp_path, jlink_path=wrong)
    assert rc == 1 and jl.order == []
    assert wrong in data["entries"][0]["message"]
    assert data["connection"]["cause"] == "jlink-missing"
