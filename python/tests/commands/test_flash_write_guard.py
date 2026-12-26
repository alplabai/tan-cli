# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the halt check before a Flow D write, and what tan does and says when a write
may have started. No hardware: J-Link is a fake (`jlink_double`)."""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tests.commands import jlink_double
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, RESET, STOPPED_AT_HALT, is_halt_check,
)
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_flow_d_report import A, C, FakeJlink, _codes, _probes, _run

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
AGAIN = (
    "run the same command again. If that fails too, tan cannot repair the board: do not switch it "
    "off, and contact Alp Lab support with {}.")
#: What tan says while the board may hold an incomplete program; with J-Link still running, too.
KEEP = "Any new access can make the probe restart and reset the board. Keep the board switched on"
RETRY = f"{KEEP} and {AGAIN}"
WAIT = f"{KEEP} until no JLinkExe or JLink.exe runs on the PC with the probe. Then {AGAIN}"
NOT_HALTING = (
    ", so tan wrote nothing for this entry. If every earlier flash ended without an error, run "
    "`tan reset` and then the same command again at once. If not, or if that does not help, keep "
    "the board switched on and contact Alp Lab support with {}.")
INCOMPLETE = "so the board may hold an incomplete program."
ARMED = (
    '{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", atoc: atoc.bin, '
    'atoc_address: "0x8057F5B0", confirm: true, atoc_unqueryable: true, '
    'expect_dpidr: "0x4C013477", jlink_device: Cortex-M55}'
)
DP = "Found SW-DP with ID 0x4C013477\n"
END = "\nScript processing completed.\n"
HALT_CHECK = [
    "si SWD", "speed 4000", "device PART_PROFILE", "connect", "h", "mem32 0xE000EDF0, 0x1",
    "savebin 0x80010000 0x4000", "savebin 0x8057C000 0x4000", "mem32 0xE000EDF0, 0x1",
    "mem32 0xE001E014, 0x1", "exit"]
_O = flash_cmd._Outcome
GOOD_CHECK = _O(success=True, stdout=DP + HALTED + DONE, returncode=0)  # `connect` prints the ID
GOOD_WRITE = _O(success=True, stdout=HALTED + LOADED + RESET + DONE, returncode=0)
#: Only the boot check reads the program counter.
PC_SAMPLES = "mem32 0xE000101C"
GOOD_BOOT = _O(success=True, stdout="E000EDF0 = 01050001\n" + DONE, returncode=0)
FAILED_WRITE = _O(success=False, stdout=HALTED + LOADED + END, returncode=1)


def _without_files(script):
    return re.sub(r"(?m)^(savebin) .+?( 0x\S+ 0x\S+)$", r"\1\2", script).splitlines()


def _timed_out(text):
    return _O(success=False, stderr=text + "timed out after 60s and was killed\n", timed_out=True)


def _entry(out, n=0):
    return out[1]["entries"][n]


def _folder(entry):
    """Where the data from before this flash is."""
    backup = entry["jlink"]["backup"]
    assert backup["state"] == "open" and Path(backup["path"]).is_dir()
    return backup["path"]


def _says(entry, text, transcript=None):
    assert entry["message"] == "alif_mram_jlink[m55_hp]: " + text.format(transcript)


def _sessions(tmp_path, monkeypatch, *, id_check=_O(success=True, stdout=DP + DONE, returncode=0),
              halt=GOOD_CHECK, write=GOOD_WRITE, boot=GOOD_BOOT,
              read=_O(success=False, stdout="Cannot connect to target." + END, returncode=1), **kw):
    """`([(kind, script), ...], what _run returned)`, with one given outcome per session kind."""
    seen: list[tuple[str, str]] = []

    def spawn(_argv, script, *_a, **_k):
        if PC_SAMPLES in script:
            kind, outcome = "boot", boot
        elif is_halt_check(script):
            kind, outcome = "halt", halt
        elif "loadbin" in script:
            kind, outcome = "write", write
        elif "savebin" in script:
            kind, outcome = "read", read
        else:
            kind = "id"
            outcome = id_check.pop(0) if isinstance(id_check, list) else id_check
        seen.append((kind, script))
        return board.answer(script, outcome)

    board = Board()
    jlink_double.put(monkeypatch, spawn)
    return seen, _flow_d_run(tmp_path, monkeypatch, **kw)


def _kinds(seen):
    return [kind for kind, _script in seen]


# ── before the write ────────────────────────────────────────────────────────


def test_the_halt_check_is_a_session_of_its_own_on_the_device_of_the_write(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch)
    assert out[0] == 0 and ["loadbin" in s for s in fake.scripts] == [True, False, False]
    assert [_without_files(s) for s in fake.halt_checks] == [HALT_CHECK]
    jlink = _entry(out)["jlink"]
    assert jlink["haltCheck"].pop("transcriptPath")
    assert jlink["haltCheck"].pop("coreProof")  # `test_flash_core_proof.py`
    assert jlink["haltCheck"] == {
        "halted": True, "dhcsr": "0x00130003", "ended": True, "dpidr": None, "tries": 1}
    assert jlink["haltBeforeWrite"]["halted"] is True and "failedWrite" not in jlink


def test_an_armed_run_reads_the_id_first_and_halts_nothing_there(tmp_path, monkeypatch):
    """It sends no `connect`, so it cannot reset the board, and J-Link needs no device for it."""
    seen, out = _sessions(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True)
    assert out[0] == 0 and _kinds(seen) == ["id", "halt", "write", "boot", "read"]
    assert seen[0][1].splitlines() == [
        "si SWD", "speed 4000", "SWDSelect", "SWDReadDP 0", "exit"]
    assert _without_files(seen[1][1]) == HALT_CHECK
    saved = _entry(out)["jlink"]["idCheck"]
    assert saved["ended"] is True and "-id-check-" in Path(saved["transcriptPath"]).name
    assert DP in Path(saved["transcriptPath"]).read_text(encoding="utf-8")
    assert saved["dpidr"] == "0x4C013477"


WRONG_CHIP = (
    "Nothing was written for this entry: the connected chip reports the ID 0x0BE12477, but this "
    "build is for 0x4C013477. Check that the project is for this board; if several boards are "
    "connected, choose the probe with --probe-serial, or on Linux with --probe-usb-path.")
NO_BOARD = (
    "Nothing was written for this entry: the board did not answer, so tan could not read the ID of "
    "the chip. Check that the board has power and that the debug cable is connected.")
OTHER = DP.replace("0x4C013477", "0x0BE12477")
MAY_RUN = (
    " J-Link may still be running: do not start another flash until no JLinkExe or JLink.exe runs "
    "on the PC with the probe.")


@pytest.mark.parametrize("other, more", [
    (_O(success=True, stdout=OTHER + DONE, returncode=0), ""),
    (_O(success=True, stdout=OTHER, returncode=0), MAY_RUN),
    (_timed_out(OTHER), MAY_RUN),  # the time limit does not hide the cause
])
def test_a_wrong_board_is_never_halted(tmp_path, monkeypatch, other, more):
    seen, out = _sessions(tmp_path, monkeypatch, id_check=other, flash_args=ARMED, real_preflight=True)
    entry = _entry(out)
    assert _kinds(seen) == ["id"] and _codes(out[2])[0] == "flash.entry-failed"
    _says(entry, WRONG_CHIP + more)
    assert entry["jlink"]["idCheck"]["dpidr"] == "0x0BE12477"


@pytest.mark.parametrize("text", [
    "Cannot connect to target.\n",
    # A floating or unpowered SWDIO line: no chip answered.
    DP.replace("0x4C013477", "0xFFFFFFFF"), DP.replace("0x4C013477", "0x00000000"),
])
def test_an_id_that_was_never_read_is_no_wrong_board(tmp_path, monkeypatch, text):
    silent = _O(success=False, stdout=text + DONE, returncode=1)
    seen, out = _sessions(tmp_path, monkeypatch, id_check=silent, flash_args=ARMED, real_preflight=True)
    assert _kinds(seen) == ["id"]
    _says(_entry(out), NO_BOARD)
    assert _entry(out)["jlink"]["idCheck"]["dpidr"] is None


def test_a_wrong_board_after_a_good_write_speaks_of_its_own_entry(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    ids = [_O(success=True, stdout=text + DONE, returncode=0) for text in (DP, OTHER)]
    seen, out = _sessions(tmp_path, monkeypatch, id_check=ids, flash_args=ARMED, real_preflight=True,
                          read=_O(success=True, stdout=HALTED + DONE, returncode=0))
    assert out[0] == 1 and _kinds(seen) == ["id", "halt", "write", "boot", "read", "id"]
    assert _entry(out)["id"] == "m55_he" and _entry(out)["status"] == "ok"
    _says(_entry(out, 1), WRONG_CHIP)


def test_no_entry_starts_after_one_that_tan_could_not_read(tmp_path, monkeypatch):
    """tan-cli#1731: the first entry stays good, because J-Link said so."""
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch)
    first, second = _entry(out), _entry(out, 1)
    assert out[0] == 1 and _kinds(seen).count("write") == 1
    assert first["status"] == "ok" and first["jlink"]["freshReadback"]["state"] == "unreachable"
    assert "tan was stopped" not in first["jlink"]["freshReadback"]["message"]
    assert second["status"] == "skipped" and second["message"] == (
        "m55_hp: not started, nothing was written for it, because tan could not read the board "
        "after the write of m55_he. J-Link reported a good write for m55_he. Keep the board switched "
        "on, and flash only the entries that were not started.")


@pytest.mark.parametrize("text, rc, value, tries", [
    (NOT_HALTED + DONE, 0, "0x00110003", 3),       # V9.74
    (STOPPED_AT_HALT, 1, None, 3),                  # V10.16
    (HALTED.replace("00130003", "FFFFFFFF") + DONE, 0, "0xFFFFFFFF", 1),
])
def test_without_a_proven_halt_the_write_session_never_starts(
        tmp_path, monkeypatch, text, rc, value, tries):
    fake, out = _run(tmp_path, monkeypatch, {"halt_out": text, "halt_rc": rc})
    entry = _entry(out)
    assert out[0] == 1 and entry["status"] == "failed" and _codes(out[2]) == [
        "flash.entry-failed", *["flash.session-retried"] * (tries > 1)]
    assert fake.scripts == [] and len(fake.halt_checks) == tries
    assert entry["jlink"]["haltBeforeWrite"] == {"halted": False, "dhcsr": value, "written": "nothing"}
    check = entry["jlink"]["haltCheck"]
    _says(entry, "The core did not halt" + " in 3 tries" * (tries > 1) + NOT_HALTING,
          check["transcriptPath"])
    # The details are in the JSON output.
    assert check["ended"] is True and check["dhcsr"] == value
    assert "not proven halted" in check["reason"]
    assert check["transcriptTail"][-1] == "Script processing completed."


def test_a_failed_check_proves_nothing(tmp_path, monkeypatch):
    halt = _O(success=False, stdout=HALTED + DONE, returncode=1)
    seen, out = _sessions(tmp_path, monkeypatch, halt=halt)
    entry = _entry(out)
    check = entry["jlink"]["haltCheck"]
    assert out[0] == 1 and _kinds(seen) == ["halt"] and "exit status 1" in check["reason"]
    _says(entry, "The halt check failed" + NOT_HALTING, check["transcriptPath"])
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"


LIBRARY = "JLinkExe: error while loading shared libraries: x.so"
NO_START = _O(success=False, stderr=LIBRARY + "\n", returncode=127)
#: Its path comes from `shutil.which`, as in tan: on Windows it ends in `.EXE`.
DID_NOT_START = (
    "The J-Link program or its wrapper ({}) stopped before J-Link started (exit 127): "
    f"`{LIBRARY}`. tan has not checked this cause. Correct what this line names, then run the command "
    "again. Nothing was written for this entry.")


@pytest.mark.parametrize("outcomes, kinds", [
    ({"halt": NO_START}, ["halt"]), ({"write": NO_START}, ["halt", "write"])])
def test_a_j_link_that_cannot_start_is_not_running(tmp_path, monkeypatch, outcomes, kinds):
    seen, out = _sessions(tmp_path, monkeypatch, **outcomes)
    assert out[0] == 1 and _kinds(seen) == kinds
    _says(_entry(out), DID_NOT_START, shutil.which("JLinkExe"))
    assert _entry(out)["jlink"]["haltBeforeWrite"]["written"] == "nothing"


def test_a_j_link_that_cannot_start_the_id_check_names_that_cause(tmp_path, monkeypatch):
    seen, out = _sessions(tmp_path, monkeypatch, id_check=NO_START, flash_args=ARMED,
                          real_preflight=True)
    assert out[0] == 1 and _kinds(seen) == ["id"]
    _says(_entry(out), DID_NOT_START, shutil.which("JLinkExe"))


@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("halt, why", [
    (_timed_out(HALTED + "J-Link>exit\n"), "time limit"),
    (_timed_out(NOT_HALTED), "time limit"),
    (_O(success=True, stdout=HALTED, returncode=0), "has no end"),
    (_O(success=True, stdout="", returncode=0), "has no end"),
    (_O(success=False, stdout=HALTED, stderr="Connection to host closed.\n", returncode=255),
     "has no end"),
    (_O(success=True, stdout=HALTED + DONE, stderr="TAN_JLINK_STARTS=2\n", returncode=0),
     "has no end"),
    (_O(success=True, stdout=HALTED + DONE + "wrapper: attempt 2\n", returncode=0), "has no end"),
])
def test_a_check_that_may_still_run_stops_everything(tmp_path, monkeypatch, armed, halt, why):
    kw = {"flash_args": ARMED, "real_preflight": True} if armed else {}
    seen, out = _sessions(tmp_path, monkeypatch, halt=halt, **kw)
    entry = _entry(out)
    assert out[0] == 1 and _kinds(seen)[-1] == "halt" and "write" not in _kinds(seen)
    check = entry["jlink"]["haltCheck"]
    assert check["ended"] is False and why in check["reason"]
    _says(entry, "The halt check did not finish, so tan wrote nothing for this entry. J-Link may "
          "still be running and may hold the core. " + WAIT, check["transcriptPath"])


LOST = _O(success=False, stdout=DP, stderr="Connection to host closed.\n", returncode=255)


@pytest.mark.parametrize("check", [
    _timed_out(DP), LOST, _O(success=False, stderr=LOST.stderr, returncode=255),
    _O(success=True, stdout="", returncode=0),
])
def test_an_id_check_that_may_still_run_stops_everything(tmp_path, monkeypatch, check):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, id_check=check, flash_args=ARMED,
                          real_preflight=True)
    assert out[0] == 1 and _kinds(seen) == ["id"]
    saved = _entry(out)["jlink"]["idCheck"]
    assert saved["ended"] is False
    log = Path(saved["transcriptPath"]).read_text(encoding="utf-8")
    assert "SWDSelect\nSWDReadDP 0\nexit\n" in log and check.stderr in log
    # No "hold the core": this check halts nothing.
    assert _entry(out)["message"] == (
        "alif_mram_jlink[m55_he]: The chip ID check did not finish, so tan wrote nothing for this "
        "entry. J-Link may still be running. " + WAIT.format(saved["transcriptPath"]))
    assert _entry(out, 1)["status"] == "skipped"


# ── after a failed write ────────────────────────────────────────────────────

THERE = (
    "The write failed, but tan read the board and it holds all the new data. Next step: switch the "
    "board's power off and on to start the new program; no second flash is needed.")
UNREADABLE = (
    "The write failed and tan could not read the board, so it may hold an incomplete program. ")


def test_the_core_stopped_halting_between_the_check_and_the_write(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": STOPPED_AT_HALT, "write_rc": 1})
    entry = _entry(out)
    assert out[0] == 1
    _says(entry, "The core did not halt" + NOT_HALTING, entry["jlink"]["transcriptPath"])
    assert entry["jlink"]["haltBeforeWrite"]["written"] == "nothing"
    assert "not proven halted" in entry["jlink"]["haltBeforeWrite"]["reason"]
    assert entry["jlink"]["reset"] == "not-reached"
    assert len(fake.scripts) == 1  # nothing to read back


def test_a_write_that_cannot_connect_wrote_nothing(tmp_path, monkeypatch):
    seen, out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout="J-Link>connect\nCannot connect to target." + END, returncode=1))
    assert _kinds(seen) == ["halt", "write"]
    _says(_entry(out), "The write failed before J-Link sent any data, so tan wrote nothing for this "
          "entry. Run the same command again. If it fails again, contact Alp Lab support with {}.",
          _entry(out)["jlink"]["transcriptPath"])


@pytest.mark.parametrize("tail, rc, sent, reset", [
    (RESET + DONE, 0, "sent", "unconfirmed"),
    (END, 1, "not-sent", "not-reached"),
])
def test_an_unhalted_write_says_so_and_whether_the_reset_was_sent(
        tmp_path, monkeypatch, tail, rc, sent, reset):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": NOT_HALTED + LOADED + tail, "write_rc": rc})
    jlink = _entry(out)["jlink"]
    reason = jlink["haltBeforeWrite"]["reason"]
    assert out[0] == 1 and "not proven halted" in reason and "sent the write anyway" in reason
    _says(_entry(out), THERE)
    assert jlink["failedWrite"]["reset"] == sent and jlink["reset"] == reset
    assert "loadbin" not in fake.scripts[-1] and "RSetType" not in fake.scripts[-1]


def test_equal_data_is_reported_without_advice_to_flash_again(tmp_path, monkeypatch):
    fake, out = _run(tmp_path, monkeypatch, {"write_out": HALTED + LOADED + END, "write_rc": 1})
    entry = _entry(out)
    assert out[0] == 1 and entry["status"] == "failed" and len(fake.scripts) == 2
    _says(entry, THERE)
    failed = entry["jlink"]["failedWrite"]
    assert failed["state"] == "matches" and failed["reset"] == "not-sent" and failed["transcript"]
    # The entry failed: the read-back does not become a verification of it.
    assert entry["jlink"]["verification"] == "not-verified" and "readback" not in entry["jlink"]
    assert "J-Link's flash cache" not in entry["jlink"]["verificationNote"]


def test_other_data_warns_before_it_names_the_next_flash(tmp_path, monkeypatch):
    _fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, "fresh_back": {1: b"\xff"}})
    entry = _entry(out)
    _says(entry, f"The write failed and tan read other data at 0x8057F5B0, {INCOMPLETE} {RETRY}",
          _folder(entry))
    failed = entry["jlink"]["failedWrite"]
    assert failed["state"] == "differs"
    assert [(r["address"], r["match"]) for r in failed["regions"]] == [
        ("0x80010000", True), ("0x8057F5B0", False)]


@pytest.mark.parametrize("fake", [{"fresh_rc": 1}, {"fresh_back": {0: b"", 1: b""}}])
def test_an_unreadable_board_is_unknown_and_is_not_flashed_again(tmp_path, monkeypatch, fake):
    _fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, **fake})
    jlink = _entry(out)["jlink"]
    _says(_entry(out), UNREADABLE + RETRY, _folder(_entry(out)))
    assert jlink["failedWrite"]["state"] == "unreadable" and jlink["failedWrite"]["reason"]


READ_LOST = _O(success=False, stdout="J-Link>connect\n", stderr=LOST.stderr, returncode=255)


@pytest.mark.parametrize("read, reason", [
    (_timed_out(""), "the read-back ran into tan's time limit"),
    (READ_LOST, "J-Link's output of the read-back has no end"),
])
def test_a_read_back_that_may_still_run_says_so(tmp_path, monkeypatch, read, reason):
    seen, out = _sessions(tmp_path, monkeypatch, read=read, write=FAILED_WRITE)
    assert _kinds(seen) == ["halt", "write", "read"]
    jlink = _entry(out)["jlink"]
    _says(_entry(out), UNREADABLE + "J-Link may still be running. " + WAIT, _folder(_entry(out)))
    assert jlink["failedWrite"]["state"] == "unreadable" and jlink["failedWrite"]["reason"] == reason


@pytest.mark.parametrize("readback", [True, False])
def test_a_write_with_exit_status_0_and_no_end_is_not_good(tmp_path, monkeypatch, readback):
    write = _O(success=True, stdout=HALTED + LOADED, returncode=0)
    seen, out = _sessions(tmp_path, monkeypatch, write=write, probe_kwargs={"readback": readback})
    assert out[0] == 1 and _kinds(seen) == ["halt", "write"]
    assert _entry(out)["status"] == "failed"
    _still_writing(_entry(out))


def test_a_failed_write_line_fails_an_exit_status_of_0(tmp_path, monkeypatch):
    text = HALTED + LOADED + "Timeout while preparing target, RAMCode did not respond\n" + RESET + DONE
    fake, out = _run(tmp_path, monkeypatch, {"write_out": text})
    facts = _entry(out)["jlink"]["haltBeforeWrite"]
    assert out[0] == 1 and facts["writeFailures"] == ["Timeout while preparing target"]
    assert _entry(out)["jlink"]["reset"] == "unconfirmed" and len(fake.scripts) == 2


def _still_writing(entry, reason="J-Link's output of the write has no end"):
    jlink = entry["jlink"]
    _says(entry, f"J-Link may still be writing, {INCOMPLETE} {WAIT}", _folder(entry))
    assert jlink["haltBeforeWrite"]["written"] == "unknown"
    assert jlink["failedWrite"] == {"state": "not-read", "reset": "unknown", "reason": reason}
    assert jlink["reset"] == "unconfirmed"  # the same answer as `failedWrite.reset`


@pytest.mark.parametrize("printed", ["", "J-Link>loadbin a.bin 0x1, noreset\n", LOADED])
def test_a_lost_connection_is_treated_as_a_time_limit(tmp_path, monkeypatch, printed):
    """The remote J-Link may still write: no last line, and no exit status of a crash."""
    seen, out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout=HALTED + printed, returncode=255,
        stderr="Connection to host closed by remote host.\n"))
    assert out[0] == 1 and _kinds(seen) == ["halt", "write"]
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


RUNS, HOLDS = "J-Link may still be running", "the board may hold an incomplete program"


@pytest.mark.parametrize("outcomes, kinds, why", [
    ({"write": _timed_out(HALTED + LOADED)}, ["halt", "write"], RUNS),
    ({"halt": _timed_out(HALTED)}, ["halt"], RUNS),
    ({"write": _O(success=False, stdout=HALTED + LOADED, returncode=255)}, ["halt", "write"], RUNS),
    ({"write": FAILED_WRITE, "read": _timed_out("")}, ["halt", "write", "read"], RUNS),
    ({"write": FAILED_WRITE, "read": READ_LOST}, ["halt", "write", "read"], RUNS),
    ({"write": FAILED_WRITE}, ["halt", "write", "read"], HOLDS),  # unreadable
])
def test_no_further_entry_starts_on_a_board_in_doubt(tmp_path, monkeypatch, outcomes, kinds, why):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, **outcomes)
    assert out[0] == 1 and _kinds(seen) == kinds
    assert [e["id"] for e in out[1]["entries"]] == ["m55_he", "m55_hp"]
    assert _entry(out)["status"] == "failed"
    rest = _entry(out, 1)
    assert rest["status"] == "skipped" and rest["rc"] == -1
    assert rest["message"] == (
        f"m55_hp: not started, nothing was written for it, because {why} after m55_he. First do "
        "what the message for m55_he says.")
    assert any(i.severity == "error" and i.message == rest["message"] for i in out[2])
    assert rest["message"] in out[3] and "flash: 2 failure(s)." in out[3]


def test_other_data_on_the_board_stops_the_run(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + END, "write_rc": 1, "fresh_back": {0: b"\xff"}})
    assert _entry(out)["jlink"]["failedWrite"]["state"] == "differs"
    assert _entry(out, 1)["status"] == "skipped" and HOLDS in _entry(out, 1)["message"]
    assert len(fake.halt_checks) == 1 and len(fake.scripts) == 3  # the write and two reads


def test_after_a_failed_write_with_all_the_data_the_next_entry_runs(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake, out = _run(tmp_path, monkeypatch, {"write_out": HALTED + LOADED + END, "write_rc": 1})
    assert _entry(out)["jlink"]["failedWrite"]["state"] == "matches" and len(fake.halt_checks) == 2


CHECK_ONLY = (
    "m55_hp: not started, nothing was written for it, because J-Link may still be running after "
    "the check of m55_he. J-Link reported a good write for m55_he. When no JLinkExe or JLink.exe "
    "runs on the PC with the probe, flash only the entries that were not started.")
GOOD_BUT = (
    "J-Link reported a good write; tan could not check the chip, because the {} did not finish. "
    "J-Link may still be running: do not start another flash until no JLinkExe or JLink.exe runs "
    "on the PC with the probe.")
RESET_BIT = "E000EDF0 = 03050001\n"  # would confirm the reset


@pytest.mark.parametrize("probe", [
    _timed_out(RESET_BIT),
    _O(success=True, stdout=RESET_BIT, returncode=0),
    _O(success=True, stdout=RESET_BIT + DONE, stderr="TAN_JLINK_STARTS=2\n", returncode=0),
])
@pytest.mark.parametrize("error", ["****** Error: Failed to halt CPU.\n", ""])
def test_an_unfinished_boot_check_keeps_the_write_good_and_stops_the_rest(
        tmp_path, monkeypatch, probe, error):
    _two_slices(monkeypatch)
    seen, out = _sessions(
        tmp_path, monkeypatch, boot=probe, write=_O(
            success=True, returncode=0, stdout=HALTED + LOADED + RESET + error + DONE))
    assert _kinds(seen) == ["halt", "write", "boot"]
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "skipped"] and out[0] == 1
    jlink = _entry(out)["jlink"]
    assert jlink["reset"] == ("unconfirmed" if error else "pin-reset")
    assert jlink["bootProbe"]["ended"] is False
    assert _reset_note(out) == ["m55_he: " + GOOD_BUT.format("boot check")]
    assert _entry(out, 1)["message"] == CHECK_ONLY


@pytest.mark.parametrize("read", [_timed_out(""), READ_LOST])
def test_an_unfinished_read_back_after_a_good_write(tmp_path, monkeypatch, read):
    """Without the inline read-back, `--readback` uses a session of its own."""
    _two_slices(monkeypatch)
    monkeypatch.setattr(flash_cmd, "_flow_d_inline_readback", lambda *_a, **_k: None)
    seen, out = _sessions(tmp_path, monkeypatch, read=read, probe_kwargs={"readback": True})
    assert out[0] == 1 and _kinds(seen) == ["halt", "write", "read"]
    assert _entry(out)["message"] == (
        "alif_mram_jlink[m55_he]: " + GOOD_BUT.format("read-back")
        + f" The data from before this flash is in {_folder(_entry(out))}.")
    assert "flash.readback-failed" in _codes(out[2]) and "failedWrite" not in _entry(out)["jlink"]
    assert _entry(out, 1)["message"] == CHECK_ONLY


@pytest.mark.parametrize("outcomes, kinds", [
    ({"halt": _O(success=False, stdout=STOPPED_AT_HALT, returncode=1)}, ["halt"] * 3),
    ({"halt": _O(success=True, stdout=NOT_HALTED + DONE, returncode=0)}, ["halt"] * 3),
    ({"halt": _O(success=False, stdout=HALTED + DONE, returncode=1)}, ["halt"]),
    ({"write": _O(success=False, stdout=STOPPED_AT_HALT, returncode=1)}, ["halt", "write"]),
])
def test_a_core_that_does_not_halt_stops_the_run(tmp_path, monkeypatch, outcomes, kinds):
    """The next entry would reset the same board, perhaps after an interrupted flash."""
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, **outcomes)
    assert out[0] == 1 and _kinds(seen) == kinds
    assert _entry(out, 1)["status"] == "skipped" and _entry(out, 1)["message"] == (
        "m55_hp: not started, nothing was written for it, because the core was not proven to halt "
        "for m55_he. First do what the message for m55_he says.")


def _fresh(out):
    """`(severity, message)` of what tan says about the new-session read, one per entry."""
    return [(i.severity, i.message) for i in out[2] if i.code == "flash.readback-fresh-unconfirmed"]


@pytest.mark.parametrize("no_reset, cause", [
    (False, ""),
    (True, " The previous program may have run and changed the memory, because J-Link's exit can "
           "resume the core."),
])
def test_other_data_only_in_the_new_session_stops_the_run(tmp_path, monkeypatch, no_reset, cause):
    """The read in the write session matched, but J-Link can answer that one from its cache. A
    reset may start an incomplete program: nothing here may advise one."""
    _two_slices(monkeypatch)
    failed_reset = {"write_out": HALTED + LOADED + RESET + "****** Error: Failed to halt CPU.\n"}
    jlink, out = _run(tmp_path, monkeypatch, {
        "fresh_back": {0: b"\xff", 1: b""}, **({} if no_reset else failed_reset)},
        readback=True, no_reset=no_reset)
    assert out[0] == 1 and len(jlink.halt_checks) == 1
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert "flash.readback-mismatch" in _codes(out[2])
    assert _entry(out)["jlink"]["freshReadback"]["state"] == "differs"
    # The second region came back empty: tan read no other data there.
    assert _entry(out)["message"] == (
        "alif_mram_jlink[m55_he]: J-Link reported a good write, but a new J-Link session read "
        f"other data at 0x80200000, {INCOMPLETE}{cause} " + RETRY.format(_folder(_entry(out))))
    assert _entry(out)["jlink"]["verification"] == "not-verified"
    said = " ".join([str(out[1]), *(i.message for i in out[2]), *out[3]]).lower()
    for words in ("power-cycle the", "power off and on", "power-cycle and", "tan reset"):
        assert words not in said


@pytest.mark.parametrize("readback, known", [
    (True, " The read-back in the write session was good, but J-Link may have read its own copy "
           "there."),
    (False, ""),
])
def test_a_new_session_that_cannot_read_keeps_the_write_good(tmp_path, monkeypatch, readback, known):
    _jlink, out = _run(tmp_path, monkeypatch, {"fresh_rc": 1}, readback=readback)
    fresh = _entry(out)["jlink"]["freshReadback"]
    assert out[0] == 0 and fresh["state"] == "unreachable" and fresh["reason"]
    assert _fresh(out) == [(
        "info", "m55_hp: J-Link reported a good write; tan could not check the chip, because a new "
        f"J-Link session could not read it.{known} A program that sleeps can cause this. This "
        "alone is no reason to flash again.")]


def test_a_new_session_without_an_end_says_only_that(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    _jlink, out = _run(tmp_path, monkeypatch, {"fresh_end": False}, readback=True)
    fresh = _entry(out)["jlink"]["freshReadback"]
    assert fresh["state"] == "unreachable" and "has no end" in fresh["reason"]
    assert _fresh(out) == [("info", "m55_he: " + GOOD_BUT.format("read-back"))]
    assert _entry(out)["status"] == "ok" and _entry(out, 1)["message"] == CHECK_ONLY


@pytest.mark.parametrize("readback", [False, True])
def test_a_boot_check_without_an_end_is_said_on_the_last_entry_too(tmp_path, monkeypatch, readback):
    jlink, out = _run(tmp_path, monkeypatch, {
        "write_out": HALTED + LOADED + RESET + "****** Error: Failed to halt CPU.\n",
        "probe_out": RESET_BIT, "probe_end": False}, readback=readback)
    entry = _entry(out)
    assert out[0] == 0 and entry["status"] == "ok" and entry["jlink"]["bootProbe"]["ended"] is False
    said = "m55_hp: " + GOOD_BUT.format("boot check")
    assert [i.message for i in out[2] if i.code == "flash.jlink-reset-unconfirmed"] == [said]
    assert said in out[3] and _fresh(out) == []
    assert entry["jlink"]["freshReadback"] == {
        "transcript": None, "state": "not-read", "reason": "the boot check did not finish"}
    assert not any("savebin" in s and "loadbin" not in s for s in jlink.scripts)
    assert entry["jlink"]["backup"]["jlinkMayRun"] is True


NO_HALT_AFTER = {"write_out": HALTED + LOADED + RESET + "****** Error: Failed to halt CPU.\n"}
NO_LISTING = _O(success=False, stderr="no USB access", returncode=1)


def _listing_fails(monkeypatch, nth, outcome, times=1):
    """`times` probe listings after the first write give `outcome`, from the `nth` one on."""
    real, seen = FakeJlink._spawn, []

    def spawn(self, argv, script, *a, **k):
        listing = "ShowEmuList" in script
        if "loadbin" in script or (listing and seen):
            seen.append(script)
        done = real(self, argv, script, *a, **k)
        return outcome if listing and nth < len(seen) <= nth + times else done

    monkeypatch.setattr(FakeJlink, "_spawn", spawn)
    return {**_probes(A, C), "probe_usb_path": "3-4.3"}


def _reset_note(out):
    return [i.message for i in out[2] if i.code == "flash.jlink-reset-unconfirmed"]


@pytest.mark.parametrize("times", [1, 2])
def test_a_time_limit_in_the_listing_before_the_new_session(tmp_path, monkeypatch, times):
    # the first is that of the boot check
    probes = _listing_fails(monkeypatch, 2, _timed_out(""), times)
    jlink, out = _run(
        tmp_path, monkeypatch, {"emulators": ["000999000001"]}, readback=True, **probes)
    fresh = _entry(out)["jlink"]["freshReadback"]
    assert any("savebin" in s and "loadbin" not in s for s in jlink.scripts) == (times == 1)
    if times == 2:
        assert _fresh(out) == [("info", "m55_hp: " + GOOD_BUT.format("read-back"))]
        assert fresh["state"] == "unreachable" and "within 75 s on each of 2 tries" in fresh["reason"]


def test_no_power_cycle_while_the_new_session_may_still_run(tmp_path, monkeypatch):
    _jlink, out = _run(
        tmp_path, monkeypatch, {**NO_HALT_AFTER, "fresh_end": False}, readback=True)
    assert _fresh(out) == [("info", "m55_hp: " + GOOD_BUT.format("read-back"))]
    assert len(_reset_note(out)) == 1 and _reset_note(out)[0].endswith("the new app it booted.")
    assert "power-cycle" not in " ".join(out[3])


def test_no_reset_advice_while_the_new_session_may_still_run(tmp_path, monkeypatch):
    _jlink, out = _run(tmp_path, monkeypatch, {"fresh_end": False}, readback=True, no_reset=True)
    assert "power-cycle when ready" not in _entry(out)["jlink"]["resetNote"]


def test_a_refused_boot_check_is_reported_and_does_not_stop_the_run(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    probes = _listing_fails(monkeypatch, 1, NO_LISTING)
    jlink, out = _run(
        tmp_path, monkeypatch, {**NO_HALT_AFTER, "emulators": ["000999000001"]}, **probes)
    check = _entry(out)["jlink"]["bootProbe"]
    assert out[0] == 0 and [e["status"] for e in out[1]["entries"]] == ["ok", "ok"]
    assert check["performed"] is False and check["ended"] is True
    assert "`no USB access`" in check["reason"]
    note = _reset_note(out)[0]
    assert f"; the boot check did not run: {check['reason']} If the console shows" in note
    assert "may still be running" not in note and "no witness" not in note
    assert _entry(out)["jlink"]["reset"] == "unconfirmed"


def test_a_time_limit_in_the_listing_before_the_boot_check_stops_the_run(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    probes = _listing_fails(monkeypatch, 1, _timed_out(""), 2)
    _jlink, out = _run(
        tmp_path, monkeypatch, {**NO_HALT_AFTER, "emulators": ["000999000001"]}, **probes)
    check = _entry(out)["jlink"]["bootProbe"]
    assert check["performed"] is False and check["ended"] is False
    assert _reset_note(out) == ["m55_he: " + GOOD_BUT.format("boot check")]
    assert _entry(out, 1)["status"] == "skipped"


@pytest.mark.parametrize("n, address", [(0, "0x80010000"), (1, "0x8057F5B0")])
def test_other_data_in_the_write_session_names_the_next_step(tmp_path, monkeypatch, n, address):
    _jlink, out = _run(tmp_path, monkeypatch, {"read_back": {n: b"\xff"}}, readback=True)
    assert out[0] == 1 and "flash.readback-mismatch" in _codes(out[2])
    _says(_entry(out), f"J-Link reported a good write, but the read-back read other data at {address}, "
          f"so the board may hold an incomplete program. {RETRY}", _folder(_entry(out)))


def test_other_data_in_the_write_session_stops_the_run(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    jlink, out = _run(tmp_path, monkeypatch, {"read_back": {0: b"\xff"}}, readback=True)
    assert out[0] == 1 and len(jlink.halt_checks) == 1
    assert _entry(out, 1)["status"] == "skipped" and _entry(out, 1)["message"] == (
        "m55_hp: not started, nothing was written for it, because the board may hold an "
        "incomplete program after m55_he. First do what the message for m55_he says.")


def test_after_an_ordinary_failure_the_next_entry_runs(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    seen, out = _sessions(tmp_path, monkeypatch, write=_O(
        success=False, stdout="J-Link>connect\nCannot connect to target." + END, returncode=1))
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
    assert entry["message"].endswith(
        f"(PART_PROFILE); {said}; this is usual "
        "on this module; read back in a fresh J-Link session (sha256 match)")
    note = next(i for i in out[2] if i.code == "flash.jlink-reset-unconfirmed")
    assert note.severity == "info" and said in note.message


@pytest.mark.parametrize("fake, readback, good", [
    ({}, False, True),
    ({"fresh_rc": 1}, False, None),  # a good write that tan could not compare
    ({"write_out": HALTED + LOADED + END, "write_rc": 1}, False, False),
    ({"write_out": STOPPED_AT_HALT, "write_rc": 1}, False, False),
    ({"read_back": {1: b"\xff"}}, True, False),
])
def test_after_no_reset_a_power_cycle_is_only_advised_after_a_compare(tmp_path, monkeypatch, fake, readback, good):
    _fake, out = _run(tmp_path, monkeypatch, fake, no_reset=True, readback=readback)
    note = _entry(out)["jlink"]["resetNote"]
    assert (out[0] == 0) is (good is not False) and "tan reset" not in note
    advice = "switch the board's power off and on to start the new program"
    assert (advice in note) is bool(good)
    assert (advice in _entry(out)["message"]) is bool(good) or "The write failed, but" in (
        _entry(out)["message"])
    assert ("the new program may already run" in note) is (good is not False)
    failed = _entry(out)["jlink"].get("failedWrite")
    assert failed is None or failed["reset"] == "not-planned"
