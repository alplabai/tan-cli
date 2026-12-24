# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a read of the board without a halt can be wrong. A difference, or a core in
lockup, is only believed after a second read with the core halted. Measured on the M55-HE of an
E1M-AEN803 with J-Link V10.16: DHCSR 02190001, and 674 words read as 0."""
from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_sector_guard
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import parse
from tests.commands.flow_d_transcripts import DONE, LOADED, STOPPED_AT_HALT, is_halted_read
from tests.commands.flow_d_transcripts import HALTED as HALTED_TEXT
from tests.commands.test_flash_sector_guard import (
    APP_AT, ATOC_SECTOR, JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import _two_slices

LOCKUP, RUNS, HALTED_WORD = "02190001", "01010001", "00130003"
#: Without the boot check, which only runs after a good write without `--no-reset`.
AGAIN = ["read", "write", "compare", "halted compare"]
#: The halt failed in every one.
THREE_TIMES = AGAIN + ["halted compare"] * 2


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
    halts = halted is _files_lost  # then only the files are missing, and the halt is good
    assert out[0] == 1 and _sessions(fake) == (AGAIN if halts else THREE_TIMES)
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert set(_codes(out)) <= {
        "flash.readback-failed", "flash.entry-failed", "flash.session-retried"}
    (record,) = _records()
    assert record.state == "open" and not record.write_good and not record.jlink_may_run
    assert _jlink(out)["freshReadback"]["state"] == "unconfirmed"
    assert _jlink(out)["freshReadback"]["haltedRead"]["unconfirmed"] == [f"0x{wrong_at:08X}"]
    assert _jlink(out)["verification"] == "not-verified"
    said = _message(out)
    if halts:
        assert f"tan read other data at 0x{wrong_at:08X} and could not halt the core" in said
        assert f"contact Alp Lab support with {record.path}." in said
        assert "the board may hold an incomplete program after" in _message(out, 1)
    else:
        assert f"a read found other data at 0x{wrong_at:08X}" in said and str(record.path) in said
        assert "incomplete" not in said + _message(out, 1)
        assert "the core was not proven to halt for" in _message(out, 1)
    for text in (said, *(i.message for i in out[2]), _jlink(out).get("resetNote", "")):
        assert "power" not in text and "tan reset" not in text


# ── a program that locks up right after every reset ─────────────────────────


def _crash_loop(monkeypatch, failed_halts, *, wrong_at=APP_AT, before=None):
    """Measured on an E1M-AEN803: DHCSR changes between 03190001 and 03110001, and a halt fails now
    and then. The boot check sees the good moment."""
    left = [STOPPED_AT_HALT] * failed_halts

    def after(_n, script, _board, text):
        kind = _kind(script)
        if kind == "boot":
            return text.replace(RUNS, "03110001")
        if kind == "compare":
            if wrong_at is not None:
                _zeros(script, wrong_at)
            return text.replace(RUNS, "03190001", 1).replace(RUNS, "03110001")
        return left.pop() if kind == "halted compare" and left else None

    return JLink(monkeypatch, after=after, before=before)


@pytest.mark.parametrize("failed_halts", [0, 1, 2])
def test_a_failed_halt_is_tried_again(tmp_path, monkeypatch, failed_halts):
    fake = _crash_loop(monkeypatch, failed_halts)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _sessions(fake) == AGAIN + ["halted compare"] * failed_halts
    jlink = _jlink(out)
    assert jlink["freshReadback"]["state"] == "verified" and _records()[0].state == "done"
    assert jlink["freshReadback"]["haltedRead"]["tries"] == failed_halts + 1
    retries = jlink.get("sessionRetries", [])
    assert [(r["session"], r["reason"]) for r in retries] == [
        ("read-back", "the core could not be halted")] * failed_halts
    logs = {r["transcript"] for r in retries} | {jlink["freshReadback"]["transcript"]}
    assert len(logs) == failed_halts + 1 and all(Path(p).is_file() for p in logs)
    if not failed_halts:
        assert "flash.session-retried" not in _codes(out)
        return
    assert _issue(out, "flash.session-retried").message == (
        "m55_hp: The core did not halt at first; tan tried the check "
        f"{'1 more time' if failed_halts == 1 else '2 more times'}. Nothing was written by that.")


def test_a_core_that_never_halts_is_not_checked(tmp_path, monkeypatch):
    fake = _crash_loop(monkeypatch, 3)
    out = _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert out[0] == 1 and _sessions(fake) == THREE_TIMES and fake.kinds.count("write") == 1
    assert _codes(out) == ["flash.readback-failed", "flash.session-retried"]
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: J-Link reported a good write; tan could not check the chip: a read "
        "found other data at 0x80010000, but such a read can be wrong while the core runs, and the "
        "core could not be halted for a second read (3 tries). The core was in lockup, so the "
        "program that runs has crashed. Keep the board switched on and run the same command again. "
        f"If that fails again, contact Alp Lab support with {record.path}.")
    assert (record.state, record.write_good, record.jlink_may_run) == ("open", False, False)
    assert len(_jlink(out)["sessionRetries"]) == 2


@pytest.mark.parametrize("wrong_tries", [(1, 2, 3), (1,), (3,)])
def test_other_data_in_a_later_read_without_a_halt_fails_the_entry(
        tmp_path, monkeypatch, wrong_tries):
    """The first read found the right data, and only the core in lockup."""
    tries = []

    def halted(script, text):
        tries.append(script)
        if len(tries) in wrong_tries:
            _zeros(script, APP_AT)
        return _not_halted(script, text)

    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    (record,) = _records()
    assert out[0] == 1 and _sessions(fake) == THREE_TIMES
    assert _codes(out) == ["flash.readback-failed", "flash.session-retried"]
    assert "a read found other data at 0x80010000, but such a read can be wrong" in _message(out)
    assert _jlink(out)["freshReadback"]["haltedRead"]["unconfirmed"] == ["0x80010000"]
    assert (record.state, record.write_good) == ("open", False)


def test_a_halted_read_with_other_data_is_not_repeated(tmp_path, monkeypatch):
    def before(_n, script, board):
        if _kind(script) == "compare":
            board.poke(APP_AT, b"\0")

    fake = _crash_loop(monkeypatch, 0, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _sessions(fake) == AGAIN
    assert _codes(out) == ["flash.readback-mismatch"]


@pytest.mark.parametrize("wrong_at", [APP_AT, None])
def test_a_core_in_lockup_does_not_run_normally(tmp_path, monkeypatch, wrong_at):
    _crash_loop(monkeypatch, 0, wrong_at=wrong_at)
    out = _flash(tmp_path, monkeypatch)
    jlink = _jlink(out)
    assert out[0] == 0 and jlink["bootProbe"]["dhcsr"] == "0x03110001"
    assert (jlink["reset"], jlink["coreRunning"], jlink["coreState"]) == (
        "pin-reset", False, "locked-up")
    crashed = ("DHCSR was 0x03190001, S_LOCKUP set: the core was in lockup, so the program that runs "
               "has crashed")
    assert jlink["resetNote"] == f"A reset happened, but {crashed}."
    assert crashed in _message(out)
    issue = _issue(out, "flash.program-crashed")
    assert issue.severity == "warning" and issue.message == (
        "m55_hp: The new program is complete in the flash, but the core is in lockup, so the program "
        "that runs has crashed. This is no reason to flash the same program again.")


def test_a_lockup_that_only_the_boot_check_saw_is_a_crash(tmp_path, monkeypatch):
    """Measured: the boot check read 0x03190001, and both later reads 0x03110001."""
    JLink(monkeypatch, after=lambda _n, script, _board, text: text.replace(
        RUNS, "03190001" if _kind(script) == "boot" else "03110001"))
    out = _flash(tmp_path, monkeypatch)
    jlink = _jlink(out)
    assert out[0] == 0 and (jlink["coreState"], jlink["coreRunning"]) == ("locked-up", False)
    assert "flash.program-crashed" in _codes(out)


def test_a_lockup_before_the_reset_took_effect_is_no_crash(tmp_path, monkeypatch):
    """The first read of the boot check still sees the previous program."""
    JLink(monkeypatch, after=lambda _n, script, _board, text: text.replace(
        RUNS, "01190001", 1) if _kind(script) == "boot" else None)
    out = _flash(tmp_path, monkeypatch)
    jlink = _jlink(out)
    assert out[0] == 0 and "coreState" not in jlink and _codes(out) == []
    assert (jlink["bootProbe"]["dhcsr"], jlink["bootProbe"]["dhcsrEnd"]) == (
        "0x01190001", f"0x{RUNS}")


@pytest.mark.parametrize("on_stderr", [True, False])
def test_the_reason_is_what_jlink_said_and_not_the_count_of_a_wrapper(
        tmp_path, monkeypatch, on_stderr):
    real = flash_cmd._execute

    def execute(plan, *args, **kw):
        outcome = real(plan, *args, **kw)
        if _kind(plan.jlink_script or "") != "compare":
            return outcome
        said, count = "Could not connect to the target.\n" + DONE, "TAN_JLINK_STARTS=1\n"
        return dataclasses.replace(
            outcome, success=False, returncode=1, stdout=said if on_stderr else count + said,
            stderr=count if on_stderr else "")

    JLink(monkeypatch)
    monkeypatch.setattr(flash_cmd, "_execute", execute)
    fresh = _jlink(_flash(tmp_path, monkeypatch))["freshReadback"]
    assert "Could not connect to the target." in fresh["reason"]
    assert "TAN_JLINK_STARTS" not in fresh["reason"]


@pytest.mark.parametrize("runs, said", [
    ("new", True), ("unknown", True), (None, True), ("other", False)])
def test_a_crash_of_the_previous_program_is_not_one_of_the_new(runs, said):
    entry = SimpleNamespace(id="m55_hp", method="mram_raw", extra={"jlink": {
        "coreState": "locked-up", "runningProgram": runs, "freshReadback": {"state": "verified"}}})
    codes = [i.code for i in flash_sector_guard.notes(entry, [])]
    assert codes == ["flash.program-crashed"] * said


@pytest.mark.parametrize("words, state", [
    (("03110001", "03110001"), "reset-again"),  # a read clears S_RESET_ST
    (("03110001", "01110001"), None), (("01110001", "FFFFFFFF"), None),
    (("FFFFFFFF", "03110001"), None)])  # the first real value
def test_a_new_reset_between_two_reads(tmp_path, monkeypatch, words, state):
    def after(_n, script, _board, text):
        if _kind(script) == "boot":
            return text.replace(RUNS, "03110001", 1)
        if _kind(script) == "compare":
            return text.replace(RUNS, words[0], 1).replace(RUNS, words[1])
        return None

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    jlink = _jlink(out)
    assert jlink.get("coreState") == state and jlink["coreRunning"] is True
    assert "flash.program-crashed" not in _codes(out)
    assert ("so the program may keep restarting, or it wakes from a deep sleep." in
            jlink["resetNote"]) is (state is not None)
    assert ("the core runs" in jlink["resetNote"]) is (state is None)


@pytest.mark.parametrize("halted", [_not_halted, _halt_fails, _files_lost])
def test_a_core_in_lockup_without_a_halted_read_is_no_failure(tmp_path, monkeypatch, halted):
    """No read showed other data."""
    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0
    assert _sessions(fake) == (AGAIN if halted is _files_lost else THREE_TIMES)
    issue = _issue(out, "flash.readback-fresh-unconfirmed")
    assert issue.severity == "warning" and issue.message == (
        "m55_hp: The core is in lockup, so the program that runs has crashed. J-Link reported a good "
        "write; tan could not check the chip. This is no reason to flash again.")
    (record,) = _records()
    assert record.state == "open" and record.write_good
    assert _jlink(out)["freshReadback"]["state"] == "unreachable"
    assert _jlink(out)["verification"] == "cache-verified"


@pytest.mark.parametrize("complete, runs", [(False, False), (False, True), (True, False)])
def test_a_core_in_lockup_without_a_complete_read_can_come_from_a_bad_write(
        tmp_path, monkeypatch, complete, runs):
    """The first read is short. `complete`: a read without a proven halt is not."""
    def after(_n, script, _board, text):
        if _kind(script) == "compare":
            _files_lost(script, text)
            return text.replace(RUNS, LOCKUP)
        if _kind(script) == "halted compare":
            if not complete:
                _files_lost(script, text)
            text = _not_halted(script, text)
            return text.replace(DONE.strip(), "") if runs else text
        return None

    JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    issue = _issue(out, "flash.readback-fresh-unconfirmed")
    assert issue.severity == "warning"
    assert ("This is no reason to flash again." in issue.message) is complete
    if not complete:
        assert issue.message == (
            "m55_hp: The core is in lockup, so the program that runs has crashed. J-Link reported a "
            "good write, but tan could not read the board completely, so a bad write can be the "
            "cause." + (" J-Link may still be running." if runs else "")
            + " Keep the board switched on " + (
                "until no JLinkExe or JLink.exe runs on the PC with the probe. Then" if runs
                else "and")
            + " run the same command again. If the program still crashes then, check the program.")


@pytest.mark.parametrize("at, where", [(APP_AT, "0x80010000"), (ATOC_SECTOR, "0x8057C000")])
@pytest.mark.parametrize("halted, codes", [
    ("empty", ["flash.readback-failed"]), ("good", []), ("short", None)])
def test_the_part_of_a_short_read_that_arrived_is_compared(
        tmp_path, monkeypatch, at, where, halted, codes):
    """64 bytes arrived, and their start is wrong: in the image, or beside it."""
    def after(_n, script, _board, text):
        kind = _kind(script)
        if kind == "halted compare" and halted == "empty":
            _files_lost(script, text)
        elif kind == "compare" or (kind == "halted compare" and halted == "short"):
            for name, path, address, _size in parse(script):
                if name == "savebin" and address == at:
                    Path(path).write_bytes(bytes(8) + Path(path).read_bytes()[8:64])

    fake = JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    fresh = _jlink(out)["freshReadback"]
    assert _sessions(fake) == AGAIN and fresh["haltedRead"]["because"] == "difference"
    assert out[0] == (0 if halted == "good" else 1)
    assert _records()[0].state == ("done" if halted == "good" else "open")
    if codes is not None:
        assert _codes(out) == codes
    if halted == "empty":
        assert fresh["state"] == "unconfirmed" and not _records()[0].write_good
        assert fresh["haltedRead"]["unconfirmed"] == [where]


def test_a_short_read_with_the_right_start_is_no_difference(tmp_path, monkeypatch):
    def after(_n, script, _board, _text):
        if _kind(script) == "compare":
            for name, path, _address, _size in parse(script):
                if name == "savebin":
                    Path(path).write_bytes(Path(path).read_bytes()[:64])

    fake = JLink(monkeypatch, after=after)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _sessions(fake) == ["read", "write", "compare"]
    assert _jlink(out)["freshReadback"]["state"] == "unreachable"
    said = _issue(out, "flash.readback-fresh-unconfirmed").message
    assert said.endswith("A program that sleeps can cause this. This alone is no reason to flash again.")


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
    assert out[0] == 1 and _sessions(fake) == (THREE_TIMES if halted else AGAIN)
    assert ("could not be halted" in _message(out)) is False  # the write itself failed
    assert len(_jlink(out).get("sessionRetries", ())) == (2 if halted else 0)
    failed = _jlink(out)["failedWrite"]
    assert failed["state"] == state and failed["haltedRead"]["because"] == "lockup"
    assert _records()[0].state == ("done" if state == "matches" else "open")


# ── `--raw` ─────────────────────────────────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_a_repeated_read_after_a_failed_raw_write_is_reported(tmp_path, monkeypatch):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(
        monkeypatch, write_rc=1, write_out=HALTED_TEXT + LOADED + "Verify failed\n" + DONE,
        read_back={1: b"\xff" * raw.SECTOR})
    fake.blobs, spawn = blobs, fake._spawn

    def no_halt(argv, script, *a, **k):
        out = spawn(argv, script, *a, **k)
        return dataclasses.replace(out, stdout=out.stdout.replace(HALTED_WORD, "03110001")) if (
            is_halted_read(script)) else out

    jlink_double.put(monkeypatch, no_halt)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    assert rc == 1 and len(data["entries"][0]["jlink"]["sessionRetries"]) == 2
    assert "flash.session-retried" in [i.code for i in issues]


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

    jlink_double.put(monkeypatch, spawn)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths), readback=True)
    tries = 0 if second is None else 3 if second == "not halted" else 1
    assert (rc == 0) == ok and states == [first] + [second] * tries
    entry = data["entries"][0]
    assert ("haltedRead" in entry["jlink"]) == (second is not None)
    if second == "not halted":
        assert "the core could not be halted for a second read (3 tries)" in entry["message"]
        assert "incomplete" not in entry["message"]
        assert [i.code for i in issues] == ["flash.readback-failed", "flash.session-retried"]
    if second == "not ended":
        assert "tan read other data at 0x80010000 and could not halt the core" in entry["message"]
        assert "J-Link may still be running" in entry["message"]
        assert [i.code for i in issues] == ["flash.readback-failed"]
    if tries:
        assert entry["jlink"]["verification"] == ("readback-verified" if ok else "not-verified")
