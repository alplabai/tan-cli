# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: a J-Link that hung before the target, with the proof for it, is run once more.
The hang is the recorded one of V9.74. No hardware and no J-Link: `spawn` is a stub."""
from __future__ import annotations

from dataclasses import replace

import pytest

from tan.commands import jlink_runner as jr
from tan.core import jlink_session as js
from tan.core.jlink_session import Cause, Kind, Outcome
from tests.commands.test_jlink_runner import (
    HUNG, OK, Stub, Usb, _guard, _outcomes, _runner, _unpinned, _write,
)
from tests.core.jlink_crash_transcripts import CONNECTED_BANNER

HUNG_BEFORE = replace(HUNG, idle=True)  # nothing used the probe on USB
#: `attach` needs a core
GOOD = replace(OK, stdout=CONNECTED_BANNER + "AP[0] (APAddr 0x00300000): AHB-AP\nAP[0]: Core "
               "found\nScript processing completed.\n")


@pytest.mark.parametrize("answers,outcomes", [
    ([HUNG_BEFORE, GOOD], [Outcome.HUNG_BEFORE_TARGET, Outcome.OK]),
    ([HUNG_BEFORE], [Outcome.HUNG_BEFORE_TARGET] * 2),  # at most once more
    ([HUNG_BEFORE, HUNG, GOOD], [Outcome.HUNG_BEFORE_TARGET, Outcome.HUNG]),
    ([replace(HUNG_BEFORE, stopped=False), GOOD], [Outcome.HUNG_BEFORE_TARGET]),
])
@pytest.mark.parametrize("job", [
    jr.Job(Kind.IDENTIFY, "w", "x\n"), jr.Job(Kind.ATTACH, "w", "connect\n"),
    jr.Job(Kind.READ, "w", "connect\n"), _write(Kind.RAM_LOAD)], ids=lambda job: job.kind)
def test_a_hang_proven_to_be_before_the_target_is_repeated_once(
        tmp_path, monkeypatch, job, answers, outcomes):
    Stub(monkeypatch, answers)
    res = _runner(tmp_path).run(job)
    assert _outcomes(res, "w") == outcomes
    assert res.cause is (None if res.ok else Cause.JLINK_HUNG)


def test_a_j_link_that_went_on_before_the_stop_is_not_repeated(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [replace(HUNG_BEFORE, stdout=CONNECTED_BANNER), GOOD])
    res = _runner(tmp_path).run(_write(Kind.RAM_LOAD))
    assert _outcomes(res, "w") == [Outcome.HUNG] and len(stub.scripts()) == 1


def test_a_load_still_fits_after_a_hang(tmp_path, monkeypatch):
    """The repeat has its whole 900 s within the 1440 s of the command, also after a slow
    recovery of the probe."""
    stub = Stub(monkeypatch, [HUNG_BEFORE, GOOD])
    usb = Usb(monkeypatch, stub, gone=(3.0, 5.5))
    spawn = jr.spawn

    def slow(*args, **kw):
        out = spawn(*args, **kw)
        stub.clock += 80.0 if out.hung else 2.0
        return out

    monkeypatch.setattr(jr, "spawn", slow)
    assert _runner(tmp_path, _guard(usb)).run(_write(Kind.RAM_LOAD)).ok
    assert len(stub.scripts()) == 2 and stub.sent[-1].timeout == 900.0


@pytest.mark.parametrize("job,left,guarded", [
    (_write(Kind.RAM_LOAD), 904.0, True),  # the wait for the probe takes the rest
    (jr.Job(Kind.READ, "w", "connect\n"), 61.0, False)], ids=["checked", "no probe check"])
def test_without_time_for_the_repeat_the_hang_is_reported(
        tmp_path, monkeypatch, job, left, guarded):
    stub = Stub(monkeypatch, [HUNG_BEFORE, GOOD])
    usb = Usb(monkeypatch, stub)
    spawn = jr.spawn

    def slow(*args, **kw):
        out = spawn(*args, **kw)
        if out.hung:
            stub.clock = 1000.0 + js.command_limit_s(job.limit_s) - left
        return out

    monkeypatch.setattr(jr, "spawn", slow)
    runner = _runner(tmp_path, _guard(usb))
    if not guarded:
        runner.guard = None
    res = runner.run(job)
    assert len(stub.scripts()) == 1 and not res.refused
    assert res.cause is Cause.JLINK_HUNG and runner.connection()["cause"] == "jlink-hung"
    assert "hung before it reached the board" in res.message()
    assert "total time limit" not in res.message()
    assert runner.guard is None or runner.guard.tripped is None


@pytest.mark.parametrize("kind,only_proven", [(Kind.IDENTIFY, True), (Kind.READ, False)])
def test_the_usb_traffic_of_the_selected_probe_is_read(tmp_path, monkeypatch, kind, only_proven):
    asked = []
    monkeypatch.setattr(jr, "urb_count", lambda path: asked.append(path) or 7)
    stub = Stub(monkeypatch, [OK])
    _runner(tmp_path).run(jr.Job(kind, "x", "x\n"))
    watch = stub.sent[-1].watch
    assert watch.traffic() == 7 and asked == ["3-4.2"] and watch.only_proven is only_proven
    _runner(tmp_path, _unpinned()).run(jr.Job(kind, "x", "x\n"))
    assert stub.sent[-1].watch.traffic() is None and asked == ["3-4.2"]  # no USB path is known
