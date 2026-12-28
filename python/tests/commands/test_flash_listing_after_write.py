# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: what `tan flash` says when a list of the probes fails after a write session of the run has
started. It does not say to run the command again, and pulling the probe out is not the first step. Without
a write every text stays as it was. Every J-Link here is a function in this process."""
from __future__ import annotations

import os
import signal

import pytest

from tan.commands import flash_cmd, flash_listing
from tan.commands import jlink_choice as choice
from tan.core import jlink_session as js
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, ProbeSelection, probe_set
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_list_repeats import (
    CRASH_LEFT, GOOD, LATE, NOT_OPENED, OTHER, RUNS_ON, Case, _out,
)
from tests.commands.test_flash_probe_selection import C
from tests.commands.test_flash_read_session import BEFORE, CRASHED
from tests.commands.test_flash_sector_guard import _change_before, _flash, _jlink, _message
from tests.commands.test_flash_sessions import _lists, _seen
from tests.commands.test_flash_write_guard import _two_slices
from tests.commands.test_jlink_messages import recorded

NOT_STARTED = "The J-Link session that needs this list was not started."
NOTHING = "Nothing was written for this entry."
THIS = "The data of this write may be on the board, but it is not proven."
EARLIER = "The data that an earlier entry wrote may be on the board, but this list does not prove it."
NO_JLINK = "no JLinkExe or JLink.exe runs on the PC with the probe"


def _step(option, may_run=False):
    hold = f" until {NO_JLINK}. Then" if may_run else ", and"
    return (f"Keep the board switched on{hold} read the data with `tan probe dump ADDR LENGTH --out "
            f"FILE{option}` and compare it; do not start another flash before that.")


OPTION = f" --probe-serial {C.serial}"
RUNS = ("J-Link did not finish the list of the probes and may still be running, so tan started no other "
        "J-Link.")
CRASH = ("The J-Link program crashed (exit 139) on each of 3 tries. J-Link V9.74 crashes now and then when "
         f"it opens the probe, so install a newer one. {NOT_STARTED}")
WRAPPER = "The J-Link wrapper (JLinkExe) refused to start J-Link and gave no reason (exit 5)."
FOREIGN = ("The J-Link program or its wrapper (JLinkExe) stopped before J-Link started (exit 5): "
           "`wrap: no answer`. tan has not checked this cause.")
BUSY = ("Another program seems to use the J-Link probe, so the J-Link that lists the probes could not open "
        "it. The J-Link of this flash may still be closing. If JLinkExe or JLink.exe runs, wait until it has "
        "ended; close any other program that uses the probe, for example OpenOCD or another debugger, before "
        f"you start another command. {NOT_STARTED}")
NOT_FOUND = (f"The probe with serial {C.serial} is on USB, but J-Link does not find it.")
ANOTHER = (f"J-Link now finds another probe (serial {C.serial}) than the one tan checked first (serial 111).")
CHANGED = "The J-Link probes on USB changed after tan selected one."
TOO_OLD = ("J-Link V8.82 (JLinkExe) is too old to write the MRAM of this chip, so tan started no write.")
OLD_BANNER = "SEGGER J-Link Commander V8.82 (Compiled Dec  1 2025 10:00:00)\n"
NOW_ON_USB = choice.probes(probe_set([JLinkProbe(C.usb_path, "5")]))


def _swapped(guard):
    guard.selection, guard.serial_seen = ProbeSelection(None, None, "auto", 1), "111"


def _too_old(guard):
    guard.writes_to = "AE822FA0E5597LS0_M55_HP"


def _unreadable(guard):
    def fail():
        raise ProbeEnumerationError("no sysfs")

    guard.enumerate_probes = fail


def _listed(*serials):
    return _out("".join(
        f"J-Link[{n}]: Connection: USB, Serial number: {sn}, ProductName: J-Link\n"
        for n, sn in enumerate(serials)), 0)


def _unpinned(guard):
    """No option, and tan cannot see the USB devices."""
    guard.selection, guard.snapshot = ProbeSelection(None, None, "auto", None), None


def _not_on_usb(guard):
    """--probe-serial, and tan cannot see the USB devices."""
    guard.selection, guard.snapshot = ProbeSelection(C.serial, None, "cli-serial", None), None


def _end(cause):
    """A text of the generic kind without a write: the cause and its step, then `NOT_STARTED`."""
    return f"{cause} {NOT_STARTED}"


#: name -> answers of J-Link, keywords of `Case`, change of the guard, text without a write, the cause after one
FAILURES = {
    "crash": ([BEFORE] * 9, {}, None, CRASH, "The J-Link program crashed (exit 139) on each of 3 tries."),
    "crash at an unknown place": (
        [CRASHED] * 9, {}, None, CRASH, "The J-Link program crashed (exit 139) on each of 3 tries."),
    "time limit": (
        [LATE] * 9, {}, None,
        _end("The J-Link program did not finish within 75 s on each of 2 tries and tan stopped it. The board "
             "may have been reset. Unplug the probe, plug it in and run the command again."),
        "The J-Link program did not finish within 75 s on each of 2 tries and tan stopped it, so the board "
        "may have been reset."),
    "may still run": (
        [RUNS_ON], {}, None, f"{RUNS} Wait until {NO_JLINK}, then run the same command again.", RUNS),
    "crash and may still run": (
        [CRASH_LEFT], {}, None, f"{RUNS} Wait until {NO_JLINK}, then run the same command again.", RUNS),
    "signal and may still run": (
        [_out(timed_out=True, ended=False, signals=(signal.SIGTERM,))], {}, None,
        f"{RUNS} Wait until {NO_JLINK}, then run the same command again.", RUNS),
    "signal": (
        [_out(GOOD.stdout, 0, ended=True, signals=(signal.SIGTERM,))], {}, None,
        f"tan was told to end. {NOT_STARTED}", "tan was told to end."),
    "not opened": (
        [NOT_OPENED] * 9, {}, None,
        _end("J-Link found the probe but could not open it. Close other programs that use it, or unplug it "
             "and plug it in, then run the command again."),
        "J-Link found the probe but could not open it."),
    "no output": (
        [_out("", 1)], {}, None,
        _end("J-Link did not list the probes completely (exited rc=1). Correct that and run the "
             "command again."),
        "J-Link did not list the probes completely (exited rc=1)."),
    "another probe in the list": (
        [OTHER], {}, None,
        f"{NOT_FOUND} Check that your user may open USB devices (the SEGGER udev rules), then run the command "
        "again.", NOT_FOUND),
    "probe gone from USB": (
        [], {"usb": [[]] * 4}, None,
        _end("The J-Link probe is no longer on USB. Check its cable and run the command again."),
        "The J-Link probe is no longer on USB."),
    "other probes on USB": (
        [], {"usb": [[JLinkProbe(C.usb_path, "5")]]}, None,
        _end(f"{CHANGED} Check which board is connected and run the command again. Before: "
             f"{choice.probes(probe_set([C]))}. Now: {NOW_ON_USB}."),
        CHANGED),
    "USB cannot be read": (
        [], {}, _unreadable,
        _end("tan cannot read the list of USB devices (no sysfs), so it does not know which probe is "
             "connected. Correct that and run the command again."),
        "tan cannot read the list of USB devices (no sysfs), so it does not know which probe is connected."),
    "swapped probe": (
        [], {}, _swapped, _end(f"{ANOTHER} Check which board is connected and run the command again."), ANOTHER),
    "too old": (
        [_out(OLD_BANNER + GOOD.stdout, 0)], {}, _too_old,
        f"{TOO_OLD} Install J-Link V9.46 or newer, or name another J-Link with --jlink, then run the same "
        "command again.", TOO_OLD),
    "J-Link could not start": (
        [_out("could not spawn: no such file", -1, started=False)], {}, None,
        _end("The J-Link program JLinkExe could not be started (could not spawn: no such file). Correct that, "
             "or name another program with --jlink."),
        "The J-Link program JLinkExe could not be started (could not spawn: no such file)."),
    "several probes": (
        [_listed("111", "222")], {}, _unpinned,
        "Several J-Link probes are connected and tan cannot tell which one to use. Choose one with "
        "--probe-serial. Found: 111, 222.",
        "Several J-Link probes are connected and tan cannot tell which one to use."),
    "probes with one serial": (
        [_listed("111", "111")], {}, _unpinned,
        "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Unplug the others, or "
        "use a J-Link wrapper that shows only the wanted probe. Found: 111, 111.",
        "Several J-Link probes have the same serial, and J-Link cannot tell them apart without a wrapper that "
        "shows only the wanted one."),
    "a serial that J-Link does not list": (
        [OTHER], {}, _not_on_usb,
        f"J-Link does not find the probe with serial {C.serial}. Check --probe-serial and the cable, then run "
        "the command again. Found: 111.", f"J-Link does not find the probe with serial {C.serial}."),
    "USB changes during the list": (
        [], {"usb": [[C], [JLinkProbe(C.usb_path, "5")]]}, None,
        _end(f"{CHANGED} Check which board is connected and run the command again. Before: "
             f"{choice.probes(probe_set([C]))}. Now: {NOW_ON_USB}."),
        CHANGED),
}
STATES = ["no write", "write of this entry", "write of an earlier entry"]


def _start(run, state, starts=1):
    if state != "no write":
        run.ctx.sessions.look("MRAM write", js.Kind.MRAM_WRITE, js.Outcome.OK, None, 0, starts)
    if state == "write of an earlier entry":
        run.ctx.sessions.new_entry()


def _run(monkeypatch, tmp_path, state, answers, kw, change):
    run = Case(monkeypatch, tmp_path, answers, **kw)
    if change:
        change(run.guard)
    _start(run, state)
    assert run.check() is not None
    return run


def _never(text):
    """After a write."""
    for words in ("run the same command again", "run the command again", "tan reset", "Unplug", "unplug"):
        assert words not in text, text


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name", FAILURES)
def test_each_failure_of_the_list(monkeypatch, tmp_path, name, state):
    answers, kw, change, unwritten, cause = FAILURES[name]
    run = _run(monkeypatch, tmp_path, state, list(answers), dict(kw), change)
    if state == "no write":
        assert run.message == unwritten
        assert run.ctx.sessions.list_cause == ""
        return
    _never(run.message)
    data = THIS if state == "write of this entry" else f"{EARLIER} {NOTHING}"
    option = "" if change in (_swapped, _unpinned) else OPTION
    assert run.message == f"{cause} {data} {_step(option, may_run=cause == RUNS)}"
    assert run.ctx.sessions.list_cause == cause


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name, answer, unwritten, written, cause", [
    ("wrapper without a reason", _out("TAN_JLINK_STARTS=0\n", 5),
     f"{WRAPPER} Check the wrapper's own log or its reservation, then run the command again.",
     f"{WRAPPER} Check the wrapper's own log or its reservation before you start another command.", WRAPPER),
    ("line of a wrapper", _out("wrap: no answer\n", 5),
     f"{FOREIGN} The probe is on USB. Correct what this line names, for example close another program that "
     "uses the probe, then run the command again.",
     f"{FOREIGN} The probe is on USB. Correct what this line names, for example close another program that "
     "uses the probe, before you start another command.",
     FOREIGN),
])
def test_a_wrapper(monkeypatch, tmp_path, name, answer, unwritten, written, cause, state):
    """These had their words for a list after the write. Now also for a write of an earlier entry."""
    run = _run(monkeypatch, tmp_path, state, [answer], {}, None)
    tail = NOT_STARTED if state == "write of this entry" else NOTHING
    assert run.message == f"{unwritten if state == 'no write' else written} {tail}"
    if state != "no write":
        _never(run.message)
        assert run.ctx.sessions.list_cause == cause


@pytest.mark.parametrize("state", STATES)
def test_a_busy_probe(monkeypatch, tmp_path, state):
    answer = _out(recorded("V10.16", "probe-busy").stdout, 1)
    run = _run(monkeypatch, tmp_path, state, [answer] * 9, {}, None)
    if state == "no write":
        assert run.message == _end(js.SENTENCES[js.Cause.PROBE_BUSY])
        return
    _never(run.message)
    assert run.message == BUSY


def test_a_write_that_did_not_start_changes_nothing(monkeypatch, tmp_path):
    run = Case(monkeypatch, tmp_path, [_out("", 1)])
    _start(run, "write of an earlier entry", starts=0)
    run.check()
    assert run.message == FAILURES["no output"][3]


def test_a_session_of_the_entry_is_enough_without_a_row(monkeypatch, tmp_path):
    run = Case(monkeypatch, tmp_path, [_out("", 1)])
    run.guard.block["session"] = {}
    run.check()
    assert run.message == f"{FAILURES['no output'][4]} {THIS} {_step(OPTION)}"


# ── whole runs ──────────────────────────────────────────────────────────────

BROKEN = flash_cmd._Outcome(success=False, returncode=1)
LOST = "J-Link did not list the probes completely (exited rc=1)."


@pytest.mark.parametrize("nth, block", [(4, "bootProbe"), (5, "freshReadback")])
def test_flow_d_between_the_write_and_the_read_back(tmp_path, monkeypatch, nth, block):
    _lists(monkeypatch, [BROKEN], nth)
    out = _flash(tmp_path, monkeypatch, **_seen())
    # The one probe was chosen without an option, so the command names none.
    assert _jlink(out)[block]["reason"] == f"{LOST} {THIS} {_step('')}"
    # What tan knows about the write is not changed by a list.
    # A good write has no `written`, and a list does not add one.
    assert out[0] == 0 and "written" not in _jlink(out)["haltBeforeWrite"]


def test_flow_d_a_later_entry(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    _lists(monkeypatch, [BROKEN], 6)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "ok"
    said = _message(out, 1)
    _never(said)
    assert EARLIER in said and _step("") in said


#: `TAN_JLINK_STARTS=0`: the wrapper says that no J-Link started, so the end is proven.
def _wrapper(text):
    return flash_cmd._Outcome(success=False, stderr=f"{text}TAN_JLINK_STARTS=0\n", returncode=5)


@pytest.mark.parametrize("bad, cause", [
    # An exit without output proves no end.
    (BROKEN, "so tan started no other J-Link"),
    (_wrapper(""), "refused to start J-Link and gave no reason (exit 5)"),
    (_wrapper("wrap: no answer\n"), "`wrap: no answer`. tan has not checked this cause"),
], ids=["may still run", "wrapper without a reason", "line of a wrapper"])
def test_the_second_round_has_one_next_step(tmp_path, monkeypatch, bad, cause):
    """The old data had changed, and the list before the second read fails. The message of that case has
    its own next step, so the list gives only the cause."""
    _lists(monkeypatch, [bad], 4, before=_change_before(1))
    out = _flash(tmp_path, monkeypatch, **_seen())
    said = _message(out)
    assert out[0] == 1 and "tan could not read it again: " in said and cause in said
    for words in (THIS, EARLIER, "tan probe dump", "before you start another command", "the command again."):
        assert words not in said.partition("The board may hold")[0], said
    assert said.count("Keep the board switched on") == 1
    assert _jlink(out)["haltBeforeWrite"]["written"] == "unknown"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="--raw needs POSIX")
@pytest.mark.parametrize("after_the_write", [False, True])
def test_raw(tmp_path, monkeypatch, after_the_write):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake, wrote = raw.FakeJlink(monkeypatch), []
    fake.blobs, inner = blobs, fake._spawn

    def start(argv, script, *a, **k):
        if "loadbin" in script:
            wrote.append(script)
        elif "ShowEmuList" in script and bool(wrote) is after_the_write:
            return BROKEN
        return inner(argv, script, *a, **k)

    jlink_double.put(monkeypatch, start)
    out = raw._run(tmp_path, raw._specs(paths), readback=True)
    said = out[1]["entries"][0]["message"]
    assert out[0] == 1 and len(wrote) == after_the_write
    if not after_the_write:
        assert said.endswith(f"{RUNS} Wait until {NO_JLINK}, then run the same command again.")
        return
    _never(said)
    assert THIS in said and "tan probe dump ADDR LENGTH --out FILE" in said
    assert [i.code for i in out[2] if i.severity == "error"] == ["flash.probe-verify-failed"]
