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

LOCKUP, RUNS, HALTED_WORD = "02190001", "01010001", "00130003"
AGAIN = ["read", "write", "compare", "halted compare"]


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
    assert out[0] == 0 and fake.kinds == AGAIN
    fresh = _jlink(out)["freshReadback"]
    assert fresh["state"] == "verified" and "flash.neighbour-changed" not in _codes(out)
    assert fresh["haltedRead"]["because"] == "lockup" and fresh["haltedRead"]["halted"] is True
    assert fresh["haltedRead"]["dhcsr"] == ["0x02190001"] * 2
    assert fresh["haltedRead"]["firstTranscript"] != fresh["transcript"]
    assert _records()[0].state == "done"


def test_a_false_difference_without_lockup_is_cleared(tmp_path, monkeypatch):
    fake = _reads(monkeypatch, wrong_at=APP_AT)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == AGAIN
    assert _jlink(out)["freshReadback"]["haltedRead"]["because"] == "difference"
    assert _records()[0].state == "done"


def test_a_real_difference_is_still_a_failure(tmp_path, monkeypatch):
    def before(_n, script, board):
        if _kind(script) == "compare":
            board.poke(APP_AT, b"\0")

    fake = JLink(monkeypatch, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == AGAIN
    assert _jlink(out)["freshReadback"]["state"] == "differs"
    assert "0x80010000" in _message(out) and _records()[0].state == "open"


def _halt_fails(_script, _text):
    return "J-Link>h\n****** Error: Failed to halt CPU\n" + DONE


def _files_lost(script, _text):
    for name, path, _address, _size in parse(script):
        if name == "savebin":
            Path(path).unlink()


@pytest.mark.parametrize("halted", [_not_halted, _halt_fails, _files_lost])
@pytest.mark.parametrize("wrong_at, dhcsr, said", [
    (APP_AT, RUNS, "it read other data at 0x80010000"),
    (ATOC_SECTOR, RUNS, "it read other data at 0x8057C000"),
    (None, LOCKUP, "the core was in lockup")])
def test_without_a_halted_read_tan_says_it_could_not_check(
        tmp_path, monkeypatch, wrong_at, dhcsr, said, halted):
    fake = _reads(monkeypatch, wrong_at=wrong_at, dhcsr=dhcsr, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == AGAIN
    issue = _issue(out, "flash.readback-fresh-unconfirmed")
    assert "tan could not check the chip" in issue.message and said in issue.message
    (record,) = _records()
    assert record.state == "open" and record.write_good
    assert (f"from before the write is in {record.path}" in issue.message) == (
        wrong_at == ATOC_SECTOR)
    assert _jlink(out)["freshReadback"]["state"] == "unreachable"
    assert _jlink(out)["verification"] != "readback-verified"
    assert "flash.neighbour-changed" not in _codes(out)


def test_a_halted_read_that_did_not_end_stops_the_run(tmp_path, monkeypatch):
    _reads(monkeypatch, wrong_at=APP_AT, halted=lambda _s, text: text.replace(DONE.strip(), ""))
    out = _flash(tmp_path, monkeypatch)
    assert "J-Link may still be running" in _issue(
        out, "flash.readback-fresh-unconfirmed").message
    assert _records()[0].jlink_may_run


@pytest.mark.parametrize("halted, state", [(None, "matches"), (_not_halted, "unreadable")])
def test_the_read_after_a_failed_write(tmp_path, monkeypatch, halted, state):
    fake = _reads(monkeypatch, wrong_at=APP_AT, dhcsr=LOCKUP, halted=halted,
                  stop_at=lambda line: line.startswith("RSetType"))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == AGAIN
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
        assert "tan could not check the chip" in entry["message"]
        assert ("J-Link may still be running" in entry["message"]) == (second == "not ended")
        assert [i.code for i in issues] == ["flash.readback-failed"]
