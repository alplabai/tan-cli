# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the script lines that keep the data beside an image, and J-Link's answers."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core.flow_d_halt import halt_proof, judge
from tan.core.flow_d_sectors import (
    Swap, compare_script, debug_access_answered, judge_prechecks, whole_sector_script,
)
from tan.core.sector_pad import Region, SectorPadError

SCRIPT = (
    "si SWD\nconnect\nh\nmem32 0xE000EDF0, 0x1\n"
    "loadbin a.bin 0x80010000, noreset\nloadbin p.bin 0x8057F5B0, noreset\n"
    "verifybin a.bin 0x80010000\nverifybin p.bin 0x8057F5B0\nRSetType 2\nr\ng\nexit\n")
SWAPS = [
    Swap("a.bin", "0x80010000", Region("app", 0x80010000, 0x10), "/t/new-a.bin"),
    Swap("p.bin", "0x8057F5B0", Region("atoc", 0x8057F5B0, 0xA50), "/t/new-p.bin"),
]
OLD = [(0x80010000, "/t/old-a.bin"), (0x8057C000, "/t/old-p.bin")]
HEAD = "J-Link>h\nJ-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 00130003 \n"
END = "J-Link>exit\n\nScript processing completed.\n"
STOP = "\nScript processing completed.\n"
LOAD = "J-Link>loadbin /t/new-a.bin 0x80010000, noreset\nDownloading file [/t/new-a.bin]...\nO.K.\n"
FAILED = "Verify failed @ address 0x80010010.\nExpected 0E read 0F\nERROR: Verify failed.\n"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _check(n, answer="Verify successful.\n"):
    base, path = OLD[n]
    return f"J-Link>verifybin {path} 0x{base:08X}\n{answer}"


def _new(name, answer="Verify successful.\n", at=None):
    at = at or {"a": "0x80010000", "p": "0x8057C000"}[name]
    return f"J-Link>verifybin /t/new-{name}.bin {at}\n{answer}"


NEW = _new("a") + _new("p")


def test_every_check_comes_before_the_first_write():
    assert whole_sector_script(SCRIPT, SWAPS, OLD).splitlines() == [
        "si SWD", "connect", "h", "mem32 0xE000EDF0, 0x1",
        "verifybin /t/old-a.bin 0x80010000", "verifybin /t/old-p.bin 0x8057C000",
        "loadbin /t/new-a.bin 0x80010000, noreset", "loadbin /t/new-p.bin 0x8057C000, noreset",
        "verifybin /t/new-a.bin 0x80010000", "verifybin /t/new-p.bin 0x8057C000",
        "RSetType 2", "r", "g", "exit"]


@pytest.mark.parametrize("script", [
    SCRIPT.replace("loadbin p.bin", "loadbin other.bin"),
    SCRIPT.replace("p.bin 0x8057F5B0, noreset", "p.bin 0x8057F5B0"),  # would reset the chip
    SCRIPT.replace("verifybin p.bin 0x8057F5B0\n", ""),
    SCRIPT + "loadbin a.bin 0x80010000, noreset\n",
    "si SWD\nconnect\nexit\n",
])
def test_a_script_with_another_write_is_refused(script):
    with pytest.raises(SectorPadError):
        whole_sector_script(script, SWAPS, OLD)


def test_the_compare_halts_and_writes_nothing():
    script = compare_script(SCRIPT, [(0x80010000, 0x4000, "/t/now.bin")])
    assert script == (
        "si SWD\nconnect\nmem32 0xE000EDF0, 0x1\nsavebin /t/now.bin 0x80010000 0x4000\n"
        "mem32 0xE000EDF0, 0x1\nexit\n")
    with pytest.raises(SectorPadError):
        compare_script("si SWD\nexit\n", [])


@pytest.mark.parametrize("values, good", [
    (["01010001", "01010001"], True),
    (["01010001"], False),
    ([], False),
    (["01010001", "FFFFFFFF"], False),
    (["FFFFFFFF", "01010001"], False),
])
def test_debug_access_must_answer_before_and_after_the_reads(values, good):
    text = "".join(f"J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = {v} \n" for v in values)
    assert debug_access_answered(text) is good


@pytest.mark.parametrize("second, good", [("00130003", True), ("01010001", False)])
def test_each_value_of_the_halt_check_must_prove_the_halt(second, good):
    text = HEAD + f"J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = {second} \n"
    assert halt_proof(text, 2)[0]["halted"] is good
    assert halt_proof(HEAD, 2)[0]["halted"] is False  # one value is missing


@pytest.mark.parametrize("transcript, passed, failed", [
    (HEAD + _check(0) + _check(1) + LOAD, 2, 0),
    (HEAD + _check(0) + _check(1, "Verify failed.\n") + STOP, 1, 1),
    (HEAD + _check(0) + _check(1, "") + LOAD, 1, 1),  # no answer is no good answer
    (HEAD + _check(0) + LOAD + _check(1), 1, 0),  # after the write it proves nothing
    (HEAD + _check(0) + _check(0) + LOAD, 1, 0),  # the same sector twice is not both
    (HEAD + "Verify successful.\n" * 2 + LOAD, 0, 0),  # nobody knows what was checked
])
def test_only_its_own_answer_before_the_write_counts(transcript, passed, failed):
    checks = judge_prechecks(whole_sector_script(SCRIPT, SWAPS, OLD), transcript)
    assert (checks.expected, checks.passed, checks.failed) == (2, passed, failed)


def _judge(transcript, success):
    return judge(whole_sector_script(SCRIPT, SWAPS, OLD), transcript, "", success)


def test_a_failed_check_says_that_nothing_was_written():
    verdict = _judge(HEAD + _check(0) + _check(1, FAILED) + STOP, False)
    assert verdict.facts["written"] == "nothing" and verdict.old_data_changed
    assert verdict.check_error is None
    assert verdict.facts["oldDataChecks"] == {"passed": 1, "expected": 2}


@pytest.mark.parametrize("version, address", [("v974", 0x80310000), ("v1016", 0x80308000)])
def test_the_recorded_failed_checks(version, address):
    text = (FIXTURES / f"jlink_verify_old_failed_m55_he_{version}.txt").read_text(encoding="utf-8")
    script = whole_sector_script(SCRIPT, SWAPS, [(address, f"/other/folder/{version}-c2-old.bin")])
    verdict = judge(script, text, "TAN_JLINK_STARTS=1\n", False, returncode=1)
    assert verdict.old_data_changed and verdict.facts["written"] == "nothing"
    assert verdict.facts["oldDataChecks"] == {"passed": 0, "expected": 1} and not verdict.may_run


def test_a_check_that_fails_for_another_reason_is_no_changed_data():
    answer = "Loading binary file /t/old-p.bin\nCould not read memory.\n"
    verdict = _judge(HEAD + _check(0) + _check(1, answer) + STOP, False)
    assert not verdict.old_data_changed and verdict.check_error == "Could not read memory."
    assert verdict.facts["written"] == "nothing"


@pytest.mark.parametrize("echo, counts", [
    ('verifybin "C:\\Users\\M\ufffdller\\tan-sectors-x\\old-a.bin" 0x80010000', True),
    ("VerifyBin D:/a b/old-a.bin   0x80010000\r", True),
    ("verifybin /t/old-p.bin 0x80010000", False),  # another file
    ("verifybin /t/old-a.bin 0x80014000", False),  # another sector
    ("loadfile /t/old-a.bin 0x80010000", False),
])
def test_the_echo_is_matched_without_the_folder(echo, counts):
    text = HEAD + f"J-Link>{echo}\nVerify successful.\n" + LOAD
    checks = judge_prechecks(whole_sector_script(SCRIPT, SWAPS, OLD), text)
    assert (checks.passed, checks.failed) == (int(counts), 0)


def test_a_failed_check_without_the_end_of_jlink_proves_nothing():
    verdict = _judge(HEAD + _check(0) + _check(1, "Verify failed.\n"), False)
    assert verdict.facts["written"] == "unknown" and not verdict.old_data_changed


def test_a_write_without_every_check_is_a_problem():
    good = _judge(HEAD + _check(0) + _check(1) + LOAD + NEW + END, True)
    assert good.problem is None and not good.unchecked_write
    bad = _judge(HEAD + _check(0) + LOAD + NEW + END, True)
    assert "only 1 of 2 old sectors" in bad.problem and bad.unchecked_write
    assert not bad.overwrote


@pytest.mark.parametrize("after, success, unchecked", [
    (LOAD + NEW + END, False, True),
    (_check(1) + END, True, True),   # J-Link went on, and the `loadbin` lines are lost
    (_check(1) + END, False, True),
    (STOP, False, False),            # nothing was written
])
def test_a_write_after_a_failed_check_put_the_older_data_back(after, success, unchecked):
    verdict = _judge(HEAD + _check(0, FAILED) + after, success)
    assert (verdict.unchecked_write, verdict.overwrote) == (unchecked, unchecked)


def test_a_missing_check_alone_does_not_say_that_j_link_wrote():
    assert not _judge(HEAD + _check(0) + STOP, False).unchecked_write


# ── "nothing was written" ───────────────────────────────────────────────────

OTHER_WORDS = LOAD.replace("J-Link>loadbin", "J-Link>program").replace("Downloading", "Sending")


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("transcript", [
    HEAD + _check(0) + _check(1) + END,  # a wrapper lost the middle of the output
    HEAD + _check(0) + _check(1) + STOP,
    HEAD + _check(0) + STOP,
    HEAD + STOP,
    HEAD + _check(0, FAILED) + _check(1) + END,  # J-Link went on after the failed check
    HEAD + _check(0, FAILED) + END,
    HEAD + _check(0) + _check(1) + OTHER_WORDS + STOP,  # a newer J-Link
    HEAD + _check(0) + _check(1, "") + STOP,  # nothing shows that the check failed
    HEAD + _check(0) + _check(1, "some info\n") + STOP,
    # The lines between are lost: these words belong to a `loadbin` and to the reset.
    HEAD + _check(0) + _check(1, "Error: Failed to download RAMCode.\n") + STOP,
    HEAD + _check(0) + _check(1, "****** Error: Failed to halt CPU.\n") + STOP,
])
def test_what_was_written_is_not_known_when_the_failed_command_is_not_shown(transcript, success):
    verdict = _judge(transcript, success)
    assert verdict.facts["written"] == "unknown"
    assert not verdict.old_data_changed and verdict.check_error is None


@pytest.mark.parametrize("answer", [FAILED, "Could not read memory.\n"])
def test_exit_status_0_never_means_that_nothing_was_written(answer):
    text = HEAD + _check(0) + _check(1, answer) + STOP
    assert _judge(text, False).facts["written"] == "nothing"
    verdict = _judge(text, True)
    assert verdict.facts["written"] == "unknown" and verdict.problem
    assert not verdict.old_data_changed and verdict.check_error is None
    assert verdict.reset == "unknown"


# ── the checks of the new data ──────────────────────────────────────────────


@pytest.mark.parametrize("load, new, passed", [
    (LOAD, NEW, 2),
    (OTHER_WORDS, NEW, 2),
    (LOAD + "Verify successful.\n" * 2, "", 0),  # `loadbin` says it itself
    (LOAD + "Verify successful.\n", _new("a"), 1),
    (LOAD, _new("a") + _new("a"), 1),
    (LOAD, _new("a") + _new("p", at="0x80010000"), 1),
    (LOAD, _new("a") + "J-Link>verifybin /t/other.bin 0x8057C000\nVerify successful.\n", 1),
    (LOAD, _new("a") + _new("p", FAILED), 1),
    (LOAD, _new("a") + _new("p") + _new("p", FAILED), 1),
    (LOAD, NEW + LOAD, 0),  # before the last `loadbin` it proves nothing
])
def test_each_new_file_needs_its_own_good_answer(load, new, passed):
    verdict = _judge(HEAD + _check(0) + _check(1) + load + new + END, True)
    assert verdict.facts["newDataChecks"] == {"passed": passed, "expected": 2}
    assert (verdict.problem is None) is (passed == 2)


@pytest.mark.parametrize("said", [
    LOAD + "ERROR: Verify failed.\n" + NEW,  # the loader itself
    LOAD + "ERROR: Verify failed.\n" + LOAD + NEW,  # the first of two
    LOAD + NEW + "Verify failed.\n",
])
def test_any_failed_check_after_the_first_write_is_a_problem(said):
    verdict = _judge(HEAD + _check(0) + _check(1) + said + END, True)
    assert "`Verify failed`" in verdict.problem and verdict.facts["written"] == "unknown"
