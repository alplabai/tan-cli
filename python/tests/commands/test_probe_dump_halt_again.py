# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a program that restarts all the time makes single halts fail. `tan probe dump --halt` then
runs its session again, up to 3 times in all, as `tan flash` does. Only when the halt alone failed. No
hardware: `HaltJlink` answers. The session of V10.16 is recorded: it goes on after a failed `h`, as
V9.74 does, because this command sends no `-ExitOnError 1`."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tan.commands import jlink_runner, probe_dump
from tan.core import jlink_session as js
from tan.core.jlink_stop_messages import TAN_ERROR
from tan.core.probe_dump import halted_script
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    HEALTHY, LOCKUP, RESTARTED, codes, env,
)
from tests.commands.test_probe_dump import SECTOR, _files, content
from tests.commands.test_probe_dump_halt import HALTED, READ, HaltJlink, _dump, refused

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

RUNS, NO_ANSWER = 0x00110001, 0xFFFFFFFF
WARNING = "\n****\nWARNING: CPU could not be halted\n****\n\n"
STOPPED = "ERROR: Failed to halt core(s): 'Connect' was not previously called on specified core(s)\n"
_FILE = Path(__file__).parents[1] / "fixtures" / "jlink_dump_halt_failed_m55_he_v1016.txt"
#: From the `h` to the end. The region is that of `_dump`.
RECORDED = "".join(_FILE.read_text(encoding="utf-8").partition("J-Link>h\n")[1:])


class Jlink(HaltJlink):
    """The first sessions that halt end like `answers`, the others are good. A pair: DHCSR behind `h` and
    behind the read. `v10`: the recorded output of V10.16. `stops`: J-Link ends at the failed `h` with exit
    status 1. No version was seen to do that without `-ExitOnError 1`, so this is only for safety."""

    def __init__(self, monkeypatch, *answers, takes=0.0, **kw):
        super().__init__(monkeypatch, **kw)
        self.answers, self.waits, self.staged = list(answers), [], []
        self.good, self.takes, self.clock = self.held, takes, 1000.0
        monkeypatch.setattr(jlink_runner, "_sleep", self.waits.append)
        monkeypatch.setattr(jlink_runner, "_clock", lambda: self.clock)

    def _spawn(self, argv, script, *a, **kw):
        lines = script.splitlines()
        if "h" not in lines:
            return super()._spawn(argv, script, *a, **kw)
        [path] = [line.split()[1] for line in lines if line.startswith("savebin")]
        self.staged.append(os.path.exists(path))
        self.clock += self.takes
        answer = self.answers.pop(0) if self.answers else self.good
        self.held = self.good if isinstance(answer, str) else answer
        self.ends = "h" if answer == "stops" else None
        out = super()._spawn(argv, script, *a, **kw)
        if answer == "v10":
            start = out.stdout.partition("J-Link>h\n")[0]
            out.stdout = start + RECORDED.replace("/tmp/tan-dump-x/region.bin", path)
        elif answer == "stops":
            out.stdout = f"{out.stdout}{WARNING}{STOPPED}\nScript processing completed.\n"
        elif answer[0] == RUNS:
            out.stdout = out.stdout.replace("J-Link>h\n", f"J-Link>h\n{WARNING}")
        return out


V9, V10, STOPS = (RUNS, RUNS), "v10", "stops"


@pytest.mark.parametrize("answer", [
    V9, V10, STOPS, (HEALTHY, HEALTHY), (RESTARTED, RUNS), (HALTED, RUNS), (LOCKUP, LOCKUP)])
@pytest.mark.parametrize("fails, words", [(1, "the first try"), (2, "the first 2 tries")])
def test_a_failed_halt_is_tried_again(env, monkeypatch, answer, fails, words):
    jl = Jlink(monkeypatch, *[answer] * fails)
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and codes(issues) == ["probe.jlink-retried"], issues
    assert issues[0].severity == "info" and issues[0].message == (
        f"the core did not halt at {words}, so tan ran the dump session again ({fails + 1} tries in all)")
    assert (env / "x.bin").read_bytes() == content(0x80010000, SECTOR)
    assert data["halt"] == {"halted": True, "dhcsr": "0x00130003", "resume": True, "tries": fails + 1}
    assert len(jl.halts()) == fails + 1 and len(set(jl.halts())) == 1
    assert jl.waits == [] and not any(jl.staged)  # nothing is left of the try before
    rows = [a["attempt"] for a in data["connection"]["attempts"] if a["session"] == "dump"]
    assert rows == list(range(1, fails + 2)) and data["connection"]["cause"] is None
    text = open(data["transcriptPath"], encoding="utf-8").read()
    assert all(text.count(f"## dump{n} script") == 1 for n in ("", " (retry)", " (retry 2)")[:fails + 1])


def test_the_recording_goes_on_after_the_failed_halt():
    lines = [line for line in RECORDED.splitlines() if line.startswith(("J-Link>", "E000EDF0"))]
    assert lines == [
        "J-Link>h", f"J-Link>{READ}", "E000EDF0 = 02190001 ",
        f"J-Link>savebin /tmp/tan-dump-x/region.bin 0x80010000 0x{SECTOR:X}", f"J-Link>{READ}",
        "E000EDF0 = 02110001 ", "J-Link>go", f"J-Link>{READ}", "E000EDF0 = 02190001 ", "J-Link>exit"]


@pytest.mark.parametrize("answer", [V9, V10, STOPS])
def test_three_failed_halts_write_no_file(env, monkeypatch, answer):
    """The code does not depend on what J-Link does after a failed `h`. The core never stood still, so no
    issue says that it may be left halted."""
    (env / "x.bin").write_bytes(b"old")
    jl = Jlink(monkeypatch, *[answer] * 5)
    rc, data, issues, _ = _dump(env, force=True)
    assert rc == 1 and codes(issues) == ["probe.halt-failed"] and len(jl.halts()) == 3
    assert "did not stay halted during the read" in issues[0].message
    assert "the core did not halt in 3 tries" in issues[0].message
    assert data["halt"]["halted"] is False and data["halt"]["tries"] == 3
    assert "dump" not in data and (env / "x.bin").read_bytes() == b"old" and _files(env) == ["x.bin"]


@pytest.mark.parametrize("kw", [
    {"answers": [(HALTED, HALTED | 1 << 25)]}, {"answers": [(HALTED, RUNS | 1 << 25)]},  # reset while halted
    {"answers": [(NO_ANSWER, NO_ANSWER)]}, {"answers": [(HALTED, NO_ANSWER)]}, {"answers": [(HALTED, None)]},
    {"short": 4}, {"said": "Could not read memory."}])
def test_another_failure_is_not_tried_again(env, monkeypatch, kw):
    jl = Jlink(monkeypatch, *kw.pop("answers", ()), **kw)
    rc, data, issues, _ = _dump(env)
    assert rc == 1 and len(jl.halts()) == 1 and _files(env) == []
    assert "tries" not in data.get("halt", {}) and "probe.jlink-retried" not in codes(issues)
    assert not any("tries" in i.message for i in issues)


@pytest.mark.parametrize("ends", ["h", "savebin"])
def test_a_jlink_that_stops_for_another_reason_keeps_its_code(env, monkeypatch, ends):
    """After the last failed halt too: the core may stand still here, and the message says so."""
    jl = Jlink(monkeypatch, STOPS)
    spawn = jl._spawn

    def stop(argv, script, *a, **kw):
        if jl.halts() and "h" in script.splitlines():
            jl.ends = ends
            return HaltJlink._spawn(jl, argv, script, *a, **kw)
        return spawn(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", stop)
    first, second = refused(_dump(env), env, "probe.read-failed", "probe.resume-unconfirmed")
    assert first.count("the core did not halt at the first try") == 1 and "may be left halted" in second


@pytest.mark.parametrize("answer, change, code", [
    ((HALTED, HALTED), {"dpidr": "0x0BE12477"}, "probe.dpidr-mismatch"),
    ((HALTED, HALTED), {"said": "Could not read memory."}, "probe.read-failed"),
    ((HALTED, HALTED | 1 << 25), {}, "probe.dump-unreliable")])
def test_a_session_after_a_failed_halt_that_is_refused_names_it(env, monkeypatch, answer, change, code):
    """J-Link ended well there, but tan does not take the bytes."""
    jl = Jlink(monkeypatch, V9, answer)
    halted = jl._spawn

    def spawn(argv, script, *a, **kw):
        if jl.halts() and "h" in script.splitlines():
            vars(jl).update(change)
        return halted(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, _data, issues, _ = _dump(env)
    assert rc == 1 and len(jl.halts()) == 2 and _files(env) == [], issues
    [error] = [i for i in issues if i.severity == "error"]
    assert error.code == code and error.message.count("the core did not halt at the first try") == 1, issues


def test_a_core_that_stood_still_and_a_jlink_that_failed(env, monkeypatch):
    """Here not only the halt failed, also when the core ran again before the end of the read."""
    jl = Jlink(monkeypatch, *[(HALTED, RUNS)] * 5)
    spawn = jl._spawn

    def failed(argv, script, *a, **kw):
        out = spawn(argv, script, *a, **kw)
        out.returncode = 1 if "h" in script.splitlines() else out.returncode
        return out

    monkeypatch.setattr(jlink_runner, "spawn", failed)
    [said] = refused(_dump(env), env, "probe.read-failed")
    assert len(jl.halts()) == 3 and "the core did not halt in 3 tries" in said


def test_a_core_that_runs_after_the_release_is_no_failed_halt(env, monkeypatch):
    """DHCSR behind `go` shows a running core in every good session."""
    jl = Jlink(monkeypatch, after=RUNS)
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and issues == [] and len(jl.halts()) == 1 and "tries" not in data["halt"]
    jl = Jlink(monkeypatch, said="A new error.", after=RUNS)
    (env / "x.bin").unlink()
    refused(_dump(env), env, "probe.read-failed")
    assert len(jl.halts()) == 1


@pytest.mark.parametrize("change", [
    {"ap": "hp"}, {"dpidr": "0x0BE12477"}, "reset", "time limit", "still runs"])
def test_no_other_try_on_another_board_or_after_a_reset(env, monkeypatch, change):
    jl = Jlink(monkeypatch, V9)
    halted = jl._spawn

    def spawn(argv, script, *a, **kw):
        if "h" in script.splitlines() and isinstance(change, dict):
            vars(jl).update(change)
        out = halted(argv, script, *a, **kw)
        if "h" in script.splitlines():
            if change == "reset":
                out.stdout = out.stdout.replace("J-Link>connect\n", (
                    "J-Link>connect\nAttach to CPU failed. Executing connect under reset.\n"))
            elif change == "time limit":
                out.timed_out, out.returncode = True, -9
            elif change == "still runs":
                out.stopped = False
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, _data, issues, _ = _dump(env)
    assert rc == 1 and len(jl.halts()) == 1 and _files(env) == [], issues
    if change == "reset":
        assert "probe.connect-under-reset" in codes(issues)


@pytest.mark.parametrize("answer", [V9, V10, STOPS])
@pytest.mark.parametrize("left, halts", [(js.MIN_START_S - 1, 1), (js.MIN_START_S + 1, 2)])
def test_no_time_for_another_try(env, monkeypatch, left, halts, answer):
    """The time limit of the command counts for all tries, and the answer is the failed halt."""
    jl = Jlink(monkeypatch, *[answer] * 5)
    session = probe_dump._session

    def late(run, *a, **kw):
        res = session(run, *a, **kw)
        if len(jl.halts()) == 1:
            jl.clock = run.jlink.started + run.jlink.limit_s - left - run.jlink.need_s + js.MIN_START_S
        else:
            jl.clock += js.COMMAND_LIMIT_S
        return res

    monkeypatch.setattr(probe_dump, "_session", late)
    [said] = refused(_dump(env), env, "probe.halt-failed")
    assert len(jl.halts()) == halts and ("in 2 tries" in said) == (halts == 2)


def test_a_probe_that_is_gone_before_the_next_try(env, monkeypatch):
    """That is the answer then."""
    jl = Jlink(monkeypatch, V9)
    spawn = jl._spawn

    def gone(argv, script, *a, **kw):
        out = spawn(argv, script, *a, **kw)
        if "ShowEmuList" in script and jl.halts():
            out.stdout = ""
        return out

    monkeypatch.setattr(jlink_runner, "spawn", gone)
    rc, data, issues, _ = _dump(env)
    assert rc == 1 and len(jl.halts()) == 1 and _files(env) == []
    assert codes(issues)[0].startswith("flash.probe-"), issues


def test_a_script_with_another_command_is_refused(env, monkeypatch):
    """An error in tan: J-Link does not start, and the message does not blame the board."""
    jl = Jlink(monkeypatch)
    double = jlink_runner.spawn

    def spawn(argv, script, *a, **kw):
        why = jlink_runner.jlink_process.refused_here(script)
        return double(argv, script, *a, **kw) if why is None else jlink_runner.jlink_process.spawn(
            argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    monkeypatch.setattr(probe_dump.pd, "halted_script", lambda *a: halted_script(*a).replace(READ, "r"))
    rc, _data, issues, _ = _dump(env)
    assert rc == 1 and jl.halts() == [] and _files(env) == []
    assert TAN_ERROR in issues[0].message, issues
