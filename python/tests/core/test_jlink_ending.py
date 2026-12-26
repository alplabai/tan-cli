# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: does the output of a J-Link call show that J-Link has ended, and that nothing
of the output is missing? The cases are those of the review of the pull request."""
from __future__ import annotations

import pytest

from tan.core.jlink_ending import SessionEnd, session_end, starts
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED, STOPPED_AT_HALT

#: J-Link opened the probe and printed nothing more (`tan.core.jlink_crash`).
OPENED = (
    "SEGGER J-Link Commander V10.16\nProcessing script file...\n"
    "J-Link>exec DisableAutoUpdateFW\nOK (returned: 0)\nJ-Link>SelectEmuBySN 1\n"
    "Connecting to J-Link ...O.K.\nFirmware: x\nS/N: 1\n"
)
NOISE = "wrapper: using port 1\n"


def _starts(n):
    return f"TAN_JLINK_STARTS={n}\n"


@pytest.mark.parametrize("stdout, stderr, rc", [
    (STOPPED_AT_HALT, "", 1),
    (HALTED + DONE, "", 0),
    (STOPPED_AT_HALT, NOISE + _starts(1), 1),
    (STOPPED_AT_HALT + _starts(1), "", 1),              # one stream (a pty)
    ("", STOPPED_AT_HALT + _starts(1), 1),
    (STOPPED_AT_HALT + STOPPED_AT_HALT, _starts(2), 1),
    (OPENED, "Segmentation fault\n", 139),
    (OPENED, _starts(1), -11),
    ("", "wrapper: the board is in use\n" + _starts(0), 1),
])
def test_a_whole_output(stdout, stderr, rc):
    end = session_end(stdout, stderr, rc)
    assert end.ended and end.whole


@pytest.mark.parametrize("stdout, stderr, rc", [
    (STOPPED_AT_HALT, NOISE, 1),                        # which came first is not known
    (HALTED + LOADED, "", 139),                         # a crash on the target
    (OPENED, _starts(2), 139),                          # the output of one start is missing
])
def test_j_link_has_ended_but_a_part_may_be_missing(stdout, stderr, rc):
    end = session_end(stdout, stderr, rc)
    assert end.ended and not end.whole


@pytest.mark.parametrize("stdout, stderr, rc", [
    ("", "", 1),
    ("", "killed\n", 1),
    (HALTED + LOADED, "Connection to host closed by remote host.\n", 255),
    (OPENED, "Connection to host closed.\n", 255),      # cut at the end of a line, no crash
    (OPENED, "", 1),
    (OPENED, "", -15),                                  # a wrapper was killed, not J-Link
    (OPENED, "", 137),
    (STOPPED_AT_HALT + "wrapper: attempt 2\n", "wrapper: connection lost\n", 1),
    (STOPPED_AT_HALT + "SEGGER J-Link Commander V10.16\nDLL version\n", "", 1),
    (STOPPED_AT_HALT, "J-Link>connect\n", 1),
    (STOPPED_AT_HALT, _starts(2), 1),
    (STOPPED_AT_HALT, _starts(0), 1),
    (STOPPED_AT_HALT, _starts(1) + _starts(1), 1),
    (HALTED, _starts(0), 1),
])
def test_j_link_may_still_run(stdout, stderr, rc):
    end = session_end(stdout, stderr, rc)
    assert not end.ended and not end.whole


LIBRARY = "JLinkExe: error while loading shared libraries: libjlinkarm.so\n"


@pytest.mark.parametrize("rc", [126, 127, 0xC0000135, 0xC0000135 - (1 << 32), 0xC000007B])
def test_j_link_could_not_start(rc):
    for err in ("", LIBRARY, LIBRARY + _starts(1)):
        end = session_end("", err, rc)
        assert end.ended and end.whole and not end.started
    # With output of J-Link, or after a second start, the code says nothing about J-Link.
    for out, err in ((HALTED + LOADED, ""), (OPENED, ""), ("", LIBRARY + _starts(2))):
        end = session_end(out, err, rc)
        assert not end.ended and end.started


def test_ctrl_c_does_not_prove_that_j_link_never_ran():
    assert not session_end("", "", 0xC000013A).ended


def test_what_tan_itself_knows_comes_first():
    assert session_end("", "", -1, started=False).whole
    assert not session_end("", "", -1, started=False).started
    assert not session_end("", STOPPED_AT_HALT, -1, timed_out=True).ended


def test_the_session_counts_more_than_the_output():
    good, cut = HALTED + LOADED + DONE, HALTED + LOADED
    assert session_end(good, "", 0, ended=False) == SessionEnd(False, False)
    assert session_end(cut, "", 1, ended=True) == SessionEnd(True, False)
    assert session_end("", "", 1, started=False, ended=False).ended  # it never ran


def test_the_number_of_starts():
    assert [starts(t) for t in ("", _starts(1), "x\n" + _starts(3))] == [1, 1, 3]
