# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the end of a J-Link that reads the board can reset it. After a write that failed, that
could hit a chip with an incomplete program, so tan never stops the read-back then. After a good write
the read-back ends with tan. The real command in its own process, as in `test_flash_detached.py`."""
from __future__ import annotations

import json
import os
import signal
from pathlib import Path

import pytest

from tan.commands import jlink_proc_tree as pt
from tests.commands.detached_jlink import WAIT_S, posix, until
from tests.commands.test_flash_detached import (  # noqa: F401 -- `write` is a fixture
    COUNT, Flash, _codes, _ends, write,
)
from tests.commands.test_flash_read_session import OPENING
from tests.commands.test_jlink_detached import _terminal


class Compare:
    """The read-back of the first `tan flash`, which waits until `goes_on`."""

    def __init__(self, run: Flash) -> None:
        self.run, self.hold = run, run.folder / "hold-compare"
        self.hold.touch()
        run.go()

    def runs(self) -> None:
        until(lambda: self.run.kinds()[-1:] == ["compare"], f"the read-back; {self.run.said()}")

    def goes_on(self) -> None:
        self.hold.unlink(missing_ok=True)

    @property
    def folders(self) -> list[Path]:
        return list(self.run.state.glob("tan/jlink-reads/*"))

    @property
    def notes(self) -> list[dict]:
        return [json.loads(p.read_text(encoding="utf-8")) for p in self.run.state.glob(
            "tan/jlink-notes/*.json")]

    def goes_on_after_tan(self) -> None:
        """tan has gone. The next one sees that J-Link, calls it a read and starts nothing. When it has
        ended, it is the turn of the next flash."""
        (folder,), (note,) = self.folders, self.notes
        assert note["session"] == str(folder) and note["reads"] and not note["ended"]
        (record,) = self.run.records()  # the write is over
        assert "session" not in record and (record.get("writeEnded") or not record["jlinkMayRun"])
        lists, kinds = self.run.lines("lists"), self.run.kinds()
        code, envelope = self.run.again()
        assert code == 1 and {*_codes(envelope)} <= {
            "flash.jlink-still-running", "flash.backup-open"}, envelope
        said = envelope["data"]["entries"][0]["message"]
        assert "It only reads, but the write before it is not known to be good" in said
        assert "do not end it" in said and str(folder / "stdout.log") in said
        assert (self.run.lines("lists"), self.run.kinds()) == (lists, kinds)
        assert self.run.lines("signals") == []
        self.goes_on()
        until(lambda: "first compare end" in self.run.lines("order"), "the end of the read-back")
        for left in self.run.sessions:  # of the write, by a killed tan: deleted when it is old
            os.utime(left, (1.0, 1.0))
        self.run.next_is_good()
        assert self.folders == [] and self.notes == [] and self.run.lines("signals") == []


@pytest.fixture
def compare(write):  # noqa: F811
    held = Compare(write)
    yield held
    held.goes_on()


@pytest.fixture
def after_a_bad_write(compare):
    (compare.run.folder / "bad").touch()
    return compare


@posix
def test_the_first_ctrl_c_waits(after_a_bad_write):
    compare, run = after_a_bad_write, after_a_bad_write.run
    with _terminal(run, half=compare.runs) as terminal:
        terminal.write(b"\x03")
        run.hears("J-Link goes on: the write before it is not known to be good")
        assert _codes(run.again()[1]) == ["flash.probe-busy"]
        compare.goes_on()
        _ends(run, 1)
    assert run.lines("signals") == [] and compare.folders == [] and compare.notes == []
    assert run.kinds() == ["id", "read", "write", "compare"]
    run.next_is_good()


@posix
def test_the_second_ctrl_c_ends_only_tan(after_a_bad_write):
    compare, run = after_a_bad_write, after_a_bad_write.run
    with _terminal(run, half=compare.runs) as terminal:
        terminal.write(b"\x03")
        run.hears("tan waits for it. Press Ctrl-C again to end only tan.")
        terminal.write(b"\x03")
        _ends(run, 130)
        assert "tan ends, J-Link goes on" in run.said() and "Keep the board switched on" in run.said()
        assert "J-Link may still be reading the board." in run.said()
        compare.goes_on_after_tan()


@posix
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_waits_for_the_read_back(after_a_bad_write, name):
    compare, run = after_a_bad_write, after_a_bad_write.run
    run.start("json", start_new_session=True)
    compare.runs()
    os.killpg(run.tan.pid, getattr(signal, name))
    run.hears("tan was told to end. It does so when J-Link has ended")
    assert run.tan.poll() is None
    compare.goes_on()
    _ends(run, 1)
    envelope = json.loads(run.said().splitlines()[-1])
    assert envelope["data"]["interrupted"] == name and "cli.interrupted" in _codes(envelope)
    assert run.lines("signals") == [] and run.kinds()[-1] == "compare" and compare.notes == []
    run.next_is_good()


@posix
def test_a_killed_tan(after_a_bad_write):
    compare, run = after_a_bad_write, after_a_bad_write.run
    run.start(start_new_session=True)
    compare.runs()
    until(lambda: list(run.state.glob("tan/jlink-reads/*/process.json")), "the note of the process")
    os.killpg(run.tan.pid, signal.SIGKILL)
    run.tan.wait(WAIT_S)
    compare.goes_on_after_tan()


@posix
@pytest.mark.parametrize("before", [True, False])
def test_a_read_back_that_crashes_behind_a_wrapper(after_a_bad_write, before):
    """The wrapper does not count its starts, so only its exit code shows that J-Link has crashed. For a
    write that would be no proof of the end; for a read it is. The write is not proven good, so tan reads
    again only when the output shows that J-Link had not reached the board."""
    compare, run = after_a_bad_write, after_a_bad_write.run
    compare.goes_on()
    jlink, crashed = run.folder / "JLinkExe", run.folder / "crashed"
    (run.folder / "opening").write_text(
        OPENING + ("" if before else "J-Link>connect\n"), encoding="utf-8")
    fake = jlink.read_text(encoding="utf-8").replace(COUNT, "")
    jlink.write_text(fake.replace("#!/bin/sh\n", (
        '#!/bin/sh\nfor script in "$@"; do :; done\n'
        f'if grep -q now- "$script" && [ ! -e "{crashed}" ]; then\n'
        f'  touch "{crashed}"; cat "{run.folder / "opening"}"; exit 139\nfi\n')), encoding="utf-8")
    run.start("json")
    _ends(run, 1)
    entry = json.loads(run.said().splitlines()[-1])["data"]["entries"][0]
    assert crashed.exists()
    assert run.kinds() == ["id", "read", "write"] + ["compare"] * before
    if not before:
        assert "sessionRetries" not in entry["jlink"] and compare.folders == []
        assert "tan could not read the board, so it may hold an incomplete program" in entry["message"]
        return
    (again,) = entry["jlink"]["sessionRetries"]
    assert (again["session"], again["exitStatus"]) == ("read-back", "139")
    assert "holds all the new data" in entry["message"]
    assert compare.folders == [] and run.lines("signals") == []


def test_at_the_time_limit_only_tan_stops_waiting(after_a_bad_write):
    compare, run = after_a_bad_write, after_a_bad_write.run
    run.env["TAN_TEST_LIMIT_S"] = "4"
    run.start("json")
    _ends(run, 1)
    del run.env["TAN_TEST_LIMIT_S"]
    said = run.said()
    assert "J-Link did not end within 4s. tan waits no longer and does not stop it" in said
    assert "was killed" not in said and "stopped it" not in said
    assert run.kinds()[-1] == "compare"
    compare.goes_on_after_tan()


# ── after a good write ──────────────────────────────────────────────────────


@posix
def test_ctrl_c_stops_the_read_back_of_a_good_write(compare):
    run = compare.run
    with _terminal(run, half=compare.runs) as terminal:
        terminal.write(b"\x03")
        _ends(run, 130)
    assert len(run.lines("signals")) == 1 and run.lines("signals")[0].startswith("compare ")
    assert "J-Link goes on" not in run.said() and compare.folders == []
    compare.goes_on()
    run.next_is_good()


def test_the_time_limit_stops_the_read_back_of_a_good_write(compare):
    run = compare.run
    run.env["TAN_TEST_LIMIT_S"] = "4"
    run.start("json")
    _ends(run, 0)
    del run.env["TAN_TEST_LIMIT_S"]
    # macOS does not show a program that has left the process group, so tan can prove no complete end there
    # (`jlink_proc_tree`), however long it waits.
    assert "J-Link did not end within 4s, so " + (
        "tan stopped it and every program that it had started on this PC." if os.name == "nt" or pt.SEES_ALL
        else "tan tried to stop it, but a part of it may still run and hold the probe.") in run.said()
    envelope = json.loads(run.said().splitlines()[-1])
    assert envelope["data"]["entries"][0]["jlink"]["freshReadback"]["state"] == "unreachable"
    if os.name != "nt":  # Windows ends a program without a signal
        assert len(run.lines("signals")) == 1
    assert compare.folders == []
    compare.goes_on()
    run.next_is_good()
