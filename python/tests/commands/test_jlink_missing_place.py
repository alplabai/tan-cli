# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: with a labgrid place, `tan reset` and `tan flash --raw` check that the probe is the swd port
of the place. While the probe restarts, labgrid has no such port. So the wait comes first, then the check.
No hardware, no labgrid: `Bench` and its clock, and `Labgrid` in place of `labgrid-client`."""
from __future__ import annotations

import pytest

from tan.commands import flash_raw, jlink_missing, reset_cmd
from tan.commands import jlink_runner as jr
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands import test_reset_command as reset
from tests.commands.detached_jlink import posix
from tests.commands.test_jlink_missing import (  # noqa: F401 -- the fixtures
    OTHER_PATH, PATH, _errors, bench, host, nothing_starts,
)

pytestmark = posix
COMMANDS = ["reset", "flash --raw"]
RESERVATION = {"reset": "reset.reservation-required", "flash --raw": "flash.raw-reservation-required"}


class Labgrid:
    """It shows the port only while the probe is on USB. `late`: it sees the probe that much later."""

    def __init__(self, bench) -> None:
        self.bench, self.port, self.holder, self.late = bench, PATH, reset._holder(), 0.0
        self.asked: list[float] = []

    def show(self, _place):
        self.asked.append(self.bench.now)
        self.bench.now -= self.late
        there = self.bench.on_usb()
        self.bench.now += self.late
        text = reset._show(path=self.port, holder=self.holder)
        return text if there else text.replace(f"'{self.port}'", "None"), ""


@pytest.fixture
def run(host, monkeypatch, bench):  # noqa: F811
    """`run(command)`: the errors. `run.labgrid`: the stand-in."""
    labgrid = Labgrid(bench)

    def start(command, usb=PATH):
        monkeypatch.setattr(flash_raw, "_labgrid_show", labgrid.show)
        if command == "reset":
            return _errors(reset_cmd._run(100, None, usb, None, str(host))[2])
        return _errors(raw._run(host, start.specs, enumerate_probes=None, probe_usb_path=usb)[2])

    _blobs, paths = raw._setup(host, monkeypatch)
    (host / "leases").rename(host / "leases-of-raw")
    reset._real_gate(host, monkeypatch)
    monkeypatch.chdir(host / "flow")  # tan does not trust a wrapper below the current folder
    start.specs, start.labgrid = raw._specs(paths), labgrid
    return start


class Started(BaseException):
    pass


@pytest.mark.parametrize("command", COMMANDS)
def test_the_place_is_checked_when_the_probe_is_back(run, monkeypatch, bench, capsys, command):  # noqa: F811
    asked, choices, chosen = run.labgrid.asked, [], jlink_missing.chosen
    monkeypatch.setattr(jlink_missing, "chosen", lambda *a, **k: choices.append(1) or chosen(*a, **k))

    def spawn(*_a, **_k):
        assert len(asked) == len(choices) == 1  # the check is of this one choice, before each J-Link
        assert bench.now - bench.stops[0] > 10.0  # and that starts no earlier than before
        raise Started

    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    now = bench.stopped_and_away()
    with pytest.raises(Started):
        print(run(command))
    assert 0.9 < asked[0] - now < 2.0
    assert capsys.readouterr().err.count("tan waits up to") == 1


@pytest.mark.parametrize("command", COMMANDS)
def test_a_probe_that_stays_away_is_refused_after_one_wait(
        run, bench, capsys, nothing_starts, command):  # noqa: F811
    bench.gone = True
    now = bench.stopped_and_away()
    for _ in range(2):  # the second command does not wait again
        ((code, said),) = run(command)
        assert bench.now - now == pytest.approx(13.0, abs=0.3)
        if command == "reset":
            assert code == "reset.reservation-required"
            assert "labgrid shows no USB path for the swd port of the place aen-evk-02" in said
            assert "Check that the probe is connected and has power, then run the command again." in said
            assert "Needs:" not in said and said.endswith("Nothing was spawned.")
        else:  # it chooses first, so it does not come to the place
            assert code == "flash.probe-not-found" and run.labgrid.asked == []
    assert capsys.readouterr().err.count("tan waits up to") == 1 and nothing_starts == []


@pytest.mark.parametrize("command", COMMANDS)
def test_a_place_with_another_port_is_refused_at_once(run, bench, nothing_starts, command):  # noqa: F811
    run.labgrid.port = OTHER_PATH
    bench.stopped_and_away()
    bench.passes(2.0)  # the probe is back
    now = bench.now
    ((code, said),) = run(command)
    assert code == RESERVATION[command] and bench.now == now and nothing_starts == []
    assert f"--probe-usb-path {PATH}) is not the leased place's swd port ({OTHER_PATH})" in said


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("change, text", [
    ({"port": OTHER_PATH}, "is not the leased place's swd port"),
    ({"holder": "other-host/someone"}, "you do not hold the labgrid place"),
    ({"late": 1.0}, "labgrid shows no USB path for the swd port")])
def test_the_check_after_the_wait_is_the_whole_check(
        run, bench, nothing_starts, command, change, text):  # noqa: F811
    vars(run.labgrid).update(change)
    now = bench.stopped_and_away()
    ((code, said),) = run(command)
    assert code == RESERVATION[command] and text in said
    assert 0.9 < bench.now - now < 2.0 and nothing_starts == []


def test_a_reset_without_a_path_is_refused_without_a_wait(run, bench, nothing_starts):  # noqa: F811
    """The place needs `--probe-usb-path`, so a wait would not help."""
    now = bench.stopped_and_away()
    ((code, _said),) = run("reset", usb=None)
    assert code == "reset.reservation-required" and bench.now == now and nothing_starts == []


def test_a_reset_without_a_place_does_not_ask_labgrid(run, monkeypatch, bench):  # noqa: F811
    def spawn(*_a, **_k):
        raise Started

    monkeypatch.delenv(reset_cmd.PLACE_ENV)
    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    bench.stopped_and_away()
    with pytest.raises(Started):
        print(run("reset"))
    assert run.labgrid.asked == []
