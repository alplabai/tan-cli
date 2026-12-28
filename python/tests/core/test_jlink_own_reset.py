# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: did J-Link connect under reset on its own? Its lines after a reset that tan sent do not
count: a good Flow D write prints them, too."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import jlink_output as jo
from tests.core import jlink_crash_transcripts as crashes

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
WRITES = sorted(FIXTURES.glob("jlink_flowd_write_*_v*.txt"))
WRONG_AP = "connect-wrong-ap.txt"
FALLBACK = sorted(FIXTURES.glob(f"jlink_transcripts/*/{WRONG_AP}"))
OTHERS = sorted(p for p in [*FIXTURES.glob("jlink_*.txt"), *FIXTURES.glob("jlink_transcripts/*/*.txt")]
                if p not in WRITES and p.name != WRONG_AP and "PROVENANCE" not in p.name)
#: What tan sends: the end of a Flow D write, and a session without a reset.
WRITE, READ = "connect\nh\nloadbin a.bin 0x80010000, noreset\nRSetType 2\nr\ng\nexit\n", "connect\nh\nexit\n"
MARKS = ["Attach to CPU failed. Executing connect under reset.\n",
         "Failed to attach to CPU. Trying connect under reset.\n",
         "ATTACH TO CPU FAILED. EXECUTING CONNECT UNDER RESET.\n"]
MARK = MARKS[0]


def _read(path):
    return path.read_text(encoding="utf-8")


def _count(text, script=WRITE):
    return jo.resets_on_its_own(text, script)["connectUnderReset"]


def _name(path):
    return f"{path.parent.name}/{path.name}"


@pytest.mark.parametrize("path", WRITES, ids=_name)
@pytest.mark.parametrize("end", ["\n", "\r\n"])
def test_a_good_write_has_none(path, end):
    text = _read(path)
    assert text.lower().count("connect under reset") >= 4  # the trap: J-Link prints it after `r`
    assert jo.resets_on_its_own(text.replace("\n", end), WRITE) == {"resetPin": 0, "connectUnderReset": 0}


def test_there_are_recordings_of_both_versions():
    assert len(WRITES) == 2 and len(FALLBACK) == 2 and len(OTHERS) > 40


@pytest.mark.parametrize("path", OTHERS, ids=_name)
@pytest.mark.parametrize("script", [WRITE, READ], ids=["write", "read"])
def test_no_other_recording_has_one(path, script):
    assert jo.resets_on_its_own(_read(path), script) == {"resetPin": 0, "connectUnderReset": 0}


@pytest.mark.parametrize("name", [n for n in dir(crashes) if n.isupper() and isinstance(getattr(crashes, n), str)])
def test_no_recorded_crash_has_one(name):
    assert _count(getattr(crashes, name), READ) == 0


@pytest.mark.parametrize("path", FALLBACK, ids=_name)
@pytest.mark.parametrize("script", [WRITE, READ], ids=["write", "read"])
def test_the_recorded_fallback_is_found(path, script):
    assert _count(_read(path), script) == 1


@pytest.mark.parametrize("mark", MARKS)
@pytest.mark.parametrize("behind", [
    "J-Link>connect\n", "J-Link>h\n", "J-Link>loadbin v1016.bin 0x80300000, noreset\n",
    "J-Link>verifybin v1016.bin 0x80300000\n"])
@pytest.mark.parametrize("path", WRITES, ids=_name)
def test_one_before_tans_own_reset_is_found(path, behind, mark):
    text = _read(path).replace("v974.bin 0x80310000", "v1016.bin 0x80300000")
    assert behind in text
    assert _count(text.replace(behind, behind + mark, 1)) == 1


@pytest.mark.parametrize("lost", [
    ("J-Link>RSetType 2\n",), ("J-Link>r\n",), ("J-Link>RSetType 2\n", "J-Link>r\n")])
@pytest.mark.parametrize("path", WRITES, ids=_name)
def test_a_lost_echo_of_the_reset_makes_no_false_one(path, lost):
    text = _read(path)
    for line in lost:
        assert line in text
        text = text.replace(line, "")
    assert _count(text) == 0


def test_a_line_of_a_reset_that_tan_did_not_send_hides_nothing():
    """`Reset:` lines in front of the marker: J-Link's own. Only without the echoes do they stand for tan's."""
    text = f"J-Link>connect\nReset: Reset device via reset pin\n{MARK}J-Link>h\n"
    assert _count(text, READ) == 1
    assert _count(f"{text}J-Link>RSetType 2\nJ-Link>r\nReset: x\n{MARK}", WRITE) == 1


def test_each_start_of_a_wrapper_counts_for_itself():
    good = _read(WRITES[0])
    assert _count(good * 2) == 0
    bad = good.replace("J-Link>connect\n", f"J-Link>connect\n{MARK}", 1)
    assert _count(good + bad) == 1 and _count(bad + good) == 1 and _count(bad * 2) == 2


def test_unknown_lines_are_ignored():
    assert _count("a new line\nJ-Link>new command\nConnected with reset\n") == 0 and _count("") == 0
