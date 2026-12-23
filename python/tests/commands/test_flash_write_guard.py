# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the halt check before a Flow D write, and what tan does and says when a write
may have started. No hardware: `_spawn_jlink` is a fake."""
from __future__ import annotations

import sys

import pytest

from tan.commands import flash_cmd
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, RESET, STOPPED_AT_HALT, is_halt_check,
)
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_flow_d_report import _codes, _run

KEEP = "Do not reset the board or switch it off"
ARMED = (
    '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", atoc: atoc.bin, '
    'atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true, '
    'expect_dpidr: "0x4C013477", jlink_device: Cortex-M55}'
)
DP = "Found SW-DP with ID 0x4C013477\n"
END = "\nScript processing completed.\n"


def _entry(out):
    return out[1]["entries"][0]


# ── before the write ────────────────────────────────────────────────────────


def test_an_unarmed_run_checks_the_halt_in_a_session_of_its_own(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch)
    assert out[0] == 0 and len(fake.scripts) == 1
    assert [s.splitlines() for s in fake.halt_checks] == [[
        "si SWD", "speed 4000", "device PART_PROFILE", "connect", "h", "mem32 0xE000EDF0, 0x1",
        "exit"]]
    jlink = _entry(out)["jlink"]
    assert jlink["haltCheck"].pop("transcriptPath")
    assert jlink["haltCheck"] == {"halted": True, "dhcsr": "0x00130003", "session": "own"}
    assert jlink["haltBeforeWrite"]["halted"] is True and "failedWrite" not in jlink


@pytest.mark.parametrize("text, rc, value", [
    (NOT_HALTED + DONE, 0, "0x00110003"),       # V9.74
    (STOPPED_AT_HALT, 1, None),                  # V10.16
    (HALTED.replace("00130003", "FFFFFFFF") + DONE, 0, "0xFFFFFFFF"),
    ("", 0, None),
])
def test_without_a_proven_halt_the_write_session_never_starts(tmp_path, monkeypatch, text, rc, value):
    fake, out = _run(tmp_path, monkeypatch, {"halt_out": text, "halt_rc": rc})
    entry = _entry(out)
    assert out[0] == 1 and entry["status"] == "failed" and _codes(out[2]) == ["flash.entry-failed"]
    assert fake.scripts == [] and len(fake.halt_checks) == 1
    assert entry["jlink"]["haltBeforeWrite"] == {"halted": False, "dhcsr": value, "written": "nothing"}
    message = entry["message"]
    assert "Nothing was written in this run." in message
    assert "sleeps" in message and "held in reset" in message and "never started" in message
    # A reset is only advised under the condition that no earlier flash was interrupted.
    assert message.index("If every earlier flash") < message.index("`tan reset`")
    assert "If an earlier flash may have been interrupted, do not reset" in message


def _armed(tmp_path, monkeypatch, preflight):
    scripts: list[str] = []

    def spawn(_argv, script, *_a, **_k):
        scripts.append(script)
        text = preflight if is_halt_check(script) else HALTED + LOADED + RESET + DONE
        return flash_cmd._Outcome(success=True, stdout=text, returncode=0)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    return scripts, _flow_d_run(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True)


def test_an_armed_run_proves_the_halt_in_the_preflight(tmp_path, monkeypatch):
    scripts, out = _armed(tmp_path, monkeypatch, DP + HALTED + DONE)
    assert out[0] == 0 and len(scripts) == 2 and "loadbin" in scripts[1]
    assert _entry(out)["jlink"]["haltCheck"] == {
        "halted": True, "dhcsr": "0x00130003", "session": "preflight"}


def test_an_armed_run_without_the_proof_stops_after_the_preflight(tmp_path, monkeypatch):
    scripts, out = _armed(tmp_path, monkeypatch, DP + NOT_HALTED + DONE)
    entry = _entry(out)
    assert out[0] == 1 and len(scripts) == 1
    assert "Nothing was written in this run." in entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"


def test_the_wrong_board_is_named_before_a_failed_halt(tmp_path, monkeypatch):
    other = DP.replace("0x4C013477", "0x0BE12477")
    scripts, out = _armed(tmp_path, monkeypatch, other + NOT_HALTED + DONE)
    assert len(scripts) == 1 and "0x0BE12477" in _entry(out)["message"]
    assert "not proven halted" not in _entry(out)["message"]


# ── after a failed write ────────────────────────────────────────────────────


def test_the_core_stopped_halting_between_the_check_and_the_write(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": STOPPED_AT_HALT, "write_rc": 1})
    entry = _entry(out)
    assert out[0] == 1 and "Nothing was written in this run." in entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert len(fake.scripts) == 1  # nothing to read back


@pytest.mark.parametrize("tail, rc, reset", [
    (RESET + DONE, 0, "The reset at the end was already sent."),
    (END, 1, "The reset at the end was not sent."),
    ("", 1, "It is unknown whether the reset at the end was sent."),
])
def test_an_unhalted_write_says_so_and_whether_the_reset_was_sent(tmp_path, monkeypatch, tail, rc, reset):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": NOT_HALTED + LOADED + tail, "write_rc": rc})
    message = _entry(out)["message"]
    assert out[0] == 1 and "not proven halted" in message and "sent the write anyway" in message
    assert reset in message and "The data is on the board" in message
    assert "loadbin" not in fake.scripts[-1] and "RSetType" not in fake.scripts[-1]


def test_equal_data_is_reported_without_advice_to_flash_again(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": HALTED + LOADED + END, "write_rc": 1})
    entry = _entry(out)
    assert out[0] == 1 and entry["status"] == "failed" and len(fake.scripts) == 2
    assert "The data is on the board" in entry["message"] and "tan flash`" not in entry["message"]
    failed = entry["jlink"]["failedWrite"]
    assert failed["state"] == "matches" and failed["reset"] == "not-sent" and failed["transcript"]
    # The entry failed: the read-back does not become a verification of it.
    assert entry["jlink"]["verification"] == "cache-verified" and "readback" not in entry["jlink"]


def test_other_data_warns_before_it_names_the_next_flash(tmp_path, monkeypatch):
    _fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, "fresh_back": {1: b"\xff"}})
    entry = _entry(out)
    message = entry["message"]
    assert "other data at 0x8057F5B0 (0x80010000: equal to the image)" in message
    assert "neither the old nor the new program completely" in message
    assert message.index(KEEP) < message.index("`tan flash` writes it again")
    assert entry["jlink"]["failedWrite"]["state"] == "differs"


@pytest.mark.parametrize("fake", [{"fresh_rc": 1}, {"fresh_back": {0: b"", 1: b""}}])
def test_an_unreadable_board_is_unknown_and_is_not_flashed_again(tmp_path, monkeypatch, fake):
    _fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, **fake})
    message = _entry(out)["message"]
    assert "It is unknown what was written" in message and KEEP in message
    assert "`tan probe identify`" in message and "do not flash again" in message
    assert "`tan flash` writes" not in message
    assert _entry(out)["jlink"]["failedWrite"]["state"] == "unreadable"


def test_a_failed_write_line_fails_an_exit_status_of_0(tmp_path, monkeypatch):
    text = HALTED + LOADED + "Timeout while preparing target, RAMCode did not respond\n" + RESET + DONE
    fake, out = _run(tmp_path, monkeypatch, {"write_out": text})
    assert out[0] == 1 and "`Timeout while preparing target`" in _entry(out)["message"]
    assert _entry(out)["jlink"]["reset"] == "unconfirmed" and len(fake.scripts) == 2


@pytest.mark.parametrize("printed", [NOT_HALTED + LOADED, HALTED + LOADED, STOPPED_AT_HALT, ""])
def test_after_the_real_time_limit_no_new_session_starts(tmp_path, monkeypatch, printed):
    """The write runs through the real `_spawn` with a child that never ends."""
    child = tmp_path / "child.py"
    child.write_text(
        f"import sys, time\nsys.stdout.write({printed!r})\nsys.stdout.flush()\ntime.sleep(60)\n",
        encoding="utf-8")
    real, scripts = flash_cmd._spawn, []

    def spawn_jlink(_argv, script, *_a, **_k):
        scripts.append(script)
        if is_halt_check(script):
            return flash_cmd._Outcome(success=True, stdout=HALTED + DONE, returncode=0)
        return real([sys.executable, str(child)], True, 5.0)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn_jlink)
    out = _flow_d_run(tmp_path, monkeypatch)
    entry = _entry(out)
    assert out[0] == 1 and len(scripts) == 2 and "loadbin" in scripts[-1]
    assert (
        "J-Link may still be writing. Do not reset the board or switch it off, and do not start "
        "another flash until J-Link has ended.") in entry["message"]
    assert "Nothing was written" not in entry["message"] and "timed out after" in entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "unknown"
    assert entry["jlink"]["failedWrite"] == {"state": "not-read", "reset": "unknown"}


@pytest.mark.parametrize("fake, readback, good", [
    ({}, False, True),
    ({"write_out": HALTED + LOADED + END, "write_rc": 1}, False, False),
    ({"write_out": STOPPED_AT_HALT, "write_rc": 1}, False, False),
    ({"read_back": {1: b"\xff"}}, True, False),
])
def test_the_no_reset_note_only_advises_a_reset_after_a_good_write(tmp_path, monkeypatch, fake, readback, good):
    _fake, out = _run(tmp_path, monkeypatch, fake, no_reset=True, readback=readback)
    note = _entry(out)["jlink"]["resetNote"]
    assert (out[0] == 0) is good
    assert ("power-cycle when ready" in note) is good and ("rewritten MRAM" in note) is good
    if not good and "Nothing" not in _entry(out)["message"] and not readback:
        assert "No reset command is part of this run." in _entry(out)["message"]
