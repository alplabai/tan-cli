# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the halt check before a Flow D write, and what tan does and says when a write
may have started. No hardware: `_spawn_jlink` is a fake."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, RESET, STOPPED_AT_HALT, is_halt_check,
)
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_flow_d_report import _codes, _run

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
KEEP = "Do not reset the board or switch it off"
WAIT = "do not start another flash until J-Link has ended"
ASK = "`tan probe identify --attach --core m55_hp`"
ARMED = (
    '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", atoc: atoc.bin, '
    'atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true, '
    'expect_dpidr: "0x4C013477", jlink_device: Cortex-M55}'
)
DP = "Found SW-DP with ID 0x4C013477\n"
END = "\nScript processing completed.\n"
HALT_CHECK = [
    "si SWD", "speed 4000", "device PART_PROFILE", "connect", "h", "mem32 0xE000EDF0, 0x1", "exit"]
_O = flash_cmd._Outcome
GOOD_CHECK = _O(success=True, stdout=HALTED + DONE, returncode=0)
GOOD_WRITE = _O(success=True, stdout=HALTED + LOADED + RESET + DONE, returncode=0)


def _timed_out(text):
    return _O(success=False, stderr=text + "timed out after 60s and was killed\n", timed_out=True)


def _entry(out, n=0):
    return out[1]["entries"][n]


def _sessions(tmp_path, monkeypatch, *, id_check=_O(success=True, stdout=DP + DONE, returncode=0),
              halt=GOOD_CHECK, write=GOOD_WRITE,
              read=_O(success=False, stdout="Cannot connect to target." + END, returncode=1), **kw):
    """`([(kind, script), ...], what _run returned)`, with one given outcome per session kind."""
    seen: list[tuple[str, str]] = []

    def spawn(_argv, script, *_a, **_k):
        if is_halt_check(script):
            kind, outcome = "halt", halt
        elif "loadbin" in script:
            kind, outcome = "write", write
        elif "savebin" in script:
            kind, outcome = "read", read
        else:
            kind, outcome = "id", id_check
        seen.append((kind, script))
        return outcome

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    return seen, _flow_d_run(tmp_path, monkeypatch, **kw)


def _kinds(seen):
    return [kind for kind, _script in seen]


# ── before the write ────────────────────────────────────────────────────────


def test_the_halt_check_is_a_session_of_its_own_on_the_device_of_the_write(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch)
    assert out[0] == 0 and len(fake.scripts) == 1
    assert [s.splitlines() for s in fake.halt_checks] == [HALT_CHECK]
    jlink = _entry(out)["jlink"]
    assert jlink["haltCheck"].pop("transcriptPath")
    assert jlink["haltCheck"] == {"halted": True, "dhcsr": "0x00130003", "ended": True}
    assert jlink["haltBeforeWrite"]["halted"] is True and "failedWrite" not in jlink


def test_an_armed_run_reads_the_id_first_and_halts_nothing_there(tmp_path, monkeypatch):
    """`jlink_device` (`Cortex-M55`) can attach to the HP while the write uses the HE."""
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True)
    assert out[0] == 0 and _kinds(seen) == ["id", "halt", "write"]
    assert seen[0][1].splitlines() == [
        "si SWD", "speed 4000", "device Cortex-M55", "connect", "exit"]
    assert seen[1][1].splitlines() == HALT_CHECK


def test_a_wrong_board_is_never_halted(tmp_path, monkeypatch):
    other = _O(success=True, stdout=DP.replace("0x4C013477", "0x0BE12477") + DONE, returncode=0)
    seen, out = _sessions(tmp_path, monkeypatch, id_check=other, flash_args=ARMED, real_preflight=True)
    assert _kinds(seen) == ["id"] and "0x0BE12477" in _entry(out)["message"]


@pytest.mark.parametrize("text, rc, value", [
    (NOT_HALTED + DONE, 0, "0x00110003"),       # V9.74
    (STOPPED_AT_HALT, 1, None),                  # V10.16
    (HALTED.replace("00130003", "FFFFFFFF") + DONE, 0, "0xFFFFFFFF"),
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
    _asks_the_board(message, entry["jlink"]["haltCheck"]["transcriptPath"])


def _asks_the_board(message, transcript):
    """The last step has no dead end: the attach, its risk, and who to ask with what."""
    assert ASK in message and "`tan probe identify`" not in message
    assert message.index(ASK) < message.index("may pulse the reset")
    assert "keep it switched on and contact Alp Lab support" in message
    assert transcript and message.rstrip(".").endswith(transcript)


@pytest.mark.parametrize("halt, why", [
    (_O(success=False, stdout=HALTED + DONE, returncode=1), "exit status 1"),
    (_O(success=False, stdout=HALTED + DONE, returncode=139), "exit status 139"),
])
def test_a_failed_check_proves_nothing(tmp_path, monkeypatch, halt, why):
    seen, out = _sessions(tmp_path, monkeypatch, halt=halt)
    entry = _entry(out)
    assert out[0] == 1 and _kinds(seen) == ["halt"] and why in entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"


@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("halt, why", [
    (_timed_out(HALTED + "J-Link>exit\n"), "time limit"),
    (_timed_out(NOT_HALTED), "time limit"),
    (_O(success=True, stdout=HALTED, returncode=0), "has no end"),
    (_O(success=True, stdout="", returncode=0), "has no end"),
    (_O(success=False, stdout=HALTED, stderr="Connection to host closed.\n", returncode=255),
     "has no end"),
])
def test_a_check_that_may_still_run_stops_everything(tmp_path, monkeypatch, armed, halt, why):
    kw = {"flash_args": ARMED, "real_preflight": True} if armed else {}
    seen, out = _sessions(tmp_path, monkeypatch, halt=halt, **kw)
    entry = _entry(out)
    assert out[0] == 1 and _kinds(seen)[-1] == "halt" and "write" not in _kinds(seen)
    message = entry["message"]
    assert why in message and "Nothing was written in this run." in message
    assert "may still be running and may hold the core" in message
    assert KEEP in message and WAIT in message
    assert "same command" not in message and "`tan reset`" not in message
    _asks_the_board(message, entry["jlink"]["haltCheck"]["transcriptPath"])


# ── after a failed write ────────────────────────────────────────────────────


def test_the_core_stopped_halting_between_the_check_and_the_write(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": STOPPED_AT_HALT, "write_rc": 1})
    entry = _entry(out)
    assert out[0] == 1 and "Nothing was written in this run." in entry["message"]
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert entry["jlink"]["reset"] == "not-reached"
    assert len(fake.scripts) == 1  # nothing to read back


@pytest.mark.parametrize("tail, rc, sent, reset", [
    (RESET + DONE, 0, "The reset at the end was already sent.", "unconfirmed"),
    (END, 1, "The reset at the end was not sent.", "not-reached"),
])
def test_an_unhalted_write_says_so_and_whether_the_reset_was_sent(
        tmp_path, monkeypatch, tail, rc, sent, reset):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": NOT_HALTED + LOADED + tail, "write_rc": rc})
    message = _entry(out)["message"]
    assert out[0] == 1 and "not proven halted" in message and "sent the write anyway" in message
    assert sent in message and "The data is on the board" in message
    assert _entry(out)["jlink"]["reset"] == reset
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
    assert (
        "tan read other data at 0x8057F5B0 (0x80010000: equal to the image); the board may not "
        "hold the new image.") in message
    assert "does not hold" not in message
    assert "neither the old nor the new program completely" in message
    assert message.index(KEEP) < message.index("`tan flash` writes it again")
    assert entry["jlink"]["failedWrite"]["state"] == "differs"


@pytest.mark.parametrize("fake", [{"fresh_rc": 1}, {"fresh_back": {0: b"", 1: b""}}])
def test_an_unreadable_board_is_unknown_and_is_not_flashed_again(tmp_path, monkeypatch, fake):
    _fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, **fake})
    jlink, message = _entry(out)["jlink"], _entry(out)["message"]
    assert "It is unknown what was written" in message and KEEP in message
    assert "do not flash again" in message and "`tan flash` writes" not in message
    _asks_the_board(message, jlink["transcriptPath"])
    assert jlink["failedWrite"]["state"] == "unreadable"


def test_a_read_back_that_runs_into_the_time_limit_says_so(tmp_path, monkeypatch):
    seen, out = _sessions(
        tmp_path, monkeypatch, read=_timed_out(""),
        write=_O(success=False, stdout=HALTED + LOADED + END, returncode=1))
    assert _kinds(seen) == ["halt", "write", "read"]
    assert "J-Link may still be running" in _entry(out)["message"] and WAIT in _entry(out)["message"]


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
            return GOOD_CHECK
        return real([sys.executable, str(child)], True, 5.0)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn_jlink)
    out = _flow_d_run(tmp_path, monkeypatch)
    entry = _entry(out)
    assert out[0] == 1 and len(scripts) == 2 and "loadbin" in scripts[-1]
    _still_writing(entry)
    assert "timed out after" in entry["message"]


def _still_writing(entry):
    message, jlink = entry["message"], entry["jlink"]
    assert "J-Link may still be writing." in message and KEEP in message and WAIT in message
    assert "Nothing was written" not in message and "writes it again" not in message
    _asks_the_board(message, jlink["transcriptPath"])
    assert jlink["haltBeforeWrite"]["written"] == "unknown"
    assert jlink["failedWrite"] == {"state": "not-read", "reset": "unknown"}
    assert jlink["reset"] == "unconfirmed"  # the same answer as `failedWrite.reset`


@pytest.mark.parametrize("printed", ["", "J-Link>loadbin a.bin 0x1, noreset\n", LOADED])
def test_a_lost_connection_is_treated_as_a_time_limit(tmp_path, monkeypatch, printed):
    """The remote J-Link may still write: no last line, and no exit status of a crash."""
    seen, out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout=HALTED + printed, returncode=255,
        stderr="Connection to host closed by remote host.\n"))
    assert out[0] == 1 and _kinds(seen) == ["halt", "write"]
    assert "J-Link's output has no end" in _entry(out)["message"]
    _still_writing(_entry(out))


def test_after_a_crash_of_j_link_the_board_is_read(tmp_path, monkeypatch):
    seen, _out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout=HALTED + LOADED, returncode=139))
    assert _kinds(seen) == ["halt", "write", "read"]


# ── the entries after it ────────────────────────────────────────────────────


def _two_slices(monkeypatch):
    """Add a second Flow D slice, `m55_he`, to the manifest that `_flow_d_run` writes."""
    real = Path.write_text

    def write_text(self, text, *a, **k):
        if self.name == "system-manifest.yaml":
            one = re.search(r"(- \{core_id: m55_hp.*?\}\})\n", text, re.S)[1]
            two = one.replace("m55_hp", "m55_he").replace("0x80010000", "0x80200000")
            text = text.replace(one, one + "\n" + two.replace("0x8057F5B0", "0x80300000"))
        return real(self, text, *a, **k)

    monkeypatch.setattr(Path, "write_text", write_text)


@pytest.mark.parametrize("outcomes, kinds", [
    ({"write": _timed_out(HALTED + LOADED)}, ["halt", "write"]),
    ({"halt": _timed_out(HALTED)}, ["halt"]),
    ({"write": _O(success=False, stdout=HALTED + LOADED, returncode=255)}, ["halt", "write"]),
    ({"write": _O(success=False, stdout=HALTED + LOADED + END, returncode=1),
      "read": _timed_out("")}, ["halt", "write", "read"]),
])
def test_no_further_entry_starts_while_j_link_may_run(tmp_path, monkeypatch, outcomes, kinds):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, **outcomes)
    assert out[0] == 1 and _kinds(seen) == kinds
    assert [e["id"] for e in out[1]["entries"]] == ["m55_he", "m55_hp"]
    assert _entry(out)["status"] == "failed"
    rest = _entry(out, 1)
    assert rest["status"] == "skipped" and rest["rc"] == -1
    assert rest["message"] == (
        "m55_hp: not started, nothing was written for it: J-Link may still be running for m55_he. "
        "Flash it after J-Link has ended.")
    assert any(i.severity == "error" and i.message == rest["message"] for i in out[2])
    assert rest["message"] in out[3] and "flash: 2 failure(s)." in out[3]


def test_a_time_limit_in_the_id_check_stops_the_run_too(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, id_check=_timed_out(""), flash_args=ARMED,
                          real_preflight=True)
    assert out[0] == 1 and _kinds(seen) == ["id"] and _entry(out, 1)["status"] == "skipped"


def test_a_time_limit_after_a_good_write_keeps_it_good_and_stops_the_rest(tmp_path, monkeypatch):
    """The read-only check of the reset ran into the time limit."""
    _two_slices(monkeypatch)
    seen, out = _sessions(
        tmp_path, monkeypatch, id_check=_timed_out(""), write=_O(
            success=True, returncode=0,
            stdout=HALTED + LOADED + RESET + "****** Error: Failed to halt CPU.\n" + DONE))
    assert _kinds(seen) == ["halt", "write", "id"]  # "id": also the check of the reset
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "skipped"] and out[0] == 1


def test_after_an_ordinary_failure_the_next_entry_runs(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout=STOPPED_AT_HALT, returncode=1))
    assert _kinds(seen) == ["halt", "write"] * 2 and _entry(out, 1)["status"] == "failed"


# ── a good write ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["v974", "v1016"])
def test_the_recorded_good_writes_stay_good(tmp_path, monkeypatch, version):
    text = (FIXTURES / f"jlink_flowd_write_m55_he_{version}.txt").read_text(encoding="utf-8")
    asleep = (FIXTURES / "jlink_halt_asleep_m55_he_v1016.txt").read_text(encoding="utf-8")
    _fake, out = _run(tmp_path, monkeypatch, {"write_out": text, "halt_out": asleep})
    entry = _entry(out)
    assert out[0] == 0 and entry["status"] == "ok" and "failedWrite" not in entry["jlink"]
    assert entry["jlink"]["reset"] == "unconfirmed"
    said = "J-Link sent the pin reset but could not reach the core afterwards"
    assert f"cache-verified; {said}; this is usual on this module" in entry["message"]
    note = next(i for i in out[2] if i.code == "flash.jlink-reset-unconfirmed")
    assert note.severity == "info" and said in note.message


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
