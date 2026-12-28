# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the repeats of the list of the probes (`flash_listing.check`) that `tan flash` reads before
each J-Link session: how often it starts J-Link, how it waits, what it reports, and when it stops.

These tests were written before the loop moved to `jlink_runner.tried`, and say what must stay the same. Every
J-Link here is a function in this process. The decisions for each possible answer are in
`test_jlink_repeat_decisions.py`, and whole runs of `tan flash` in `test_flash_sessions.py`."""
from __future__ import annotations

import signal
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_jlink, flash_listing, flash_stopped
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Sessions
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core.jlink_probe import CODE_VERIFY_FAILED, JLinkProbe, ProbeSelection, probe_set
from tests.commands.test_flash_probe_selection import A, C
from tests.commands.test_flash_read_session import BEFORE, CRASHED

NAME, SLEEP, STABLE = "probe check before flash", "sleep 2.0", "stable 2.0"


def _out(text="", code=1, **kw):
    return flash_jlink.ReadOutcome(code == 0, text, "", code, captured=True, **kw)


GOOD = _out(f"J-Link[0]: Connection: USB, Serial number: {C.serial}, ProductName: J-Link", 0)
OTHER = _out("J-Link[0]: Connection: USB, Serial number: 111, ProductName: J-Link", 0)
LATE = _out(timed_out=True)
NOT_OPENED = _out("Cannot connect to J-Link.\n")
BROKEN = _out("Something else\n")
#: What a J-Link that tan never stops can leave (`flash_jlink._apart`).
RUNS_ON = _out(timed_out=True, ended=False)
CRASH_LEFT = _out(BEFORE.stdout, 139, ended=False)
TERM, INT = signal.SIGTERM, signal.SIGINT


class Case:
    """`check` with these answers of J-Link, then good ones. `trace`: what tan did, in order. `usb`: what
    each look at the USB devices shows, then the selected probe."""

    def __init__(self, monkeypatch, tmp_path, answers, *, usb=(), ctx=True, block=True, real_wait=False):
        self.trace, self.scripts, left, looks = [], [], list(answers), list(usb)

        def run(_argv, script, *_a, **_k):
            self.trace.append("J-Link")
            self.scripts.append(script)
            return left.pop(0) if left else GOOD

        monkeypatch.setattr(flash_jlink, "run", run)
        monkeypatch.setattr(flash_listing, "is_wrapper", lambda _exe: False)
        monkeypatch.setattr(jr, "_sleep", lambda s: self.trace.append(f"sleep {s}"))
        if not real_wait:
            monkeypatch.setattr(
                jr, "wait_until_stable", lambda _g, since=0.0: self.trace.append(f"stable {since}"))
        monkeypatch.setattr(flash_stopped, "say", lambda text: self.trace.append(f"say {text}"))
        self.ctx = SimpleNamespace(
            sessions=Sessions(), build_root=str(tmp_path), stopped_by=[], ctrl_c_in=[]) if ctx else None
        self.guard = flash_cmd._ProbeGuard(
            ProbeSelection(C.serial, C.usb_path, "cli-serial", 1), probe_set([C]),
            lambda: looks.pop(0) if looks else [C], None, ctx=self.ctx, entry_id="e",
            block={} if block else None)

    def check(self):
        self.code, self.message, _how = flash_listing.check(self.guard, "JLinkExe", "JLinkExe", None)
        return self.code

    @property
    def did(self):
        """The trace, with one word for each message."""
        return ["say" if t.startswith("say ") else t for t in self.trace]

    @property
    def rows(self):
        return [(r.session, r.attempt, str(r.outcome)) for r in self.ctx.sessions.attempts]


@pytest.fixture
def case(monkeypatch, tmp_path):
    return lambda answers, **kw: Case(monkeypatch, tmp_path, answers, **kw)


# ── the tries and the waits ─────────────────────────────────────────────────


@pytest.mark.parametrize("bad, tries, outcome, waits", [
    (BEFORE, 3, "crashed-before-target", [SLEEP]), (CRASHED, 3, "crashed-after-target", [SLEEP]),
    (LATE, 2, "timed-out", [SLEEP, STABLE]), (NOT_OPENED, 2, "probe-not-opened", [SLEEP])],
    ids=["crash", "crash at an unknown place", "time limit", "not opened"])
@pytest.mark.parametrize("late_success", [True, False])
def test_the_number_of_tries_and_the_order(case, bad, tries, outcome, waits, late_success):
    """tan says that it looks again, waits, and after a stop of J-Link also until the probe is stable."""
    run = case([bad] * (tries - 1 if late_success else 9))
    code = run.check()
    assert run.did == ["J-Link", "say", *waits] * (tries - 1) + ["J-Link"]
    assert run.scripts == [jr.LISTING] * tries
    assert code == (None if late_success else CODE_VERIFY_FAILED)
    ends = [outcome] * (tries - 1) + ["ok" if late_success else outcome]
    assert run.rows == [(NAME, n + 1, end) for n, end in enumerate(ends)]
    assert len(run.guard.block["sessionRetries"]) == tries - 1
    # Only a J-Link that tan stopped at the end is a reason to stop the whole run.
    assert run.ctx.stopped_by == (
        [("e", messages.STOP_JLINK)] if bad is LATE and not late_success else [])


def test_a_good_list_is_read_once(case):
    run = case([])
    assert run.check() is None and run.did == ["J-Link"] and run.rows == [(NAME, 1, "ok")]
    assert run.guard.block == {} and run.ctx.stopped_by == [] and run.guard.serial_seen == C.serial


@pytest.mark.parametrize("bad", [BROKEN, OTHER], ids=["another error", "another probe"])
def test_what_is_not_repeated(case, bad):
    run = case([bad])
    assert run.check() is not None and run.did == ["J-Link"]
    assert run.guard.block.get("sessionRetries") is None and run.ctx.stopped_by == []


@pytest.mark.parametrize("answers, did, code", [
    ([BEFORE, LATE], ["J-Link", "say", SLEEP, "J-Link"], CODE_VERIFY_FAILED),
    ([LATE, BEFORE], ["J-Link", "say", SLEEP, STABLE, "J-Link", "say", SLEEP, "J-Link"], None),
    ([LATE, BEFORE, BEFORE], ["J-Link", "say", SLEEP, STABLE, "J-Link", "say", SLEEP, "J-Link"],
     CODE_VERIFY_FAILED),
    ([BEFORE, BEFORE, LATE], ["J-Link", "say", SLEEP] * 2 + ["J-Link"], CODE_VERIFY_FAILED),
    ([NOT_OPENED, BEFORE], ["J-Link", "say", SLEEP] * 2 + ["J-Link"], None),
    ([BEFORE, BROKEN], ["J-Link", "say", SLEEP, "J-Link"], CODE_VERIFY_FAILED),
])
def test_mixed_failures_share_one_count(case, answers, did, code):
    """The wait for a stable probe belongs to the try right before it, and not to an older one."""
    run = case(answers)
    assert run.check() == code and run.did == did


# ── the probe on USB ────────────────────────────────────────────────────────


@pytest.mark.parametrize("usb, did, code, ends", [
    # Not there before the start: no J-Link, and one more try (each try looks twice).
    ([[]], ["say", SLEEP, "J-Link"], None, ["probe-lost", "ok"]),
    ([[]] * 4, ["say", SLEEP], CODE_VERIFY_FAILED, ["probe-lost"] * 2),
    # Gone after a good list.
    ([[C], []], ["J-Link", "say", SLEEP, "J-Link"], None, ["probe-lost", "ok"]),
    ([[C], [], []], ["J-Link", "say", SLEEP], CODE_VERIFY_FAILED, ["probe-lost"] * 2),
    # Another probe in its place.
    ([[A]], ["say", SLEEP, "J-Link"], None, ["probe-lost", "ok"]),
    ([[JLinkProbe(C.usb_path, "5")]], [],
     CODE_VERIFY_FAILED, ["probe-changed"]),
])
def test_a_probe_that_leaves_usb(case, usb, did, code, ends):
    run = case([], usb=usb)
    assert run.check() == code and run.did == did
    assert run.rows == [(NAME, n + 1, end) for n, end in enumerate(ends)]
    assert run.ctx.stopped_by == []


def test_after_a_stop_tan_waits_until_the_probe_is_back(case):
    """With the real wait: the probe leaves USB for a moment, and J-Link starts only after that."""
    run = case([LATE], usb=[[C], [C], [], [], []], real_wait=True)
    assert run.check() is None and run.did.count("J-Link") == 2
    between = run.did[run.did.index(SLEEP) + 1:-1]
    assert run.did[:3] == ["J-Link", "say", SLEEP] and len(between) >= 3
    assert set(between) == {f"sleep {js.RECOVERY_POLL_S}"}


# ── when it stops ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [RUNS_ON, CRASH_LEFT], ids=["time limit", "crash"])
def test_nothing_starts_beside_a_j_link_that_may_still_run(case, bad):
    run = case([bad])
    assert run.check() == CODE_VERIFY_FAILED and run.did == ["J-Link"]
    assert run.message.startswith("J-Link did not finish the list of the probes and may still be running")
    assert run.ctx.stopped_by == [("e", messages.STOP_JLINK)]
    assert "sessionRetries" not in run.guard.block


@pytest.mark.parametrize("text, code", [(GOOD.stdout, 0), (BEFORE.stdout, 139)], ids=["good", "crash"])
def test_after_a_signal_no_other_list_and_no_session(case, text, code):
    """Also when the list itself was good."""
    run = case([_out(text, code, ended=True, signals=(TERM,))])
    assert run.check() == CODE_VERIFY_FAILED and run.did == ["J-Link"]
    assert run.message == f"{messages.TOLD_TO_END}. {flash_listing.NOT_STARTED}"
    assert run.ctx.stopped_by == [("e", messages.STOP_SIGNAL)] and run.ctx.ctrl_c_in == []


def test_a_signal_and_a_j_link_that_may_still_run(case):
    run = case([_out(timed_out=True, ended=False, signals=(INT, TERM))])
    assert run.check() == CODE_VERIFY_FAILED and run.did == ["J-Link"]
    assert run.message.startswith("J-Link did not finish the list of the probes")
    assert run.ctx.stopped_by == [("e", messages.STOP_SIGNAL), ("e", messages.STOP_JLINK)]
    assert run.ctx.ctrl_c_in == ["e"]


def test_a_signal_in_a_later_try(case):
    run = case([BEFORE, _out(BEFORE.stdout, 139, ended=True, signals=(TERM,))])
    assert run.check() == CODE_VERIFY_FAILED and run.did == ["J-Link", "say", SLEEP, "J-Link"]
    assert run.message.startswith(messages.TOLD_TO_END)
    assert run.ctx.stopped_by == [("e", messages.STOP_SIGNAL)]
    assert len(run.guard.block["sessionRetries"]) == 1


def test_ctrl_c_alone_is_noted_once_and_stops_no_repeat(case):
    run = case([_out(BEFORE.stdout, 139, ended=True, signals=(INT,))] * 2)
    assert run.check() is None and run.did == ["J-Link", "say", SLEEP] * 2 + ["J-Link"]
    assert run.ctx.ctrl_c_in == ["e"] and run.ctx.stopped_by == []


@pytest.mark.parametrize("where", ["J-Link", "say", "sleep", "stable"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_ends_it_at_once(case, monkeypatch, where, error):
    run = case([LATE])
    owner, name = {"J-Link": (flash_jlink, "run"), "say": (flash_stopped, "say"), "sleep": (jr, "_sleep"),
                   "stable": (jr, "wait_until_stable")}[where]

    def stop(*_a, **_k):
        raise error

    monkeypatch.setattr(owner, name, stop)
    with pytest.raises(error):
        run.check()
    assert run.did == ["J-Link", "say", SLEEP][:["J-Link", "say", "sleep", "stable"].index(where)]
    assert run.ctx.stopped_by == []


# ── what it reports ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad, usb, said, status, reason", [
    (BEFORE, (), "J-Link crashed (exit 139) when", "139", None),
    (NOT_OPENED, (), "J-Link could not open the probe when", None, "J-Link could not open the probe"),
    (LATE, (), "J-Link timed out when", None, "J-Link timed out"),
    (None, [[]], "The probe was not on USB when", None, "the probe was not on USB"),
])
def test_each_repeat_is_said_and_listed(case, bad, usb, said, status, reason):
    run = case([bad] if bad else [], usb=usb)
    assert run.check() is None
    assert [t for t in run.trace if t.startswith("say ")] == [
        f"say {said} tan looked for the probes. tan looks again."]
    (row,) = run.guard.block["sessionRetries"]
    assert (row["session"], row["exitStatus"], row.get("reason")) == (NAME, status, reason)
    assert row["transcript"] == (None if bad is None else run.ctx.sessions.transcript_path)


@pytest.mark.parametrize("kw", [{"ctx": False}, {"block": False}, {"ctx": False, "block": False}])
@pytest.mark.parametrize("answers, did, code", [
    ([BEFORE] * 9, ["J-Link", "say", SLEEP] * 2 + ["J-Link"], CODE_VERIFY_FAILED),
    ([LATE] * 9, ["J-Link", "say", SLEEP, STABLE, "J-Link"], CODE_VERIFY_FAILED),
    ([_out(GOOD.stdout, 0, ended=True, signals=(TERM,))], ["J-Link"], CODE_VERIFY_FAILED),
    ([LATE], ["J-Link", "say", SLEEP, STABLE, "J-Link"], None)])
def test_without_a_run_of_tan_flash_or_its_report(case, kw, answers, did, code):
    run = case(answers, **kw)
    assert run.check() == code and run.did == did
