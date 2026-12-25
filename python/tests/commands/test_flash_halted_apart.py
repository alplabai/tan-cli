# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: J-Link called the write good, but the first read of the board found other data, or the
core in lockup. Until the second read, with the core halted, has an answer, the board may hold an
incomplete program, so tan does not stop that read. The real command in its own process."""
from __future__ import annotations

import json
import os
import re
import signal

import pytest

from tests.commands.detached_jlink import posix, until
from tests.commands.test_flash_detached import COUNT, _codes, _ends, write  # noqa: F401 -- a fixture
from tests.commands.test_flash_read_apart import Compare
from tests.commands.test_jlink_detached import _terminal

GOES_ON = "J-Link goes on: the write before it is not known to be good"
KEEP_ON = "Keep the board switched on"


class Halted(Compare):
    """The same for the second read."""

    def __init__(self, run) -> None:
        super().__init__(run)
        self.goes_on()
        self.hold = run.folder / "hold-halted"
        self.hold.touch()

    def runs(self) -> None:
        until(lambda: self.run.kinds()[-1:] == ["halted"], f"the halted read; {self.run.said()}")


@pytest.fixture(params=[
    pytest.param((what, why), marks=posix if what == "raw" else (), id=f"{what}-{why}")
    for what in ("write", "raw") for why in ("other", "lockup")])
def halted(write, request):  # noqa: F811
    write.what, why = request.param
    (write.folder / "first-read").write_text(why, encoding="utf-8")
    if write.what == "raw":
        write.env["TAN_TEST_ARGS"] = "--readback"
    held = Halted(write)
    yield held
    held.goes_on()


def _envelope(run):
    return json.loads(run.said().splitlines()[-1])


@posix
def test_the_first_ctrl_c_waits_for_the_halted_read(halted):
    run = halted.run
    with _terminal(run, half=halted.runs) as terminal:
        terminal.write(b"\x03")
        run.hears(GOES_ON)
        halted.goes_on()
        _ends(run, 0)  # it found the new data
    assert run.lines("signals") == [] and halted.folders == [] and halted.notes == []
    assert run.kinds()[-2:] == ["compare", "halted"]


@posix
def test_the_second_ctrl_c_says_to_keep_the_board_on(halted):
    run = halted.run
    with _terminal(run, half=halted.runs) as terminal:
        terminal.write(b"\x03")
        run.hears(GOES_ON)
        terminal.write(b"\x03")
        _ends(run, 130)
    assert "may hold an incomplete program" in run.said() and KEEP_ON in run.said()
    assert run.lines("signals") == [] and len(halted.folders) == 1


@posix
def test_sigterm_waits_for_the_halted_read(halted):
    run = halted.run
    run.start("json", start_new_session=True)
    halted.runs()
    os.killpg(run.tan.pid, signal.SIGTERM)
    run.hears("tan was told to end. It does so when J-Link has ended")
    halted.goes_on()
    _ends(run, 1)
    envelope = _envelope(run)
    assert envelope["data"]["interrupted"] == "SIGTERM" and run.lines("signals") == []
    # The halted read found the new data, so nothing is in doubt any more.
    assert "incomplete" not in next(
        i["message"] for i in envelope["issues"] if i["code"] == "cli.interrupted")


def test_at_the_time_limit_the_halted_read_goes_on(halted):
    run = halted.run
    run.env["TAN_TEST_LIMIT_S"] = "4"
    run.start("json")
    run.tan.wait(60)
    assert "J-Link did not end within 4s. tan waits no longer and does not stop it" in run.said()
    assert run.kinds()[-1] == "halted" and run.lines("signals") == [] and len(halted.folders) == 1
    message = str(_envelope(run)["issues"]) + _envelope(run)["data"]["entries"][0]["message"]
    assert "eep the board" in message, message


@posix
def test_after_a_lost_ssh_connection_the_user_confirms_the_end(write):  # noqa: F811
    """The wrapper of the read-back ends with 255, as ssh does. The J-Link on the other PC may go on."""
    (write.folder / "bad").touch()
    jlink = write.folder / "JLinkExe"
    jlink.write_text(jlink.read_text(encoding="utf-8").replace(COUNT, "").replace(
        "#!/bin/sh\n", '#!/bin/sh\nfor script in "$@"; do :; done\n'
        f'if grep -q now- "$script" && [ ! -e "{write.folder}/lost" ]; then\n'
        f'  touch "{write.folder}/lost"; exit 255\nfi\n'), encoding="utf-8")
    write.go()
    write.start("json")
    _ends(write, 1)
    assert (write.folder / "lost").exists() and write.kinds() == ["id", "read", "write"]
    kinds, lists = write.kinds(), write.lines("lists")
    write.what = "probe"
    code, said = write.again()
    (issue,) = [i for i in said["issues"] if i["code"] == "flash.jlink-still-running"]
    assert code == 1 and "It only reads" in issue["message"], said
    assert (write.kinds(), write.lines("lists")) == (kinds, lists)
    wanted = re.findall(r"--jlink-ended (\w+)", issue["message"])
    write.env["TAN_TEST_ARGS"] = " ".join(f"--jlink-ended {i}" for i in wanted)
    code, said = write.again()
    assert code == 0 and [c["id"] for c in said["data"]["jlinkEnded"]["cleared"]] == wanted, said
    del write.env["TAN_TEST_ARGS"]
    code, said = write.again()
    assert code == 0 and "flash.jlink-still-running" not in _codes(said), said


@posix
def test_a_read_in_lockup_without_a_second_one_proves_nothing(write):  # noqa: F811
    """After a failed write. The data that this read shows can be wrong, also when it is the new data."""
    (write.folder / "bad").touch()
    (write.folder / "first-read").write_text("lockup", encoding="utf-8")
    compare = Compare(write)
    write.start("json", start_new_session=True)
    compare.runs()
    os.killpg(write.tan.pid, signal.SIGTERM)
    write.hears("tan was told to end")
    compare.goes_on()
    _ends(write, 1)
    entry = _envelope(write)["data"]["entries"][0]
    assert write.kinds()[-1] == "compare" and write.lines("signals") == []
    assert entry["jlink"]["failedWrite"]["state"] == "unreadable", entry
    assert "holds all the new data" not in entry["message"] and KEEP_ON in entry["message"]
    (record,) = write.records()
    assert record["state"] == "open"
