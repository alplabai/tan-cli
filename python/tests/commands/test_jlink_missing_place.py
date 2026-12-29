# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: with a labgrid place, `tan reset` and `tan flash --raw` check that the probe is the swd port
of the place. While the probe restarts, labgrid has no such port. So the wait comes first, then the check, again
and again for some seconds while only the port is missing.
No hardware, no labgrid: `Bench` and its clock, and `Labgrid` in place of `labgrid-client`."""
from __future__ import annotations

import pytest

from tan.commands import flash_raw, jlink_missing, reset_cmd
from tan.commands import jlink_runner as jr
from tan.core.flash_plan import FlashPlanError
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
    """It shows the port only while the probe is on USB. `late`: it sees the probe that much later. `takes`: the
    time for one answer. `at_third`: what happens before the third one."""

    def __init__(self, bench) -> None:
        self.bench, self.port, self.holder, self.late = bench, PATH, reset._holder(), 0.0
        self.changed, self.takes, self.blind, self.at_third = reset._CHANGED, 0.0, False, lambda: None
        self.asked: list[float] = []

    def show(self, _place):
        self.asked.append(self.bench.now)
        if len(self.asked) == 3:
            self.at_third()
        self.bench.now += self.takes - self.late
        there = self.bench.on_usb() and not self.blind
        self.bench.now += self.late
        text = reset._show(path=self.port, holder=self.holder, changed=self.changed)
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
    ({"changed": "2026-10-10 01:00:00.000001"}, "earlier acquisition")])
def test_the_check_after_the_wait_is_the_whole_check(
        run, bench, nothing_starts, command, change, text):  # noqa: F811
    vars(run.labgrid).update(change)
    now = bench.stopped_and_away()
    ((code, said),) = run(command)
    assert code == RESERVATION[command] and text in said
    assert 0.9 < bench.now - now < 2.0 and nothing_starts == [] and len(run.labgrid.asked) == 1


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("start, change", [
    (2.5, {"takes": 0.7}), (2.9, {"takes": 0.5}),  # it leaves while `labgrid-client` runs
    (3.5, {"late": 0.25}), (3.1, {"late": 1.0})])
def test_labgrid_is_asked_again_until_it_sees_the_probe(
        run, monkeypatch, bench, command, start, change):  # noqa: F811
    def spawn(*_a, **_k):
        assert bench.now - bench.stops[0] >= 10.0  # as without a place
        raise Started

    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    vars(run.labgrid).update(change)
    bench.stopped_and_away()
    bench.passes(start - 3.1)
    with pytest.raises(Started):
        print(run(command))
    assert len(run.labgrid.asked) > 1


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("takes, asks, seconds", [(0.0, 21, 5.0), (0.7, 9, 8.3), (30.0, 1, 30.0)])
def test_labgrid_is_not_asked_for_ever(
        run, bench, nothing_starts, command, takes, asks, seconds):  # noqa: F811
    run.labgrid.blind, run.labgrid.takes = True, takes
    now = bench.now
    ((code, said),) = run(command)
    assert code == RESERVATION[command] and nothing_starts == []
    assert "labgrid shows no USB path for the swd port" in said
    assert len(run.labgrid.asked) == asks and bench.now - now == pytest.approx(seconds, abs=0.01)


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("change, text", [
    ("holder", "you do not hold the labgrid place"), ("changed", "earlier acquisition"),
    ("port", "is not the leased place's swd port"), ("lease", "TAN_LEASE_NONCE is not set"),
    ("wrapper", "TAN_JLINK_WRAPPER is not set")])
def test_each_repeat_is_the_whole_check(
        run, monkeypatch, bench, nothing_starts, command, change, text):  # noqa: F811
    """The change comes with the third answer. The lease and the wrapper are checked before labgrid is asked,
    so tan sees theirs in the check after that."""
    labgrid = run.labgrid
    labgrid.blind = True

    def third():
        if change in ("lease", "wrapper"):
            monkeypatch.delenv({"lease": flash_raw.NONCE_ENV, "wrapper": flash_raw.WRAPPER_ENV}[change])
            return
        new = {"holder": "other-host/someone", "changed": "2026-10-10 01:00:00.000001", "port": OTHER_PATH}
        setattr(labgrid, change, new[change])
        labgrid.blind = change != "port"

    labgrid.at_third = third
    now = bench.now
    ((code, said),) = run(command)
    assert code == RESERVATION[command] and text in said and nothing_starts == []
    assert len(labgrid.asked) == 3 and bench.now - now <= 0.75


def test_a_reset_that_cannot_choose_its_probe_says_so(run, monkeypatch, nothing_starts):  # noqa: F811
    def broken(*_a, **_k):
        raise FlashPlanError("a forced error")

    monkeypatch.setattr(jlink_missing, "chosen", broken)
    assert run("reset") == [("reset.failed", "a forced error")] and nothing_starts == []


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
