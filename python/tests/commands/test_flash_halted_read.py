# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a read of the board without a halt can be wrong. A difference, or a core in
lockup, is only believed after a second read with the core halted. Measured on the M55-HE of an
E1M-AEN803 with J-Link V10.16: DHCSR 02190001, and 674 words read as 0."""
from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import parse
from tests.commands.flow_d_transcripts import DONE, is_halted_read
from tests.commands.test_flash_sector_guard import (
    APP_AT, ATOC_SECTOR, JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import _two_slices

LOCKUP, RUNS, HALTED_WORD = "02190001", "01010001", "00130003"
#: Without the boot check, which only runs after a good write without `--no-reset`.
AGAIN = ["read", "write", "compare", "halted compare"]


def _sessions(fake):
    return [k for k in fake.kinds if k != "boot"]


def _zeros(script, at):
    """The words at `at` were read as 0."""
    for name, path, address, size in parse(script):
        if name == "savebin" and address <= at < address + size:
            data = bytearray(Path(path).read_bytes())
            data[at - address : at - address + 8] = bytes(8)
            Path(path).write_bytes(data)


def _reads(monkeypatch, *, wrong_at=None, dhcsr=RUNS, halted=None, stop_at=None):
    """The first read sees `wrong_at` as 0 and shows `dhcsr`; `halted(script, text)` changes what
    the halted read shows."""
    def after(_n, script, _board, text):
        kind = _kind(script)
        if kind == "compare":
            if wrong_at is not None:
                _zeros(script, wrong_at)
            return text.replace(RUNS, dhcsr)
        if kind == "halted compare" and halted:
            return halted(script, text)
        return None

    return JLink(monkeypatch, after=after, stop_at=stop_at)


def _not_halted(_script, text):
    return text.replace(HALTED_WORD, RUNS)


def test_the_halted_read_halts_first_and_lets_the_program_run_on(tmp_path, monkeypatch):
    fake = _reads(monkeypatch, wrong_at=APP_AT)
    _flash(tmp_path, monkeypatch)
    lines = fake.scripts[-1].splitlines()
    dhcsr = "mem32 0xE000EDF0, 0x1"
    at = lines.index("connect")
    assert lines[at + 1 : at + 3] == ["h", dhcsr] and lines[-3:] == [dhcsr, "g", "exit"]
    assert not {"r", "RSetType 2"} & set(lines) and "loadbin" not in fake.scripts[-1]


@pytest.mark.parametrize("no_reset", [False, True])
@pytest.mark.parametrize("wrong_at", [APP_AT, ATOC_SECTOR, None])
def test_wrong_data_read_in_lockup_is_no_difference(tmp_path, monkeypatch, wrong_at, no_reset):
    fake = _reads(monkeypatch, wrong_at=wrong_at, dhcsr=LOCKUP)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"no_reset": no_reset})
    assert out[0] == 0 and _sessions(fake) == AGAIN
    fresh = _jlink(out)["freshReadback"]
    assert fresh["state"] == "verified" and "flash.neighbour-changed" not in _codes(out)
    assert fresh["haltedRead"]["because"] == "lockup" and fresh["haltedRead"]["halted"] is True
    assert fresh["haltedRead"]["dhcsr"] == ["0x02190001"] * 2
    assert fresh["haltedRead"]["firstTranscript"] != fresh["transcript"]
    assert _records()[0].state == "done"


def test_a_false_difference_without_lockup_is_cleared(tmp_path, monkeypatch):
    fake = _reads(monkeypatch, wrong_at=APP_AT)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _sessions(fake) == AGAIN
    assert _jlink(out)["freshReadback"]["haltedRead"]["because"] == "difference"
    assert _records()[0].state == "done"


def test_a_real_difference_is_still_a_failure(tmp_path, monkeypatch):
    def before(_n, script, board):
        if _kind(script) == "compare":
            board.poke(APP_AT, b"\0")

    fake = JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _sessions(fake) == AGAIN
    assert _jlink(out)["freshReadback"]["state"] == "differs"
    assert "0x80010000" in _message(out) and _records()[0].state == "open"


def _halt_fails(_script, _text):
    return "J-Link>h\n****** Error: Failed to halt CPU\n" + DONE


def _files_lost(script, _text):
    for name, path, _address, _size in parse(script):
        if name == "savebin":
            Path(path).unlink()


HALTED = " The core may still be halted, so that no program runs."


def _unproven(where, folder, halted="", runs=False):
    return (
        f"alif_mram_jlink[m55_hp]: J-Link reported a good write, but tan read other data at {where} "
        "and could not halt the core to read again, so the board may hold an incomplete program."
        f"{halted}{' J-Link may still be running.' if runs else ''} Any new access can make the "
        "probe restart and reset the board. Keep the board switched on "
        + ("until no JLinkExe or JLink.exe runs on the PC with the probe. Then " if runs else "and ")
        + "run the same command again. If that fails too, tan cannot repair the board: do not switch "
        f"it off, and contact Alp Lab support with {folder}.")


@pytest.mark.parametrize("no_reset", [False, True])
@pytest.mark.parametrize("halted", [_not_halted, _halt_fails, _files_lost])
@pytest.mark.parametrize("wrong_at", [0x80200000, 0x80300000])  # the first entry, and beside it
def test_other_data_without_a_halted_read_fails_the_entry(
        tmp_path, monkeypatch, wrong_at, halted, no_reset):
    """Unproven is not good: no `writeGood`, no further entry, no advice to reset."""
    _two_slices(monkeypatch)
    fake = _reads(monkeypatch, wrong_at=wrong_at, halted=halted)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"no_reset": no_reset})
    assert out[0] == 1 and _sessions(fake) == AGAIN
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert set(_codes(out)) <= {"flash.readback-failed", "flash.entry-failed"}
    (record,) = _records()
    assert record.state == "open" and not record.write_good and not record.jlink_may_run
    assert _jlink(out)["freshReadback"]["state"] == "unconfirmed"
    assert _jlink(out)["freshReadback"]["haltedRead"]["unconfirmed"] == [f"0x{wrong_at:08X}"]
    assert _jlink(out)["verification"] == "not-verified"
    said = _message(out)
    assert f"tan read other data at 0x{wrong_at:08X} and could not halt the core" in said
    assert f"contact Alp Lab support with {record.path}." in said
    for text in (said, *(i.message for i in out[2]), _jlink(out).get("resetNote", "")):
        assert "power" not in text and "tan reset" not in text
    assert "the board may hold an incomplete program after" in _message(out, 1)


@pytest.mark.parametrize("halted", [_not_halted, _halt_fails, _files_lost])
def test_a_core_in_lockup_without_a_halted_read_is_no_failure(tmp_path, monkeypatch, halted):
    """No read showed other data."""
    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _sessions(fake) == AGAIN
    issue = _issue(out, "flash.readback-fresh-unconfirmed")
    assert issue.severity == "warning" and issue.message == (
        "m55_hp: The core is in lockup, so the program that runs has crashed. J-Link reported a good "
        "write; tan could not check the chip. This is no reason to flash again.")
    (record,) = _records()
    assert record.state == "open" and record.write_good
    assert _jlink(out)["freshReadback"]["state"] == "unreachable"
    assert _jlink(out)["verification"] == "cache-verified"


def test_a_halted_read_that_did_not_end_stops_the_run(tmp_path, monkeypatch):
    _reads(monkeypatch, wrong_at=APP_AT, halted=lambda _s, text: text.replace(DONE.strip(), ""))
    out = _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert out[0] == 1 and record.jlink_may_run and not record.write_good
    assert _message(out) == _unproven("0x80010000", record.path, runs=True)


@pytest.mark.parametrize("wrong_at, dhcsr", [(APP_AT, RUNS), (None, LOCKUP)])
def test_a_halted_read_that_stops_before_the_core_runs_on_says_so(
        tmp_path, monkeypatch, wrong_at, dhcsr):
    """The output ends between `h` and `g`."""
    _reads(monkeypatch, wrong_at=wrong_at, dhcsr=dhcsr,
           halted=lambda _s, text: text.rpartition("J-Link>mem32")[0])
    out = _flash(tmp_path, monkeypatch)
    said = _message(out) if wrong_at else _issue(out, "flash.readback-fresh-unconfirmed").message
    assert HALTED in said and "J-Link may still be running" in said
    assert _jlink(out)["freshReadback"]["haltedRead"]["leftHalted"] is True


@pytest.mark.parametrize("halted, state", [(None, "matches"), (_not_halted, "unreadable")])
def test_the_read_after_a_failed_write(tmp_path, monkeypatch, halted, state):
    fake = _reads(monkeypatch, wrong_at=APP_AT, dhcsr=LOCKUP, halted=halted,
                  stop_at=lambda line: line.startswith("RSetType"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _sessions(fake) == AGAIN
    failed = _jlink(out)["failedWrite"]
    assert failed["state"] == state and failed["haltedRead"]["because"] == "lockup"
    assert _records()[0].state == ("done" if state == "matches" else "open")


# ── `--raw --readback` ──────────────────────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@pytest.mark.parametrize("first, second, ok", [
    ("wrong", "right", True), ("lockup", "right", True), ("wrong", "wrong", False),
    ("wrong", "not halted", False), ("wrong", "not ended", False), ("right", None, True)])
def test_raw_readback(tmp_path, monkeypatch, first, second, ok):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch)
    fake.blobs = blobs
    states = []

    def spawn(argv, script, *a, **k):
        if "savebin" not in script:
            return fake._spawn(argv, script, *a, **k)
        states.append(state := second if is_halted_read(script) else first)
        fake.read_back = {0: b"\0" * len(blobs[0])} if state == "wrong" else {}
        out = fake._spawn(argv, script, *a, **k)
        change = {"lockup": (RUNS, LOCKUP), "not halted": (HALTED_WORD, RUNS),
                  "not ended": (DONE.strip(), "")}.get(state)
        return dataclasses.replace(out, stdout=out.stdout.replace(*change)) if change else out

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths), readback=True)
    assert (rc == 0) == ok and states == [first] + [second] * (second is not None)
    entry = data["entries"][0]
    assert ("haltedRead" in entry["jlink"]) == (second is not None)
    if second in ("not halted", "not ended"):
        assert "tan read other data at 0x80010000 and could not halt the core" in entry["message"]
        assert entry["jlink"]["verification"] == "not-verified"
        assert ("J-Link may still be running" in entry["message"]) == (second == "not ended")
        assert [i.code for i in issues] == ["flash.readback-failed"]
