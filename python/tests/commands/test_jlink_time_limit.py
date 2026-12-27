# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: when `JlinkRunner.run` starts no second try: the time limit of the command runs out
between two tries, or the job is not to be repeated. No hardware and no J-Link. The other tests of
that limit are in `test_jlink_runner.py`."""
from __future__ import annotations

import pytest

from tan.commands import jlink_runner as jr
from tan.core import jlink_session as js
from tan.core.jlink_session import Cause, Kind, Outcome
from tests.commands.test_jlink_runner import AFTER, OK, SERIAL, Stub, _outcomes, _runner, listed


def _with(tmp_path, monkeypatch, sessions, left):
    """A runner whose command has `left` seconds after each session. Probe checks take no time."""
    stub = Stub(monkeypatch, sessions, [listed(SERIAL)])
    runner, spawn = _runner(tmp_path), jr.spawn

    def slow(argv, script, *args, **kw):
        out = spawn(argv, script, *args, **kw)
        if script != jr.LISTING:
            stub.clock = runner.started + runner.limit_s - left
        return out

    monkeypatch.setattr(jr, "spawn", slow)
    return stub, runner


@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize("left,starts", [(js.MIN_START_S - 1.0, 1), (js.MIN_START_S, 3)])
def test_no_second_try_with_too_little_time(tmp_path, monkeypatch, guarded, left, starts):
    """Without a selected probe there is no probe check, so only the loop itself looks at the time."""
    stub, runner = _with(tmp_path, monkeypatch, [AFTER], left)
    if not guarded:
        runner.guard = None
    prepared = []
    res = runner.run(jr.Job(Kind.IDENTIFY, "x", "exit\n", prepare=lambda: prepared.append(1)))
    assert _outcomes(res) == [Outcome.CRASHED_AFTER_TARGET] * starts
    assert len(stub.scripts()) == len(prepared) == starts and len(stub.waits) == starts - 1
    assert res.cause is Cause.JLINK_CRASHED and not res.refused


def test_the_time_ends_in_the_wait_before_the_second_try(tmp_path, monkeypatch):
    """The answer is how the first try ended, not that the time is over."""
    stub, runner = _with(tmp_path, monkeypatch, [AFTER, OK], js.MIN_START_S + 1.0)

    def sleep(seconds):
        stub.clock += seconds

    monkeypatch.setattr(jr, "_sleep", sleep)
    res = runner.run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert len(stub.scripts()) == 1 and not res.ok
    assert res.cause is Cause.JLINK_CRASHED and not res.refused
    assert runner.guard.tripped is None and runner.guard.tripped_code is None


def test_a_read_gets_only_the_time_that_is_left(tmp_path, monkeypatch):
    left = js.MIN_START_S + 1.0
    stub, runner = _with(tmp_path, monkeypatch, [OK], left)
    assert runner.run(jr.Job(Kind.READ, "a", "a\n")).ok
    job = jr.Job(Kind.READ, "b", "b\n")
    assert left < job.limit_s and runner.run(job).ok
    assert stub.sent[-1].script.endswith("b\n") and stub.sent[-1].timeout == left


def test_a_job_that_is_not_repeated_starts_once(tmp_path, monkeypatch):
    """`tan doctor` asks J-Link only once."""
    stub, runner = _with(tmp_path, monkeypatch, [AFTER, OK], js.MIN_START_S)
    res = runner.run(jr.Job(Kind.IDENTIFY, "x", "exit\n", repeat=False))
    assert len(stub.scripts()) == 1 and res.cause is Cause.JLINK_CRASHED
