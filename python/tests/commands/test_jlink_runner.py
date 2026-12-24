# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the one place that runs J-Link sessions. No hardware and no J-Link: `spawn`
is a stub that answers from a list."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import jlink_runner as jr
from tan.commands.jlink_process import Spawned
from tan.core import jlink_session as js
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, ProbeSelection, probe_set
from tan.core.jlink_session import Cause, Kind, Outcome
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER, POST_TARGET_CRASH, PRE_TARGET_CRASH,
)

SERIAL = "000600000000"  # the one in the recorded transcripts
PROBE = JLinkProbe("3-4.2", SERIAL)


def listed(*serials, extra=""):
    return Spawned(extra + "".join(
        f"J-Link[{n}]: Connection: USB, Serial number: {s}, ProductName: J-Link\n"
        for n, s in enumerate(serials)), returncode=0)


OK = Spawned(CONNECTED_BANNER + "Script processing completed.\n", returncode=0)
BEFORE = Spawned(PRE_TARGET_CRASH, returncode=139)
AFTER = Spawned(POST_TARGET_CRASH, returncode=139)
TIMEOUT = Spawned(CONNECTED_BANNER, timed_out=True)
_HUNG = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts" / "V9.74" / "hang-flash-ram.txt"
HANG = Spawned(_HUNG.read_text(encoding="utf-8").replace("S/N: 000000000", "S/N: 600000000"),
               timed_out=True)
#: ended early, as `jlink_process` returns it
HUNG = replace(HANG, hung=True, killed=True, limit_s=75.0)


class Stub:
    """Answers every `spawn` from a list; the last answer repeats. `clock` is the time, and
    every start takes `takes` seconds of it."""

    def __init__(self, monkeypatch, sessions, listings=(listed(SERIAL),), takes=0.0):
        self.sessions, self.listings, self.takes = list(sessions), list(listings), takes
        self.sent: list[SimpleNamespace] = []
        self.waits: list[float] = []
        self.clock = 1000.0
        monkeypatch.setattr(jr, "spawn", self._spawn)
        # A test can have two runners; `test_jlink_lease.py` is about the lock.
        monkeypatch.setattr(jr.JlinkRunner, "_leased", lambda *_a: None)
        monkeypatch.setattr(jr, "_sleep", self.waits.append)
        monkeypatch.setattr(jr, "_clock", lambda: self.clock)

    def _spawn(self, argv, script, timeout, exe, *, extra_env=None, script_prefix="", watch=None,
               listener=None):
        self.sent.append(SimpleNamespace(argv=argv, script=script, timeout=timeout, env=extra_env,
                                         watch=watch))
        self.clock += min(self.takes, timeout)
        queue = self.listings if script == jr.LISTING else self.sessions
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def scripts(self):
        return [s.script for s in self.sent if s.script != jr.LISTING]


def _guard(enumerate_probes=lambda: [PROBE], serial=SERIAL, usb_path="3-4.2", visible=1, **kw):
    selection = ProbeSelection(serial=serial, usb_path=usb_path, source="flag", visible=visible, **kw)
    return SimpleNamespace(serial_seen=None,
        selection=selection, snapshot=probe_set(enumerate_probes()) if visible is None else
        probe_set([PROBE]), enumerate_probes=enumerate_probes, echo={},
        env=lambda: {"TAN_PROBE_USB_PATH": usb_path} if usb_path else None, tripped=None,
        tripped_code=None, jlink_source=None)


def _unpinned():
    """A host that cannot list USB devices (macOS, Windows), and no serial was given."""
    return _guard(lambda: None, serial=None, usb_path=None, visible=None)


def _runner(tmp_path, guard=None, **kw):
    return jr.JlinkRunner(JlinkBinary("/x/JLinkExe", "flag"), "tan test",
                          str(tmp_path / "logs" / "t-20260101T000000Z.log"), guard or _guard(), **kw)


def _write(kind=Kind.MRAM_WRITE, **kw):
    """A write job with all it needs."""
    return jr.Job(kind, "w", "w\n", **{
        "check": lambda _f: None, "expected_dpidr": "0x4C013477", "identify": lambda: True, **kw})


def _outcomes(res, session="x"):
    return [a.outcome for a in res.attempts if a.session == session]


# ── what is repeated ────────────────────────────────────────────────────────


def test_every_try_of_a_session_without_connect_is_recorded(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [AFTER, AFTER, OK])
    runner = _runner(tmp_path)
    res = runner.run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert res.ok and _outcomes(res) == [Outcome.CRASHED_AFTER_TARGET] * 2 + [Outcome.OK]
    assert stub.waits == [2.0, 2.0] and res.facts.completed and len(res.seen) == 3
    link = runner.connection()
    assert link["cause"] is None
    assert [a["attempt"] for a in link["attempts"] if a["session"] == "x"] == [1, 2, 3]
    text = open(link["transcriptPath"], encoding="utf-8").read()
    assert text.startswith("# tan test\n") and text.count("## stdout") == 6
    for again in ("retry", "retry 2"):
        assert text.count(f"## x ({again}) script (exactly as sent)\nexec DisableAutoUpdateFW\n") == 1
    # The probe checks before the second and the third try were good: one check each, no repeat.
    assert js.retries(res) == ("JLinkExe crashed (exit 139) in the x session, so tan ran the same "
                               "script again (3 tries in all)")
    assert all(s.argv[1:3] == ["-NoGui", "1"] and s.timeout == 75.0 for s in stub.sent)


@pytest.mark.parametrize("first,starts", [(AFTER, 3), (BEFORE, 3), (TIMEOUT, 2)])
def test_three_tries_after_a_crash_and_two_after_a_time_limit(tmp_path, monkeypatch, first, starts):
    stub = Stub(monkeypatch, [first])
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert len(stub.scripts()) == starts and not res.ok


def test_a_recorded_hang_after_the_serial_number(tmp_path, monkeypatch):
    """J-Link V9.74 hung there for 524 s, until it was stopped. tan stops it at the time limit and
    runs a session without `connect` once more."""
    stub = Stub(monkeypatch, [HANG, OK])
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert res.ok and _outcomes(res) == [Outcome.TIMED_OUT, Outcome.OK]
    assert all(s.timeout == 75.0 for s in stub.sent)
    stub = Stub(monkeypatch, [HANG])
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "exit\n"))
    assert _outcomes(res) == [Outcome.TIMED_OUT] * 2 and res.cause is Cause.TIMED_OUT


@pytest.mark.parametrize("kind", [Kind.IDENTIFY, Kind.ATTACH, Kind.READ])
@pytest.mark.parametrize("first,starts", [(BEFORE, 2), (AFTER, 1), (TIMEOUT, 1), (HANG, 1)])
def test_a_session_with_connect_is_repeated_only_before_the_target(
        tmp_path, monkeypatch, kind, first, starts):
    stub = Stub(monkeypatch, [first, OK])
    _runner(tmp_path).run(jr.Job(kind, "x", "connect\nexit\n"))
    assert len(stub.scripts()) == starts


@pytest.mark.parametrize("job", [
    jr.Job(Kind.ATTACH, "w", "connect\n"), jr.Job(Kind.READ, "w", "connect\n"),
    _write(Kind.RAM_LOAD)], ids=lambda job: job.kind)
def test_a_hang_without_a_sign_of_the_target_is_ended_early(tmp_path, monkeypatch, job):
    """Not proven that it never reached the board, so it is not repeated."""
    stub = Stub(monkeypatch, [HUNG, OK])
    res = _runner(tmp_path).run(job)
    assert _outcomes(res, "w") == [Outcome.HUNG] and res.cause is Cause.JLINK_HUNG
    assert ("J-Link V9.74 printed nothing for 75 s and showed no sign of the board, so tan stopped "
            "it." in res.message())
    assert stub.sent[1].watch.limit_s == 75.0 and stub.sent[1].watch.idle_s >= 5.0
    assert stub.sent[1].timeout == job.limit_s  # when it shows the target, its own limit stays
    Stub(monkeypatch, [replace(HUNG, limit_s=180.0)])  # J-Link still used the probe on USB
    assert " 180 s" in _runner(tmp_path).run(job).message()


@pytest.mark.parametrize("kind", [Kind.MRAM_WRITE, Kind.RESET])
def test_a_write_and_a_pulse_are_not_watched(tmp_path, monkeypatch, kind):
    stub = Stub(monkeypatch, [OK])
    _runner(tmp_path).run(_write(kind))
    assert stub.sent[-1].watch is None


def test_nothing_is_repeated_after_a_connect_under_reset(tmp_path, monkeypatch):
    """SYNTHETIC: no crash that also shows the fallback was recorded."""
    text = PRE_TARGET_CRASH.replace(
        "S/N:", "Attach to CPU failed. Executing connect under reset.\nS/N:")
    stub = Stub(monkeypatch, [Spawned(text, returncode=139), OK])
    assert not _runner(tmp_path).run(jr.Job(Kind.READ, "x", "connect\nexit\n")).ok
    assert len(stub.scripts()) == 1


@pytest.mark.parametrize("kind,first,starts", [
    (Kind.RAM_LOAD, BEFORE, 2), (Kind.RAM_LOAD, AFTER, 1), (Kind.RAM_LOAD, TIMEOUT, 1),
    (Kind.RAM_LOAD, HANG, 1),
    (Kind.MRAM_WRITE, BEFORE, 1), (Kind.MRAM_WRITE, AFTER, 1), (Kind.MRAM_WRITE, TIMEOUT, 1),
    (Kind.RESET, BEFORE, 1), (Kind.RESET, AFTER, 1), (Kind.RESET, TIMEOUT, 1),
])
def test_a_session_that_changes_the_board(tmp_path, monkeypatch, kind, first, starts):
    stub = Stub(monkeypatch, [first, OK])
    assert _runner(tmp_path).run(_write(kind)).ok is (starts == 2)
    assert len(stub.scripts()) == starts


def test_the_wrong_chip_is_never_asked_twice(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [TIMEOUT])  # its cut transcript has the SW-DP ID 0x4C013477
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "x\n", expected_dpidr="0x0BE12477"))
    assert len(stub.scripts()) == 1 and res.cause is Cause.WRONG_CHIP


@pytest.mark.parametrize("ending", [{"timed_out": True}, {"returncode": 139}])
def test_a_j_link_that_may_still_run_is_not_joined_by_a_second(tmp_path, monkeypatch, ending):
    stub = Stub(monkeypatch, [Spawned(PRE_TARGET_CRASH, stopped=False, **ending)])
    res = _runner(tmp_path).run(jr.Job(Kind.IDENTIFY, "x", "x\n"))
    assert len(stub.scripts()) == 1 and "may still hold the probe" in res.message()


def test_a_probe_check_that_may_still_run_says_so_too(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK], [Spawned(timed_out=True, stopped=False)])
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and len(stub.sent) == 1 and res.stopped is False
    assert "may still hold the probe" in res.message()


def test_the_whole_command_has_one_time_limit(tmp_path, monkeypatch):
    """Every start hangs: on 2725d5c5 one read could take 42 minutes."""
    stub = Stub(monkeypatch, [Spawned(timed_out=True)], takes=1e9)
    runner = _runner(tmp_path)
    for label in ("a", "b", "c", "d"):
        stub.listings = [listed(SERIAL)]
        res = runner.run(jr.Job(Kind.IDENTIFY, label, "x\n"))
    assert stub.clock - 1000.0 <= 900.0
    assert res.refused and res.message() == (
        "Not enough of the command's total time limit of 900 s is left, so tan did not start the "
        "next J-Link step. Check the probe and its cable, then run the command again.")
    assert res.cause is Cause.TIMED_OUT


def test_a_long_dump_is_not_started_with_too_little_time(tmp_path, monkeypatch):
    """90 s are left. A read fits; a dump that works for 120 s would be stopped half way."""
    stub = Stub(monkeypatch, [OK])
    runner = _runner(tmp_path)
    assert runner.run(jr.Job(Kind.READ, "a", "a\n")).ok
    stub.clock += 810.0
    late = runner.run(jr.Job(Kind.READ, "dump", "dump\n", work_s=120.0))
    assert late.refused and late.cause is Cause.TIMED_OUT and "total time limit" in late.message()
    assert runner.run(jr.Job(Kind.READ, "b", "b\n")).ok and stub.scripts() == ["a\n", "b\n"]


@pytest.mark.parametrize("kind", [Kind.RAM_LOAD, Kind.MRAM_WRITE, Kind.RESET])
@pytest.mark.parametrize("timeout_s", [None, 5000.0])  # 5000: with --wait or a hold
@pytest.mark.parametrize("spare,starts", [(-1.0, 0), (0.0, 1)])
def test_a_job_that_changes_the_board_starts_only_when_its_whole_time_limit_fits(
        tmp_path, monkeypatch, kind, timeout_s, spare, starts):
    """With 60 s left a load ran 840 s past the end of the command, and a reset pulse was
    stopped half way."""
    stub = Stub(monkeypatch, [OK])
    runner, job = _runner(tmp_path), _write(kind, timeout_s=timeout_s, read_back=lambda: True)
    assert runner.run(jr.Job(Kind.READ, "a", "a\n")).ok
    stub.clock += js.command_limit_s(job.limit_s) - job.limit_s - spare
    res = runner.run(job)
    assert stub.scripts() == ["a\n"] + ["w\n"] * starts and res.ok == bool(starts)
    if starts:
        assert stub.sent[-1].timeout == job.limit_s
    else:
        assert res.refused and "total time limit" in res.message()


def test_two_slow_loads_in_one_command_both_start(tmp_path, monkeypatch):
    """For two cores: 540 s of the command's time are free beside one load, so the second one
    starts when the first took 480 s. A load over the debug cable takes seconds."""
    stub = Stub(monkeypatch, [OK])
    runner = _runner(tmp_path)
    assert runner.run(_write(Kind.RAM_LOAD)).ok
    stub.clock += 480.0
    assert runner.run(_write(Kind.RAM_LOAD)).ok


def test_a_slow_probe_check_does_not_leave_a_write_too_little_time(tmp_path, monkeypatch):
    """The time fits before the check and does not fit after it."""
    stub = Stub(monkeypatch, [OK], takes=50.0)
    runner = _runner(tmp_path)
    assert runner.run(jr.Job(Kind.READ, "a", "a\n")).ok
    stub.clock = 1000.0 + js.command_limit_s(900.0) - 900.0 - 20.0
    res = runner.run(_write(Kind.RAM_LOAD))
    assert stub.scripts() == ["a\n"] and res.refused and res.cause is Cause.TIMED_OUT
    assert "total time limit" in res.message()


# ── after tan stopped a J-Link ──────────────────────────────────────────────


class Usb:
    """A USB list on the time that `_sleep` spends: the probe is there except in `gone`."""

    def __init__(self, monkeypatch, stub, gone=(0.0, 0.0)):
        self.stub, self.gone, self.killed_at = stub, gone, None
        self.starts: list[float] = []
        spawn = jr.spawn
        monkeypatch.setattr(jr, "_sleep", self._sleep)

        def timed(*args, **kw):
            self.starts.append(stub.clock)
            out = spawn(*args, **kw)
            if self.killed_at is None and (out.timed_out or out.killed):
                self.killed_at = stub.clock
            return out

        monkeypatch.setattr(jr, "spawn", timed)

    def _sleep(self, seconds):
        self.stub.waits.append(seconds)
        self.stub.clock += seconds

    def __call__(self):
        after = None if self.killed_at is None else self.stub.clock - self.killed_at
        away = after is not None and self.gone[0] <= after < self.gone[1]
        return [] if away else [PROBE]

    def next_start(self):
        """Seconds from the stop to the next J-Link start."""
        return next(t for t in self.starts if t > self.killed_at) - self.killed_at


LEFT_BEHIND = Spawned("", returncode=3, killed=True)


@pytest.mark.parametrize("cut", [TIMEOUT, LEFT_BEHIND])
@pytest.mark.parametrize("gone,earliest,latest", [
    ((0.0, 0.0), 10.0, 11.0), ((2.7, 4.2), 7.2, 8.0), ((0.5, 2.5), 5.5, 6.5)])
def test_the_next_session_waits_for_the_probe(
        tmp_path, monkeypatch, cut, gone, earliest, latest):
    """Recorded: the probe left USB up to about 3 s after the stop, for 1 to 2 s."""
    stub = Stub(monkeypatch, [cut, OK])
    usb = Usb(monkeypatch, stub, gone)
    runner = _runner(tmp_path, _guard(usb))
    runner.run(jr.Job(Kind.READ, "a", "a\n"))
    assert runner.run(jr.Job(Kind.READ, "b", "b\n")).ok
    assert earliest <= usb.next_start() <= latest


@pytest.mark.parametrize("kind", [Kind.READ, Kind.RAM_LOAD])
@pytest.mark.parametrize("gone,earliest,latest", [((0.0, 0.0), 10.0, 11.0), ((2.7, 4.2), 7.2, 8.0)])
def test_a_session_waits_when_tan_cleaned_up_after_its_own_probe_check(
        tmp_path, monkeypatch, kind, gone, earliest, latest):
    """The list is good, but tan had to stop something it left behind."""
    listing = listed(SERIAL)
    listing.killed = True
    stub = Stub(monkeypatch, [OK], [listing, listed(SERIAL)])
    usb = Usb(monkeypatch, stub, gone)
    runner = _runner(tmp_path, _guard(usb))
    job = _write(kind) if kind is Kind.RAM_LOAD else jr.Job(kind, "w", "w\n")
    assert runner.run(job).ok and stub.scripts() == [job.script] and not runner.unsettled
    assert earliest <= usb.next_start() <= latest


def test_no_session_when_the_probe_stays_away_after_the_probe_check(tmp_path, monkeypatch):
    listing = listed(SERIAL)
    listing.killed = True
    stub = Stub(monkeypatch, [OK], [listing])
    res = _runner(tmp_path, _guard(Usb(monkeypatch, stub, (1.0, 1e9)))).run(_write(Kind.RAM_LOAD))
    assert res.refused and res.cause is Cause.PROBE_LOST and stub.scripts() == []


@pytest.mark.parametrize("guarded", [True, False])
def test_no_session_when_no_time_is_left_to_wait(tmp_path, monkeypatch, guarded):
    stub = Stub(monkeypatch, [Spawned("", returncode=3, killed=True)])
    runner = _runner(tmp_path)
    runner.guard = runner.guard if guarded else None
    runner.run(jr.Job(Kind.READ, "a", "a\n"))
    stub.clock += 899.0
    res = runner.run(jr.Job(Kind.READ, "b", "b\n"))
    assert res.refused and res.cause is Cause.TIMED_OUT and stub.scripts() == ["a\n"]


def test_a_probe_that_does_not_come_back_is_lost(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [TIMEOUT, OK])
    usb = Usb(monkeypatch, stub, (1.0, 1e9))
    runner = _runner(tmp_path, _guard(usb))
    runner.run(jr.Job(Kind.READ, "a", "a\n"))
    began, sent = stub.clock, len(stub.sent)
    res = runner.run(jr.Job(Kind.READ, "b", "b\n"))
    assert res.cause is Cause.PROBE_LOST and len(stub.sent) == sent
    assert stub.clock - began <= 40.0


def test_where_usb_cannot_be_read_the_wait_is_fixed(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [TIMEOUT, OK])
    runner = _runner(tmp_path, _unpinned())
    runner.run(jr.Job(Kind.READ, "a", "a\n"))
    assert stub.waits == []
    assert runner.run(jr.Job(Kind.READ, "b", "b\n")).ok and stub.waits == [js.BLIND_WAIT_S]
    assert runner.run(jr.Job(Kind.READ, "c", "c\n")).ok and stub.waits == [js.BLIND_WAIT_S]


def test_a_failure_after_a_clean_up_says_what_it_can_do(tmp_path, monkeypatch):
    """A wrapper that started J-Link in the background and ended."""
    Stub(monkeypatch, [Spawned("", returncode=0, killed=True)])
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n", check=lambda _f: "not finished"))
    assert not res.ok and res.problem == (
        "not finished; tan stopped what was left of J-Link. The board may have been reset.")


def test_prepare_runs_before_every_attempt(tmp_path, monkeypatch):
    Stub(monkeypatch, [BEFORE, OK])
    calls = []
    _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n", prepare=lambda: calls.append(1)))
    assert len(calls) == 2


def test_only_options_from_the_fixed_list_are_sent(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    with pytest.raises(ValueError, match="-CommandFile"):
        _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n", ("-CommandFile", "other.jlink")))
    assert stub.scripts() == []


# ── a write ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", [Kind.MRAM_WRITE, Kind.RAM_LOAD])
@pytest.mark.parametrize("lacks,name", [
    ({"check": None}, "a check of the output"), ({"identify": None}, "an identify step"),
    ({"expected_dpidr": None}, "an expected SW-DP ID"),
])
def test_a_write_that_lacks_a_check_is_refused(tmp_path, monkeypatch, kind, lacks, name):
    stub = Stub(monkeypatch, [OK])
    with pytest.raises(ValueError, match=name):
        _runner(tmp_path).run(_write(kind, **lacks))
    assert stub.sent == []


@pytest.mark.parametrize("kind", [Kind.MRAM_WRITE, Kind.RAM_LOAD, Kind.RESET])
def test_a_job_that_changes_the_board_needs_a_probe_check(tmp_path, monkeypatch, kind):
    stub = Stub(monkeypatch, [OK])
    runner = _runner(tmp_path)
    runner.guard = None
    with pytest.raises(ValueError, match="a probe check"):
        runner.run(_write(kind))
    assert stub.sent == []


def test_a_board_that_is_not_identified_is_not_written(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    res = _runner(tmp_path).run(_write(identify=lambda: False))
    assert not res.ok and stub.sent == [] and res.write_state == "not-started"
    assert res.refused and res.cause is Cause.NOT_IDENTIFIED and "expected board" in res.message()


def test_a_refusal_never_makes_a_code_without_a_name():
    assert jr.refusal(None) == jr.refusal(_guard()) == "verify-failed"
    assert jr.refusal(SimpleNamespace(tripped_code="ambiguous")) == "ambiguous"


NO_ID = "".join(ln for ln in OK.stdout.splitlines(True) if "0x4C013477" not in ln)
NO_SN = "".join(ln for ln in OK.stdout.splitlines(True) if not ln.startswith("S/N:"))
ATTESTED = "TAN_PROBE_ISOLATED_USB_PATH=3-4.2\n"


@pytest.mark.parametrize("text", [
    OK.stdout.replace("0x4C013477", "0x0BE12477"), OK.stdout + "DPIDR: 0x0BE12477\n"])
@pytest.mark.parametrize("kind", [Kind.MRAM_WRITE, Kind.RAM_LOAD])
def test_a_write_to_another_chip_fails_although_j_link_succeeded(tmp_path, monkeypatch, kind, text):
    stub = Stub(monkeypatch, [Spawned(text, returncode=0)])
    res = _runner(tmp_path).run(_write(kind, read_back=lambda: True))
    assert not res.ok and res.cause is Cause.WRONG_CHIP and len(stub.scripts()) == 1
    assert "may have been changed" in res.message() and res.write_state in (None, "unknown")


@pytest.mark.parametrize("text,wrapper,missing", [
    (NO_ID, "", "SW-DP ID"), (NO_SN, "", "S/N:"),
    (OK.stdout, ATTESTED, "TAN_PROBE_ISOLATED_USB_PATH="),
])
def test_a_write_that_does_not_show_its_board_is_not_proven(
        tmp_path, monkeypatch, text, wrapper, missing):
    def run(kind):
        Stub(monkeypatch, [Spawned(text, returncode=0)], [listed(SERIAL, extra=wrapper)])
        return _runner(tmp_path).run(_write(kind, read_back=lambda: True))

    write, load, read = run(Kind.MRAM_WRITE), run(Kind.RAM_LOAD), run(Kind.READ)
    assert write.write_state == "unknown" and missing in write.missing[0]
    assert not load.ok and missing in load.problem and load.cause is None
    assert read.ok and read.missing == ()


def test_a_write_behind_a_wrapper_is_proven_with_its_line(tmp_path, monkeypatch):
    Stub(monkeypatch, [Spawned(ATTESTED + OK.stdout, returncode=0)],
         [listed(SERIAL, extra=ATTESTED)])
    res = _runner(tmp_path).run(_write(read_back=lambda: True))
    assert res.ok and res.write_state == "done" and res.missing == ()


@pytest.mark.parametrize("where", ["session", "check"])
def test_nothing_is_started_after_a_j_link_that_may_still_run(tmp_path, monkeypatch, where):
    left = [Spawned(a.stdout, returncode=0, stopped=False) for a in (OK, listed(SERIAL))]
    stub = Stub(monkeypatch, left[:1] if where == "session" else [OK],
                left[1:] if where == "check" else [listed(SERIAL)])
    runner = _runner(tmp_path)
    if where == "session":
        first = runner.run(jr.Job(Kind.READ, "x", "x\n"))
        assert first.ok and first.stopped is False
    starts = len(stub.sent)
    res = runner.run(jr.Job(Kind.READ, "y", "y\n"))
    assert res.refused and res.cause is Cause.JLINK_NOT_STOPPED and "y\n" not in stub.scripts()
    assert len(stub.sent) == starts + (where == "check") and "End the J-Link" in res.message()


def test_no_read_back_beside_a_j_link_that_may_still_run(tmp_path, monkeypatch):
    Stub(monkeypatch, [Spawned(OK.stdout, returncode=0, stopped=False)])
    res = _runner(tmp_path).run(_write(read_back=lambda: pytest.fail("started")))
    assert res.write_state == "unknown"


@pytest.mark.parametrize("answer,read_back,ok,state", [
    (OK, lambda: True, True, "done"), (OK, lambda: False, False, "unknown"),
    (OK, None, False, "unknown"), (BEFORE, lambda: True, False, "not-started"),
    (Spawned(started=False, error="gone"), None, False, "not-started"),
    (AFTER, lambda: True, False, "unknown"), (TIMEOUT, None, False, "unknown"),
])
def test_a_write_is_done_only_after_a_matching_read_back(
        tmp_path, monkeypatch, answer, read_back, ok, state):
    Stub(monkeypatch, [answer])
    res = _runner(tmp_path).run(_write(read_back=read_back))
    assert res.write_state == state and res.ok is ok


UNKNOWN = (" The write state is unknown and tan does not write twice, so read the memory back before "
           "you run the command again.")


@pytest.mark.parametrize("text,stopped,read_back,message", [
    (OK.stdout, True, None, (
        "J-Link ran the write without an error, but tan did not read the memory back." + UNKNOWN)),
    (NO_SN, True, lambda: True, (
        "J-Link ran the write without an error, but its output has no `S/N:` line." + UNKNOWN)),
    (OK.stdout, False, lambda: True, (
        "J-Link ran the write without an error, but tan did not read the memory back." + UNKNOWN +
        " A J-Link program of this command could not be stopped, so it may still hold the probe. "
        "End the J-Link process before you use the probe again.")),
])
def test_a_write_without_proof_is_not_ok_and_not_repeated(
        tmp_path, monkeypatch, text, stopped, read_back, message):
    stub = Stub(monkeypatch, [Spawned(text, returncode=0, stopped=stopped)])
    res = _runner(tmp_path).run(_write(read_back=read_back))
    assert not res.ok and res.write_state == "unknown" and res.message() == message
    assert stub.scripts() == ["w\n"]


def test_a_j_link_left_by_the_probe_check_is_no_retry(tmp_path, monkeypatch):
    """J-Link ran once, so neither the message nor the attempt numbers may show a second try."""
    stub = Stub(monkeypatch, [OK], [Spawned(listed(SERIAL).stdout, returncode=0, stopped=False)])
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.cause is Cause.JLINK_NOT_STOPPED and len(stub.sent) == 1
    assert js.retries(res) is None and [a.attempt for a in res.attempts] == [1, 1]


def test_a_second_look_at_usb_is_reported_as_that(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    seen = [[], [PROBE]]
    guard = _guard(lambda: seen.pop(0) if len(seen) > 1 else seen[0])
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.ok and len(stub.sent) == 2 and js.retries(res) == (
        "the probe was missing on USB in the probe check before the x session, so tan checked USB "
        "again")


# ── the probe check before a session ────────────────────────────────────────


def test_the_probe_is_checked_before_every_attempt(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [BEFORE, OK])
    guard = _guard()
    assert _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n")).ok
    assert [s.script == jr.LISTING for s in stub.sent] == [True, False, True, False]
    assert all(s.env["TAN_PROBE_USB_PATH"] == "3-4.2" for s in stub.sent)
    assert guard.tripped is None


def test_a_probe_that_is_re_enumerating_is_waited_for(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    seen = [[], [PROBE]]
    guard = _guard(lambda: seen.pop(0) if len(seen) > 1 else seen[0])
    res = _runner(tmp_path, guard).run(jr.Job(Kind.RESET, "pulse", "r0\n"))
    assert res.ok and [a.outcome for a in res.attempts] == [
        Outcome.PROBE_LOST, Outcome.OK, Outcome.OK]
    assert stub.scripts() == ["r0\n"] and stub.waits == [2.0]


@pytest.mark.parametrize("now,outcome,tries", [
    ([], Outcome.PROBE_LOST, 2),
    ([JLinkProbe("3-9", "1")], Outcome.PROBE_LOST, 2),  # another probe came, the selected went
    ([JLinkProbe("3-4.2", "1")], Outcome.PROBE_CHANGED, 1),
    ([JLinkProbe("3-9", SERIAL)], Outcome.PROBE_CHANGED, 1),
    ([PROBE, JLinkProbe("3-9", SERIAL)], Outcome.PROBE_CHANGED, 1),  # its serial names two now
])
@pytest.mark.parametrize("before_listing", [0, 1])
def test_another_set_of_probes_stops_the_session(
        tmp_path, monkeypatch, now, outcome, tries, before_listing):
    """Also when they change while `ShowEmuList` runs, which can take most of a minute."""
    stub = Stub(monkeypatch, [OK])
    seen = [[PROBE]] * before_listing + [now]
    guard = _guard(lambda: seen.pop(0) if len(seen) > 1 else seen[0])
    res = _runner(tmp_path, guard).run(jr.Job(Kind.RESET, "pulse", "r0\n"))
    assert res.refused and res.outcome is outcome and len(res.attempts) == tries
    assert stub.scripts() == [] and guard.tripped_code == "verify-failed"
    assert res.cause.value == outcome.value and res.message()


@pytest.mark.parametrize("before,after", [
    ([PROBE], [PROBE, JLinkProbe("3-9", "1")]), ([PROBE, JLinkProbe("3-9", "1")], [PROBE])])
def test_other_probes_may_come_and_go(tmp_path, monkeypatch, before, after):
    stub = Stub(monkeypatch, [OK])
    guard = _guard(lambda: after)
    guard.snapshot = probe_set(before)
    assert _runner(tmp_path, guard).run(jr.Job(Kind.RESET, "pulse", "r0\n")).ok
    assert stub.scripts() == ["r0\n"]


@pytest.mark.parametrize("line,now,cause,words", [
    ("Cannot connect to J-Link.", [PROBE], Cause.PROBE_NOT_OPENED, "could not open it"),
    ("Cannot connect to J-Link.", [], Cause.PROBE_LOST, "no longer on USB"),
    ("No emulators connected.", [PROBE], None, "is on USB, but J-Link does not find it"),
    ("Cannot connect to J-Link.", None, Cause.PROBE_NOT_OPENED, "could not open it"),
    ("No emulators connected.", None, Cause.PROBE_LOST, "no longer on USB"),
])
def test_only_a_probe_that_is_not_listed_is_lost(tmp_path, monkeypatch, line, now, cause, words):
    """`now`: the USB list after the session; `None`: this computer has none."""
    Stub(monkeypatch, [Spawned(line + "\n", returncode=1)])
    lists = [[PROBE], [PROBE], now]
    guard = _unpinned() if now is None else _guard(
        lambda: lists.pop(0) if len(lists) > 1 else lists[0])
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert not res.ok and res.cause is cause and words in res.message()


def test_a_probe_on_usb_that_j_link_does_not_list_has_no_cause(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK], [listed()])
    res = _runner(tmp_path).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and res.cause is None and stub.scripts() == []
    assert "is on USB, but J-Link does not find it" in res.message()


def test_an_unreadable_usb_tree_stops_the_session(tmp_path, monkeypatch):
    def broken():
        raise ProbeEnumerationError("no sysfs")

    stub = Stub(monkeypatch, [OK])
    guard = _guard(broken)
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and stub.sent == [] and "no sysfs" in guard.tripped
    assert res.cause is None and len(res.attempts) == 1  # not "the probe is gone"


@pytest.mark.parametrize("guard", [_guard, _unpinned])
def test_no_listed_probe_means_no_session(tmp_path, monkeypatch, guard):
    stub = Stub(monkeypatch, [OK], [listed()])
    res = _runner(tmp_path, guard()).run(jr.Job(Kind.RESET, "x", "r0\n"))
    assert res.refused and stub.scripts() == []


def test_a_serial_that_was_never_seen_is_not_a_lost_probe(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK], [listed("1", "2")])
    guard = _guard(lambda: None, usb_path=None, visible=None)
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.refused and res.cause is Cause.NO_PROBE and len(stub.sent) == 1  # no repeat
    assert SERIAL in res.message() and "1, 2" in res.message() and "no longer" not in res.message()


# ── the same probe all the way ──────────────────────────────────────────────


def test_the_probe_of_the_first_check_is_used_from_then_on(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK], [listed(SERIAL), listed("999")])
    runner = _runner(tmp_path, _unpinned())
    res = runner.run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.ok and stub.scripts() == [f"SelectEmuBySN {SERIAL}\nx\n"]
    assert res.script == f"exec DisableAutoUpdateFW\nSelectEmuBySN {SERIAL}\nx\n"
    second = runner.run(jr.Job(Kind.READ, "y", "y\n"))
    assert second.refused and second.cause is Cause.PROBE_CHANGED and len(stub.scripts()) == 1


@pytest.mark.parametrize("answer", [
    Spawned(OK.stdout.replace("S/N: 600000000", "S/N: 700000000"), returncode=0),
    Spawned("TAN_PROBE_ISOLATED_USB_PATH=3-9\n" + OK.stdout, returncode=0),
    Spawned(PRE_TARGET_CRASH.replace("S/N: 600000000", "S/N: 700000000"), returncode=139),
])
@pytest.mark.parametrize("list_probes", [True, False])
def test_a_session_with_another_probe_is_never_ok(tmp_path, monkeypatch, answer, list_probes):
    stub = Stub(monkeypatch, [answer, OK])
    res = _runner(tmp_path, list_probes=list_probes).run(jr.Job(Kind.IDENTIFY, "x", "x\n"))
    assert not res.ok and res.cause is Cause.PROBE_CHANGED and len(stub.scripts()) == 1
    assert "opened another probe" in res.message() and "600000000" in res.message()


def test_without_the_listing_the_usb_devices_are_still_checked(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK])
    guard = _guard(lambda: [JLinkProbe("3-9", "1")])
    res = _runner(tmp_path, guard, list_probes=False).run(jr.Job(Kind.RESET, "x", "r0\n"))
    assert res.cause is Cause.PROBE_LOST and stub.sent == []


def test_a_wrapper_for_another_place_is_a_changed_probe(tmp_path, monkeypatch):
    stub = Stub(monkeypatch, [OK], [listed(SERIAL, extra="TAN_PROBE_ISOLATED_USB_PATH=3-9\n")])
    guard = _guard()
    res = _runner(tmp_path, guard).run(jr.Job(Kind.READ, "x", "x\n"))
    assert res.cause is Cause.PROBE_CHANGED and guard.tripped_code == "ambiguous"
    assert "3-9" in res.message() and "3-4.2" in res.message() and stub.scripts() == []


# ── the transcript file ─────────────────────────────────────────────────────


def test_where_the_transcript_goes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    cache = os.path.join(str(tmp_path / "xdg"), "tan", "probe-logs")
    assert os.path.dirname(jr.transcript_file("reset")) == cache
    assert os.path.dirname(jr.transcript_file("p", str(tmp_path / "none"))) == cache
    inside = jr.transcript_file("probe-read", str(tmp_path))
    assert os.path.dirname(inside) == os.path.join(str(tmp_path), "flash-logs")
    assert os.path.basename(inside).startswith("probe-read-") and inside.endswith("Z.log")


def test_an_unwritable_transcript_does_not_fail_the_session(tmp_path, monkeypatch):
    Stub(monkeypatch, [OK])
    (tmp_path / "logs").write_text("a file, not a directory")
    runner = _runner(tmp_path)
    assert runner.run(jr.Job(Kind.READ, "x", "x\n")).ok
    assert runner.transcript_error and runner.connection()["transcriptPath"] is None


def test_runs_in_the_same_second_never_share_a_file(tmp_path, monkeypatch):
    path = str(tmp_path / "logs" / "p-20260101T000000Z.log")
    monkeypatch.setattr(os.path, "lexists", lambda _p: False)  # as if both had just looked
    start, names = threading.Barrier(8), []

    def write(n):
        start.wait()
        names.append((jr._create(path, f"run {n}\n"), f"run {n}\n"))

    threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len({name for name, _t in names}) == 8
    assert all(open(name, encoding="utf-8").read() == text for name, text in names)


def test_only_old_transcripts_of_the_same_command_are_removed(tmp_path):
    def make(name, age_s):
        path = tmp_path / name
        path.write_text("x")
        os.utime(path, (time.time() - age_s,) * 2)
        return path

    old = [make(f"p-202501{n:02}T000000Z.log", 1e6) for n in range(1, 16)]
    other = make("p-x-20240101T000000Z.log", 1e6)
    running = make("p-20240101T000000Z.log", 60)  # the oldest name, but just written to
    jr._create(str(tmp_path / "p-20260101T000000Z.log"), "new\n")
    assert running.exists() and other.exists() and not old[0].exists() and old[-1].exists()


@pytest.mark.parametrize("during_check", [True, False])
def test_ctrl_c_keeps_the_transcript(tmp_path, monkeypatch, during_check):
    err = KeyboardInterrupt()
    err.jlink_output = Spawned("Connecting to J-Link\n", "tan was interrupted")
    Stub(monkeypatch, [err], [err] if during_check else [listed(SERIAL)])
    runner = _runner(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        runner.run(jr.Job(Kind.READ, "x", "x\n"))
    text = open(runner.transcript_path, encoding="utf-8").read()
    assert "(interrupted)" in text and "Connecting to J-Link\n" in text


@pytest.mark.parametrize("ending,said", [
    ({}, "tan was interrupted and stopped J-Link."),
    ({"certain": False}, "whether a J-Link still runs"), ({"stopped": False}, "End the J-Link")])
@pytest.mark.parametrize("kind", [Kind.READ, Kind.RESET])
def test_an_interrupt_says_what_became_of_j_link(tmp_path, monkeypatch, capsys, kind, ending, said):
    err = KeyboardInterrupt()
    err.jlink_output = Spawned("", "tan was interrupted", **ending)
    Stub(monkeypatch, [err])
    runner = _runner(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        runner.run(jr.Job(kind, "x", "x\n"))
    out, told = capsys.readouterr()
    assert out == "" and said in told and said in open(runner.transcript_path).read()
    assert ("held in reset" in told) is (kind is Kind.RESET)
