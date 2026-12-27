# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1755: while a program restarts all the time, single reads of DHCSR gave 0, and `tan probe dump
--halt` ended before the halt. It then reads the state again, up to 3 times in all, and only when nothing else
is wrong. No hardware: `HaltJlink` answers, with two recorded sessions of J-Link V10.16."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tan.commands import build_output, jlink_runner, probe_cmd
from tan.core import jlink_session as js
from tests.commands import jlink_double
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    HEALTHY, LOCKUP, PROBE, _manifest, codes, env,
)
from tests.commands.test_probe_dump import SECTOR, _files, content
from tests.commands.test_probe_dump_halt import HALTED, READ, HaltJlink, _dump, refused
from tests.core.jlink_crash_transcripts import PRE_TARGET_CRASH

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

FIXTURES = Path(__file__).parents[1] / "fixtures"
RUNS, NO_ANSWER, RESTARTED = 0x02110001, 0xFFFFFFFF, 0x02190001
RECORDED = {
    first: (FIXTURES / f"jlink_state_dhcsr_zero_m55_he_v1016_{name}.txt").read_text(encoding="utf-8")
    for first, name in ((RESTARTED, "lockup"), (RUNS, "running"))}
GOOD, SECOND, FIRST = (HEALTHY, HEALTHY), (RUNS, 0), (0, RUNS)
SAID = "DHCSR (0xE000EDF0) could not be read twice"


class Jlink(HaltJlink):
    """The first sessions without a halt read `states`, the others are good. A pair with a 0 behind a recorded
    first value is the recorded session. `change` gets the output of each session without a halt."""

    def __init__(self, monkeypatch, *states, change=None, **kw):
        super().__init__(monkeypatch, **kw)
        self.states, self.change, self.waits = list(states), change, []
        monkeypatch.setattr(jlink_runner, "_sleep", self.waits.append)

    def _spawn(self, argv, script, *a, **kw):
        if script.count(READ) != 2 or "h" in script.splitlines():
            return super()._spawn(argv, script, *a, **kw)
        self.before = self.states.pop(0) if self.states else GOOD
        out = super()._spawn(argv, script, *a, **kw)
        if len(self.before) == 2 and self.before[1] == 0 and self.before[0] in RECORDED and self.ap == "he":
            out.stdout = RECORDED[self.before[0]].replace("0x4C013477", self.dpidr)
        if self.change:
            self.change(out)
        return out

    def looks(self):
        return [s for s in self.scripts if s.count(READ) == 2 and "h" not in s.splitlines()]


def test_the_recorded_sessions():
    for first, text in RECORDED.items():
        assert [line for line in text.splitlines() if line.startswith(("J-Link>mem32", "E000EDF0"))] == [
            f"J-Link>{READ}", f"E000EDF0 = {first:08X} ", f"J-Link>{READ}", "E000EDF0 = 00000000 "]


@pytest.mark.parametrize("states, words", [
    ([SECOND], "at the first try"), ([(RESTARTED, 0)], "at the first try"), ([FIRST], "at the first try"),
    ([(0, 0)], "at the first try"), ([(NO_ANSWER, NO_ANSWER)], "at the first try"),
    ([SECOND, (RESTARTED, 0)], "at the first 2 tries"), ([SECOND, FIRST], "at the first 2 tries")])
def test_a_state_that_is_no_real_value_is_read_again(env, monkeypatch, states, words):
    tries = len(states) + 1
    jl = Jlink(monkeypatch, *states)
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and codes(issues) == ["probe.jlink-retried"], issues
    assert issues[0].severity == "info" and issues[0].message == (
        f"{SAID} in one session {words}, so tan ran the state session again ({tries} tries in all)")
    assert (env / "x.bin").read_bytes() == content(0x80010000, SECTOR)
    assert data["state"]["tries"] == tries and data["state"]["resume"] is True
    assert [s["raw"] for s in data["state"]["dhcsr"]] == [f"0x{HEALTHY:08X}"] * 2  # the last try
    assert "tries" not in data["halt"] and len(jl.halts()) == 1
    assert len(jl.looks()) == tries and len(set(jl.looks())) == 1 and jl.waits == []
    rows = [a["attempt"] for a in data["connection"]["attempts"] if a["session"] == "state"]
    assert rows == list(range(1, tries + 1)) and data["connection"]["cause"] is None


@pytest.mark.parametrize("states", [
    [SECOND] * 3, [FIRST, SECOND, (RESTARTED, 0)], [(NO_ANSWER, NO_ANSWER)] * 3])
def test_after_three_tries_nothing_is_halted(env, monkeypatch, states):
    (env / "x.bin").write_bytes(b"old")
    jl = Jlink(monkeypatch, *states)
    rc, data, issues, _ = _dump(env, force=True)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and issues[0].message.startswith(
        f"{SAID} in one session, in 3 tries, so tan does not know whether the core runs. tan did not halt "
        f"it, and {env / 'x.bin'} was not written")
    assert len(jl.looks()) == 3 and jl.halts() == []
    assert data["state"]["tries"] == 3 and data["state"]["resume"] is None and "halt" not in data
    assert (env / "x.bin").read_bytes() == b"old" and _files(env) == ["x.bin"]


@pytest.mark.parametrize("before", [GOOD, (LOCKUP, LOCKUP), (RUNS, RESTARTED), (HALTED, HALTED)])
def test_real_values_are_read_in_one_session(env, monkeypatch, before):
    jl = Jlink(monkeypatch, before)
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and "probe.jlink-retried" not in codes(issues)
    assert len(jl.looks()) == 1 and set(data["state"]) == {"dhcsr", "resume"}


def test_a_core_that_was_halted_gets_no_go_after_another_look(env, monkeypatch):
    """Only the values of the last session count."""
    jl = Jlink(monkeypatch, SECOND, (HALTED, HALTED))
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and codes(issues) == ["probe.jlink-retried", "probe.left-halted"]
    assert data["state"]["resume"] is False and "go" not in jl.halts()[0].splitlines()


@pytest.mark.parametrize("states", [(), (SECOND,)])
def test_with_the_access_port_of_the_silicon(env, monkeypatch, states):
    """A build for an E8 names the access port of the core, so each session gets more lines. Only the J-Link
    program is a stand-in here, so `jlink_process` itself checks each script."""
    (env / "metadata").mkdir()
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc",
                        lambda *a, **k: ("alif:ensemble:e8", "V", [], 0, []))
    jl = Jlink(monkeypatch, *states)
    jlink_double.as_a_process(monkeypatch, jl._spawn)
    rc, data, issues, _ = _dump(env, build_root=_manifest(env))
    assert rc == 0 and codes(issues) == ["probe.jlink-retried"] * len(states), issues
    assert data["apPin"]["source"] == "silicon" and len(jl.looks()) == len(states) + 1
    assert all("exec CORESIGHT_AddAP" in s and "exec InhibitConnectRetries = 1" in s
               for s in jl.looks() + jl.halts())


def test_both_repeats_in_one_command(env, monkeypatch):
    """Each one has its own number of tries."""
    jl = Jlink(monkeypatch, SECOND, SECOND, held=(RUNS, RUNS))
    rc, data, issues, _ = _dump(env)
    assert rc == 1 and codes(issues) == ["probe.jlink-retried", "probe.halt-failed"]
    assert len(jl.looks()) == len(jl.halts()) == 3 and _files(env) == []
    assert data["state"]["tries"] == data["halt"]["tries"] == 3


@pytest.mark.parametrize("states", [[(HEALTHY,)], [()], [(0,)]])
def test_a_value_that_is_missing_is_not_read_again(env, monkeypatch, states):
    jl = Jlink(monkeypatch, *states)
    [said] = refused(_dump(env), env, "probe.read-failed")
    assert len(jl.looks()) == 1 and "tries" not in said and jl.halts() == []


def _fails(out):
    out.returncode = 1


def _is_late(out):
    out.timed_out, out.returncode = True, -9


def _may_run(out):
    out.stopped = False


def _resets(out):
    out.stdout = out.stdout.replace("J-Link>connect\n", (
        "J-Link>connect\nAttach to CPU failed. Executing connect under reset.\n"))


@pytest.mark.parametrize("kw, want", [
    ({"dpidr": "0x0BE12477"}, ["probe.dpidr-mismatch"]), ({"ap": "hp"}, ["probe.core-mismatch"]),
    ({"ap": "unidentified"}, ["probe.core-mismatch"]), ({"change": _fails}, ["probe.read-failed"]),
    ({"change": _is_late}, ["probe.read-failed"]),
    ({"change": _may_run}, ["probe.jlink-not-stopped", "probe.read-failed"]),
    ({"change": _resets}, ["probe.connect-under-reset", "probe.read-failed"])])
def test_another_fault_is_not_tried_again(env, monkeypatch, kw, want):
    jl = Jlink(monkeypatch, SECOND, **kw)
    rc, data, issues, _ = _dump(env)
    assert rc == 1 and _files(env) == [] and jl.halts() == [] and codes(issues) == want, issues
    assert len([s for s in jl.looks()]) <= 1 and "tries" not in data.get("state", {})
    assert not any("tries" in i.message for i in issues), issues


@pytest.mark.parametrize("left, looks", [(js.MIN_START_S - 1, 1), (js.MIN_START_S + 1, 2)])
def test_no_time_for_another_look(env, monkeypatch, left, looks):
    """The time limit of the command counts for all sessions, and the answer is the state that was read."""
    jl, clock = Jlink(monkeypatch, *[SECOND] * 5), [1000.0]
    monkeypatch.setattr(jlink_runner, "_clock", lambda: clock[0])
    session = probe_cmd.session

    def late(run, label, *a, **kw):
        res = session(run, label, *a, **kw)
        if label == "state" and len(jl.looks()) == 1:
            clock[0] = run.jlink.started + run.jlink.limit_s - left - run.jlink.need_s + js.MIN_START_S
        elif label == "state":
            clock[0] += js.COMMAND_LIMIT_S
        return res

    calls = []
    monkeypatch.setattr(probe_cmd, "session", lambda run, label, *a, **kw: (
        calls.append(label), late(run, label, *a, **kw))[1])
    [said] = refused(_dump(env), env, "probe.read-failed")
    assert len(jl.looks()) == looks and jl.halts() == [] and ("in 2 tries" in said) == (looks == 2)
    assert calls.count("state") == looks + 1  # the last one got no time, and there is no third one


NAMED = f"{SAID} in one session at the first try"


def _crashed(out):
    out.returncode = 139


def _other_probe(out):
    out.stdout = f"S/N: 123456789\n{out.stdout}"


def _other_chip(out):
    out.stdout = out.stdout.replace("0x4C013477", "0x0BE12477")


@pytest.mark.parametrize("change, want", [
    (_fails, "probe.read-failed"), (_crashed, "probe.read-failed"),
    (_is_late, "probe.read-failed"), (_other_probe, "flash.probe-verify-failed"),
    (_other_chip, "probe.dpidr-mismatch")])
def test_a_later_try_that_fails_names_the_repeat(env, monkeypatch, change, want):
    """The first try had a 0, and the second one another fault."""
    seen = []

    def second(out):
        seen.append(1)
        if len(seen) == 2:
            change(out)

    jl = Jlink(monkeypatch, SECOND, change=second)
    rc, _data, issues, _ = _dump(env)
    assert rc == 1 and _files(env) == [] and jl.halts() == [] and len(jl.looks()) == 2
    [error] = [i for i in issues if i.severity == "error"]
    assert error.code == want and error.message.count(NAMED) == 1, issues


def test_a_crash_before_the_target_and_a_0(env, monkeypatch):
    """J-Link crashes, the next start reads a 0, and the third one is good: three rows of one session."""
    seen = []

    def change(out):
        seen.append(1)
        if len(seen) == 1:
            out.stdout, out.returncode = PRE_TARGET_CRASH.replace("600000000", PROBE.serial), 139

    jl = Jlink(monkeypatch, GOOD, SECOND, change=change)
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and set(codes(issues)) == {"probe.jlink-retried"} and len(jl.looks()) == 3, issues
    assert [a["attempt"] for a in data["connection"]["attempts"] if a["session"] == "state"] == [1, 2, 3]
    assert data["state"]["tries"] == 2


def test_a_crash_after_a_failed_halt_names_that_one_too(env, monkeypatch):
    """The message about a crash has no place of its own for the tries before."""
    class Crashes(Jlink):
        def _spawn(self, argv, script, *a, **kw):
            out = super()._spawn(argv, script, *a, **kw)
            if len(self.halts()) == 2 and "h" in script.splitlines():
                out.returncode = 139
            return out

    jl = Crashes(monkeypatch, held=(RUNS, RUNS))
    rc, _data, issues, _ = _dump(env)
    assert rc == 1 and _files(env) == [] and len(jl.halts()) == 2, issues
    [error] = [i for i in issues if i.severity == "error"]
    assert "crashed" in error.message
    assert error.message.count("the core did not halt at the first try") == 1, issues
