# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: what a J-Link MRAM write session proves, from DHCSR and the transcript."""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tan.core.flow_d_halt import halt_proof, judge
from tan.core.flow_d_report import WRITE_FAILURE_MARKERS, reset_failures, target_unreachable
from tests.commands.flow_d_transcripts import (
    DONE, HALTED, LOADED, NOT_HALTED, RESET, STOPPED_AT_HALT,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SCRIPT = (
    "connect\nexec SetSkipProgOnCRCMatch = 0\nh\nmem32 0xE000EDF0, 0x1\n"
    "loadbin atoc.bin 0x8057F5B0, noreset\nverifybin atoc.bin 0x8057F5B0\nRSetType 2\nr\ng\nexit\n"
)
OPENED = "Processing script file...\nJ-Link>exec DisableAutoUpdateFW\nS/N: 1\n"
CONNECT = "J-Link>connect\nCannot connect to target.\n"
END = "\nScript processing completed.\n"


def _judge(stdout="", stderr="", success=False, **kw):
    return judge(SCRIPT, stdout, stderr, success, **kw)


def _recording(name: str) -> str:
    return (FIXTURES / f"jlink_halt_failed_m55_{name}.txt").read_text(encoding="utf-8")


# ── the halt ────────────────────────────────────────────────────────────────


def test_a_halted_core_is_accepted_whatever_the_reset_does():
    for tail in ("", "****** Error: Failed to halt CPU\nE000EDF0 = 01010001\n"):
        verdict = _judge(HALTED + LOADED + RESET + tail + DONE, success=True)
        assert verdict.problem is None and not verdict.halt_failed and verdict.reset == "sent"
        assert verdict.facts == {
            "halted": True, "dhcsr": "0x00130003", "newDataChecks": {"passed": 1, "expected": 1},
            "resetSkipped": {"loadbins": 1, "confirmed": 1, "state": "proven"}}


def test_a_good_exit_status_needs_the_proof():
    for text in ("", LOADED + DONE, NOT_HALTED + LOADED + DONE, LOADED + HALTED + DONE,
                 HALTED.replace("00130003", "FFFFFFFF") + LOADED + DONE):
        verdict = _judge(text, success=True)
        assert verdict.halt_failed and "not proven halted" in verdict.problem, text
        assert verdict.facts["written"] == "unknown"


@pytest.mark.parametrize("stdout, stderr", [
    (HALTED + LOADED, ""),
    (HALTED + LOADED + RESET, ""),
    (HALTED + LOADED + RESET + DONE, "TAN_JLINK_STARTS=2\n"),
])
def test_a_good_exit_status_needs_the_end_of_the_output(stdout, stderr):
    verdict = _judge(stdout, stderr, success=True, returncode=0)
    assert verdict.problem == "J-Link's output of the write has no end" and verdict.may_run
    assert verdict.facts["halted"] is True and verdict.facts["written"] == "unknown"


def test_every_write_group_needs_its_own_halt():
    """A wrapper can start J-Link again in one call; an old proof does not count."""
    first = HALTED + LOADED + DONE
    again = "J-Link>connect\nCortex-M55 identified.\n"
    assert _judge(first + again + HALTED + LOADED + DONE, success=True).problem is None
    for second in (again + LOADED, again + NOT_HALTED + LOADED, "J-Link>h\n" + LOADED,
                   "J-Link>g\n" + LOADED, LOADED):
        verdict = _judge(first + second + DONE, success=True)
        assert verdict.halt_failed and verdict.facts["halted"] is False, second
    verdict = _judge(NOT_HALTED + LOADED + DONE + again + HALTED + LOADED + DONE, success=True)
    assert verdict.facts["dhcsr"] == "0x00110003"


def test_a_wrapper_prefix_on_every_line_changes_nothing():
    def prefixed(text):
        return "".join(f"[jlink] {ln}\n" for ln in text.splitlines())

    assert _judge(prefixed(HALTED + LOADED + RESET + DONE), success=True).problem is None
    verdict = _judge(prefixed(STOPPED_AT_HALT))
    assert verdict.halt_failed and verdict.facts["written"] == "nothing"


def test_the_v974_recording_goes_on_after_a_failed_halt():
    text = _recording("v974")
    facts, why = halt_proof(text)
    assert facts == {"halted": False, "dhcsr": "0x00110003"}
    assert why == (
        "the core was not proven halted (DHCSR reads 0x00110003: S_HALT clear; "
        "J-Link: WARNING: CPU could not be halted)")
    # The same J-Link in a write session: it exits 0 and has sent the `loadbin`.
    verdict = _judge(text.partition("J-Link>exit")[0] + LOADED + RESET + DONE, success=True)
    assert verdict.halt_failed and "J-Link sent the write anyway" in verdict.problem
    assert verdict.facts["written"] == "unknown" and verdict.reset == "sent"


def test_the_v1016_recording_stops_at_a_failed_halt():
    text = _recording("v1016")
    facts, why = halt_proof(text)
    # The value printed before the `h` is no answer to it.
    assert facts == {"halted": False, "dhcsr": None} and "could not be read" in why
    verdict = _judge(text)
    assert verdict.halt_failed and verdict.facts["written"] == "nothing"
    assert verdict.reset == "not-sent"


def test_the_good_recording_proves_a_halt():
    text = (FIXTURES / "jlink_halt_m55_he_v974.txt").read_text(encoding="utf-8")
    assert halt_proof(text.partition("J-Link>go")[0]) == (
        {"halted": True, "dhcsr": "0x00130003"}, None)
    assert halt_proof(HALTED + DONE)[1] is None  # `exit` comes after the read


@pytest.mark.parametrize("version", ["v974", "v1016"])
def test_the_board_s_good_write_sessions_are_good(version):
    """In both, the last `r` prints `****** Error: Failed to halt CPU.`: that is the reset, not
    the halt before the write."""
    text = (FIXTURES / f"jlink_flowd_write_m55_he_{version}.txt").read_text(encoding="utf-8")
    assert "****** Error: Failed to halt CPU." in text
    script = SCRIPT.replace("atoc.bin 0x8057F5B0", {
        "v974": "v974.bin 0x80310000", "v1016": "v1016.bin 0x80300000"}[version])
    verdict = judge(script, text, "TAN_JLINK_STARTS=1\n", True, returncode=0)
    assert verdict.problem is None and verdict.reset == "sent" and not verdict.may_run
    assert verdict.facts == {
        "halted": True, "dhcsr": "0x00130003", "newDataChecks": {"passed": 1, "expected": 1},
        "resetSkipped": {"loadbins": 1, "confirmed": 1, "state": "proven"}}


def test_a_sleeping_core_that_accepts_the_halt_is_proven_halted():
    text = (FIXTURES / "jlink_halt_asleep_m55_he_v1016.txt").read_text(encoding="utf-8")
    assert "E000EDF0 = 00150001" in text  # asleep, before the `h`
    assert halt_proof(text) == ({"halted": True, "dhcsr": "0x00130003"}, None)


# ── what was written ────────────────────────────────────────────────────────


@pytest.mark.parametrize("stdout, kw", [
    (STOPPED_AT_HALT, {}),
    (CONNECT + END, {}),
    ("J-Link>connect\nError occurred: Could not connect to the target device.\n" + END, {}),
    ("", {"started": False}),
    (OPENED, {"returncode": 139}),  # crashed before the target
])
def test_nothing_is_said_only_with_a_proof(stdout, kw):
    assert _judge(stdout, **kw).facts["written"] == "nothing"


@pytest.mark.parametrize("stdout, stderr, kw", [
    ("", "", {}),
    ("", "killed\n", {}),
    (OPENED, "Connection to host closed.\n", {"returncode": 255}),
    (STOPPED_AT_HALT + "wrapper: attempt 2\n", "wrapper: connection lost\n", {}),
    (STOPPED_AT_HALT, "TAN_JLINK_STARTS=2\n", {}),
    (CONNECT, "", {}),                                    # the end is missing
    (STOPPED_AT_HALT, "", {"timed_out": True}),
    (HALTED, "", {}),
    (HALTED + END + HALTED, "", {}),                      # a second start without an end
    ("SEGGER J-Link Commander V9.74\n" * 2 + CONNECT + END, "", {}),
    (NOT_HALTED + LOADED + DONE, "", {}),
    (STOPPED_AT_HALT, "Downloading file [atoc.bin]...\n", {}),
    (HALTED + LOADED + END, "", {}),
    (HALTED + "Verify successful.\n" + DONE, "", {}),     # the `loadbin` lines were lost
])
def test_everything_else_is_unknown(stdout, stderr, kw):
    assert _judge(stdout, stderr, **kw).facts["written"] == "unknown"


@pytest.mark.parametrize("text, success", [
    (STOPPED_AT_HALT, True), (NOT_HALTED + END, True), (CONNECT + END, True), (HALTED + DONE, True),
    (HALTED + DONE, False),  # after a proven halt, only the `loadbin` or a later line can fail
    ("J-Link>h\n" + END, False),  # nothing shows that the halt failed
    (NOT_HALTED + END, False),  # J-Link went on after the failed halt
    (STOPPED_AT_HALT.partition("ERROR:")[0] + END, False),  # V9.74's words: it goes on after them
    ("J-Link>h\n****** Error: Failed to halt CPU.\n" + END, False),  # printed after a reset too
    (STOPPED_AT_HALT.partition("\nScript")[0] + DONE, False),
    ("J-Link>connect\nCortex-M55 identified.\n" + END, False),
    (CONNECT + DONE, False),
    ("J-Link>r\nCannot connect to target.\n" + END, False),  # not a step before the write
    ("Reset failed.\n" + END, False),  # no command at all
])
def test_nothing_needs_a_failure_that_j_link_shows(text, success):
    """`--raw` has no checks of old data."""
    verdict = _judge(text, success=success)
    assert verdict.facts["written"] == "unknown" and (verdict.problem or not success)


def test_a_probe_that_cannot_be_opened_wrote_nothing():
    text = "J-Link>si SWD\nConnecting to J-Link ...FAILED: Cannot connect to the probe/programmer.\n"
    assert judge("si SWD\n" + SCRIPT, text + END, "", False).facts["written"] == "nothing"
    assert _judge(text + END).facts["written"] == "unknown"  # not a command of this script


OLD_CHECK = (
    "J-Link>verifybin /t/old.bin 0x8057C000\nLoading binary file /t/old.bin\n"
    "Reading 16384 bytes data from target memory @ 0x8057C000.\nVerify successful.\n")


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("old_check", ["", OLD_CHECK])
@pytest.mark.parametrize("halted", [True, False])
@pytest.mark.parametrize("version", ["v974", "v1016"])
def test_a_completed_write_with_lost_lines_is_never_nothing(version, halted, old_check, success):
    """The recordings of good writes, with one to three blocks of lines removed. Without the old
    check it is a `--raw` write; a failed halt is one after which V9.74 went on."""
    text = (FIXTURES / f"jlink_flowd_write_m55_he_{version}.txt").read_text(encoding="utf-8")
    name = {"v974": "v974.bin 0x80310000", "v1016": "v1016.bin 0x80300000"}[version]
    script = SCRIPT.replace("atoc.bin 0x8057F5B0", name)
    if old_check:
        script = script.replace("loadbin", "verifybin /t/old.bin 0x8057C000\nloadbin", 1)
    text = text.replace("J-Link>loadbin", old_check + "J-Link>loadbin", 1)
    if not halted:
        said = _recording("v974").partition("J-Link>h\n")[2].partition("J-Link>exit")[0]
        head, _, tail = text.partition("J-Link>h\n")
        text = f"{head}J-Link>h\n{said}J-Link>{tail.partition('00130003 ')[2].partition('J-Link>')[2]}"
    assert judge(script, text, "", True, returncode=0).facts["halted"] is halted
    lines, dice = text.splitlines(True), random.Random(1712)
    for _ in range(400):
        left = list(lines)
        for _ in range(dice.randint(1, 3)):
            start = dice.randrange(len(left) + 1)
            del left[start : dice.randint(start, len(left))]
        verdict = judge(script, "".join(left), "", success, returncode=0 if success else 1)
        assert verdict.facts.get("written") != "nothing", "".join(left)
        assert not verdict.old_data_changed and verdict.check_error is None


def test_a_failure_after_a_proven_halt_is_not_blamed_on_the_halt():
    verdict = _judge(HALTED + LOADED + END)
    assert verdict.problem is None and not verdict.halt_failed
    assert verdict.facts["halted"] is True and verdict.reset == "not-sent"
    # Nor is a failed connect.
    assert _judge(CONNECT + END).problem is None


@pytest.mark.parametrize("line", WRITE_FAILURE_MARKERS)
def test_a_failed_write_line_fails_whatever_the_exit_status(line):
    for said in (line, line.upper()):
        text = HALTED + LOADED + f"****** Error: {said}, more text\n" + RESET + DONE
        verdict = _judge(text, success=True)
        assert verdict.problem == f"J-Link reported a failed write: `{line}`"
        assert verdict.facts["written"] == "unknown" and verdict.facts["writeFailures"] == [line]


def test_the_failure_lines():
    assert "Failed to prepare for programming" in WRITE_FAILURE_MARKERS
    assert reset_failures("****** Error: failed to halt cpu.") == ("Failed to halt CPU",)
    assert target_unreachable("COULD NOT READ MEMORY.")


def test_a_missing_skipped_reset_line_is_recorded_and_is_no_failure():
    text = HALTED + "".join(
        line for line in LOADED.splitlines(True) if "Skipping reset" not in line) + DONE
    verdict = _judge(text, success=True)
    assert verdict.problem is None
    assert verdict.facts["resetSkipped"] == {"loadbins": 1, "confirmed": 0, "state": "not proven"}


@pytest.mark.parametrize("answer", [
    "Verify failed @ address 0x8057F5B0.\nExpected 5A read 00\nERROR: Verify failed.\n", ""])
def test_exit_0_without_a_good_check_of_the_new_data_is_a_problem(answer):
    verdict = _judge(
        HALTED + "Verify successful.\n" + LOADED.replace("Verify successful.\n", answer) + DONE,
        success=True, returncode=0)
    assert "J-Link confirmed only 0 of 1 new files after the write" in verdict.problem
    assert ("`Verify failed`" in verdict.problem) is bool(answer)
    assert verdict.facts["written"] == "unknown" and not verdict.may_run


def test_whether_the_reset_was_sent():
    assert _judge(HALTED + LOADED, success=False).reset == "unknown"
    assert _judge(started=False).reset == "not-sent"
    assert judge("connect\nloadbin a 0x1, noreset\nexit\n", HALTED + LOADED, "", False).reset == "not-planned"


# ── the time limit ──────────────────────────────────────────────────────────


def test_the_real_time_limit_moves_the_output_to_stderr(tmp_path):
    """`_spawn` puts everything the killed program printed into `stderr`."""
    child = tmp_path / "child.py"
    child.write_text(
        "import sys, time\n"
        f"sys.stdout.write({(NOT_HALTED + LOADED)!r})\nsys.stdout.flush()\ntime.sleep(60)\n",
        encoding="utf-8")
    outcome = flash_cmd._spawn([sys.executable, str(child)], True, 5.0)
    assert outcome.stdout == "" and outcome.timed_out and outcome.started
    verdict = judge(SCRIPT, outcome.stdout, outcome.stderr, outcome.success,
                    started=outcome.started, timed_out=outcome.timed_out)
    assert verdict.facts["dhcsr"] == "0x00110003" and verdict.halt_failed
    assert verdict.facts["written"] == "unknown" and verdict.reset == "unknown"


def test_a_program_that_cannot_start_wrote_nothing(tmp_path):
    outcome = flash_cmd._spawn([str(tmp_path / "missing")], True, 5.0)
    assert outcome.started is False and outcome.timed_out is False


# ── what the session itself shows (tan-cli#1731) ────────────────────────────


@pytest.mark.parametrize("ended, problem", [
    (None, None), (True, None), (False, "tan could not see that J-Link has ended")])
def test_a_good_output_with_what_the_session_shows(ended, problem):
    verdict = _judge(HALTED + LOADED + RESET + DONE, success=True, returncode=0, ended=ended)
    assert verdict.problem == problem and verdict.may_run is (ended is False)


def test_an_output_without_an_end_is_a_problem_also_when_j_link_has_ended():
    verdict = _judge(HALTED + LOADED, success=True, returncode=0, ended=True)
    assert verdict.problem == "J-Link's output of the write has no end" and not verdict.may_run


@pytest.mark.parametrize("text, success", [(HALTED + LOADED + RESET + DONE, True),
                                           (STOPPED_AT_HALT, False)])
def test_a_second_start_makes_the_result_unknown(text, success):
    verdict = _judge(text + text, "TAN_JLINK_STARTS=2\n", success=success, ended=True)
    assert "J-Link was started 2 times" in verdict.problem
    assert verdict.facts["written"] == "unknown"
