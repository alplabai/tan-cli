# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: what `tan flash` says when a list of the probes fails after a write session of the run has
started. It keeps the repair hint, takes out "run again" and "unplug", and gives a next step that can work
and writes nothing. Without a write every text stays as it was. No text here depends on the operating
system. Every J-Link here is a function in this process."""
from __future__ import annotations

import os
import signal

import pytest

from tan.commands import flash_cmd, flash_listing
from tan.commands import jlink_choice as choice
from tan.core import flow_d_messages as messages
from tan.core import jlink_listing_messages as listed
from tan.core import jlink_session as js
from tan.core.jlink_output import read
from tan.core.flow_d_report import VERIFICATION_READBACK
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
from tests.commands.test_flash_write_guard import (
    NO_HALT_AFTER, NO_LISTING, _listing_fails, _reset_note, _run as _whole, _timed_out, _two_slices,
)
from tests.commands.test_jlink_messages import recorded

NOT_STARTED = "The J-Link session that needs this list was not started."
NOTHING = "Nothing was written for this entry."
THIS = "The data of this write may be on the board, but it is not proven."
EARLIER = "The data that an earlier entry wrote may be on the board, but it is not proven."
THE_REST = "After that, flash only the entries that were not written."
NO_JLINK = "no JLinkExe or JLink.exe runs on the PC with the probe"


def _step(option):
    return ("Keep the board switched on. Then read the data with `tan probe dump ADDR LENGTH --out "
            f"FILE{option}` and compare it; do not start another flash before that.")


OPTION = f" --probe-serial {C.serial}"
RUNS = ("J-Link did not finish the list of the probes and may still be running, so tan started no other "
        "J-Link.")
CRASH_AFTER = ("The J-Link program crashed (exit 139) on each of 3 tries. J-Link V9.74 crashes now and then "
               "when it opens the probe, so install a newer one.")
SLOW = ("The J-Link program did not finish within 75 s on each of 2 tries and tan stopped it. The board may "
        "have been reset.")
RUNS_WAIT = f"{RUNS} Wait until {NO_JLINK}"
OPENED = "J-Link found the probe but could not open it."
UDEV = "Check that your user may open USB devices (the SEGGER udev rules)"
GONE = "The J-Link probe is no longer on USB."
NO_USB = "tan cannot read the list of USB devices (no sysfs), so it does not know which probe is connected."
NO_START = "The J-Link program JLinkExe could not be started (could not spawn: no such file. Try again)."
SEVERAL = "Several J-Link probes are connected and tan cannot tell which one to use. Choose one with --probe-serial."
ONE_SERIAL = "Several J-Link probes have the same serial, and J-Link cannot tell them apart."
UNLISTED = f"J-Link does not find the probe with serial {C.serial}. Check --probe-serial and the cable"
LOST = "J-Link did not list the probes completely (exited rc=1)."
CRASH = ("The J-Link program crashed (exit 139) on each of 3 tries. J-Link V9.74 crashes now and then when "
         f"it opens the probe, so install a newer one. {NOT_STARTED}")
WRAPPER = "The J-Link wrapper (JLinkExe) refused to start J-Link and gave no reason (exit 5)."
FOREIGN = ("The J-Link program or its wrapper (JLinkExe) stopped before J-Link started (exit 5): "
           "`wrap: no answer. Try later`. tan has not checked this cause.")
BUSY = ("Another program seems to use the J-Link probe, so the J-Link that lists the probes could not open "
        "it. The J-Link of this flash may still be closing. If JLinkExe or JLink.exe runs, wait until it has "
        "ended; close any other program that uses the probe, for example OpenOCD or another debugger, before "
        f"you start another command.")
NOT_FOUND = f"The probe with serial {C.serial} is on USB, but J-Link does not find it."
ANOTHER = (f"J-Link now finds another probe (serial {C.serial}) than the one tan checked first (serial 111). "
           "Check which board is connected")
CHANGED = "The J-Link probes on USB changed after tan selected one. Check which board is connected"
TOO_OLD = ("J-Link V8.82 (JLinkExe) is too old to write the MRAM of this chip, so tan started no write.")
OLD_BANNER = "SEGGER J-Link Commander V8.82 (Compiled Dec  1 2025 10:00:00)\n"
BOARDS = f"Before: {choice.probes(probe_set([C]))}. Now: {choice.probes(probe_set([JLinkProbe(C.usb_path, '5')]))}."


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


def _by_path(guard):
    guard.selection = ProbeSelection(C.serial, C.usb_path, "cli-usb-path", 1)


def _end(cause):
    """A text of the generic kind without a write: the cause and its step, then `NOT_STARTED`."""
    return f"{cause} {NOT_STARTED}"


#: name -> answers of J-Link, keywords of `Case`, change of the guard, text without a write; after one the
#: cause with its repair hint, and the option of `tan probe dump`
FAILURES = {
    "crash": ([BEFORE] * 9, {}, None, CRASH, CRASH_AFTER, OPTION),
    "crash at an unknown place": ([CRASHED] * 9, {}, None, CRASH, CRASH_AFTER, OPTION),
    "time limit": (
        [LATE] * 9, {}, None, _end(f"{SLOW} Unplug the probe, plug it in and run the command again."), SLOW,
        OPTION),
    "may still run": ([RUNS_ON], {}, None, f"{RUNS_WAIT}, then run the same command again.", f"{RUNS_WAIT}.",
                      OPTION),
    "crash and may still run": (
        [CRASH_LEFT], {}, None, f"{RUNS_WAIT}, then run the same command again.", f"{RUNS_WAIT}.", OPTION),
    "signal and may still run": (
        [_out(timed_out=True, ended=False, signals=(signal.SIGTERM,))], {}, None,
        f"{RUNS_WAIT}, then run the same command again.", f"{RUNS_WAIT}.", OPTION),
    "signal": (
        [_out(GOOD.stdout, 0, ended=True, signals=(signal.SIGTERM,))], {}, None,
        _end("tan was told to end."), "tan was told to end.", OPTION),
    "not opened": (
        [NOT_OPENED] * 9, {}, None,
        _end(f"{OPENED} Close other programs that use it, or unplug it and plug it in, then run the command "
             "again."),
        f"{OPENED} Close other programs that use it.", OPTION),
    "no output": (
        [_out("", 1)], {}, None, _end(f"{LOST} Correct that and run the command again."),
        f"{LOST} Correct that.", OPTION),
    "another probe in the list": (
        [OTHER], {}, None, f"{NOT_FOUND} {UDEV}, then run the command again.", f"{NOT_FOUND} {UDEV}.",
        OPTION),
    "probe gone from USB": (
        [], {"usb": [[]] * 4}, None, _end(f"{GONE} Check its cable and run the command again."),
        f"{GONE} Check its cable and connect it again.", OPTION),
    "other probes on USB": (
        [], {"usb": [[JLinkProbe(C.usb_path, "5")]]}, None,
        _end(f"{CHANGED} and run the command again. {BOARDS}"), f"{CHANGED}. {BOARDS}", OPTION),
    "USB changes during the list": (
        [], {"usb": [[C], [JLinkProbe(C.usb_path, "5")]]}, None,
        _end(f"{CHANGED} and run the command again. {BOARDS}"), f"{CHANGED}. {BOARDS}", OPTION),
    "USB cannot be read": (
        [], {}, _unreadable, _end(f"{NO_USB} Correct that and run the command again."),
        f"{NO_USB} Correct that.", OPTION),
    "swapped probe": (
        [], {}, _swapped, _end(f"{ANOTHER} and run the command again."), f"{ANOTHER}.",
        " --probe-serial 111"),
    "too old": (
        [_out(OLD_BANNER + GOOD.stdout, 0)], {}, _too_old,
        f"{TOO_OLD} Install J-Link V9.46 or newer, or name another J-Link with --jlink, then run the same "
        "command again.", TOO_OLD, OPTION),
    "J-Link could not start": (
        [_out("could not spawn: no such file. Try again", -1, started=False)], {}, None,
        _end(f"{NO_START} Correct that, or name another program with --jlink."),
        f"{NO_START} Correct that, or name another program with --jlink.", OPTION),
    "several probes": (
        [_listed("111", "222")], {}, _unpinned, f"{SEVERAL} Found: 111, 222.", f"{SEVERAL} Found: 111, 222.",
        " --probe-serial SERIAL"),
    "probes with one serial": (
        [_listed("111", "111")], {}, _unpinned,
        f"{ONE_SERIAL} Unplug the others, or use a J-Link wrapper that shows only the wanted probe. Found: "
        "111, 111.",
        f"{ONE_SERIAL} Use a J-Link wrapper that shows only the wanted probe. Found: 111, 111.",
        " --probe-serial SERIAL"),
    "a serial that J-Link does not list": (
        [OTHER], {}, _not_on_usb, f"{UNLISTED}, then run the command again. Found: 111.",
        f"{UNLISTED}. Found: 111.", OPTION),
    "another board at the chosen USB path": (
        [], {"usb": [[JLinkProbe(C.usb_path, "5")]]}, _by_path,
        _end(f"{CHANGED} and run the command again. {BOARDS}"), f"{CHANGED}. {BOARDS}", OPTION),
    "a probe chosen by USB path": (
        [_out("", 1)], {}, _by_path, _end(f"{LOST} Correct that and run the command again."),
        f"{LOST} Correct that.", f" --probe-usb-path {C.usb_path}"),
}
#: `verified`, `unproven`: only an earlier entry wrote, and tan did or did not compare that with the chip.
STATES = ["no write", "this entry", "unproven", "verified"]


def _start(run, state, starts=1):
    sessions = run.ctx.sessions
    block = {"verification": VERIFICATION_READBACK} if state == "verified" else {}
    sessions.new_entry({"jlink": block})
    if state != "no write":
        sessions.look("MRAM write", js.Kind.MRAM_WRITE, js.Outcome.OK, None, 0, starts)
    if state in ("unproven", "verified"):
        sessions.new_entry()


def _run(monkeypatch, tmp_path, state, answers, kw, change):
    run = Case(monkeypatch, tmp_path, answers, **kw)
    if change:
        change(run.guard)
    _start(run, state)
    assert run.check() is not None
    return run


def _after(state, what, option, later=""):
    if state == "verified":
        return " ".join(filter(None, (what, NOTHING, later, THE_REST)))
    data = THIS if state == "this entry" else f"{EARLIER} {NOTHING}"
    return " ".join(filter(None, (what, data, _step(option), later)))


def _can_work(text):
    """After a write: nothing says to flash again or to pull the probe out, and nothing that says to keep
    the board on says to switch it off."""
    for words in ("command again", "tan reset", "Unplug", "unplug", "power off", "off and on"):
        assert words not in text, text


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name", FAILURES)
def test_each_failure_of_the_list(monkeypatch, tmp_path, name, state):
    answers, kw, change, unwritten, what, option = FAILURES[name]
    run = _run(monkeypatch, tmp_path, state, list(answers), dict(kw), change)
    if state == "no write":
        assert run.message == unwritten
        assert run.ctx.sessions.list_cause == ""
        return
    _can_work(run.message)
    later = ("This entry still needs J-Link V9.46 or newer, or name another J-Link with --jlink."
             if name == "too old" else "")
    assert run.message == _after(state, what, option, later)
    assert run.ctx.sessions.list_cause == what
    assert ("not proven" in run.message) == (state != "verified")


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name, answer, unwritten, what", [
    ("wrapper without a reason", _out("TAN_JLINK_STARTS=0\n", 5),
     f"{WRAPPER} Check the wrapper's own log or its reservation, then run the command again.",
     f"{WRAPPER} Check the wrapper's own log or its reservation before you start another command."),
    ("line of a wrapper", _out("wrap: no answer. Try later\n", 5),
     f"{FOREIGN} The probe is on USB. Correct what this line names, for example close another program that "
     "uses the probe, then run the command again.",
     f"{FOREIGN} The probe is on USB. Correct what this line names, for example close another program that "
     "uses the probe, before you start another command."),
])
def test_a_wrapper(monkeypatch, tmp_path, name, answer, unwritten, what, state):
    run = _run(monkeypatch, tmp_path, state, [answer], {}, None)
    if state == "no write":
        assert run.message == f"{unwritten} {NOTHING}"
        return
    _can_work(run.message)
    assert run.message == _after(state, what, OPTION)


@pytest.mark.parametrize("state", STATES)
def test_a_busy_probe(monkeypatch, tmp_path, state):
    answer = _out(recorded("V10.16", "probe-busy").stdout, 1)
    run = _run(monkeypatch, tmp_path, state, [answer] * 9, {}, None)
    if state == "no write":
        assert run.message == _end(js.SENTENCES[js.Cause.PROBE_BUSY])
        return
    _can_work(run.message)
    assert run.message == _after(state, BUSY, OPTION)


@pytest.mark.parametrize("state", STATES)
def test_a_probe_that_is_not_stable(monkeypatch, tmp_path, state):
    """`open_guard` of a later entry says this before its list."""
    run = Case(monkeypatch, tmp_path, [])
    _start(run, state)
    said = flash_listing.unstable(run.guard)
    if state == "no write":
        assert said == messages.probe_not_stable()
        return
    _can_work(said)
    what = messages.probe_not_stable().replace(", and run the same command again", "")
    data = {"this entry": f"{THIS} {_step(OPTION)}", "unproven": f"{EARLIER} {_step(OPTION)}",
            "verified": THE_REST}[state]
    assert said == f"{what} {data}"


def test_the_list_at_the_start_of_a_later_entry_names_the_first_probe(monkeypatch, tmp_path):
    """No option: the new guard has no serial number yet, and `tan probe dump` must not open another one."""
    run = Case(monkeypatch, tmp_path, [_out("", 1)])
    run.guard.selection = ProbeSelection(None, None, "auto", None)
    run.ctx.sessions.serial = "111"
    _start(run, "unproven")
    run.check()
    assert "--out FILE --probe-serial 111`" in run.message


@pytest.mark.parametrize("block, unproven", [
    ({"verification": VERIFICATION_READBACK}, False),
    ({"freshReadback": {"state": "verified"}}, False),
    ({"haltBeforeWrite": {"written": "nothing"}}, False),
    ({"haltBeforeWrite": {"written": "unknown"}}, True),
    ({"verification": "cache-verified"}, True),
])
def test_what_is_left_unproven(monkeypatch, tmp_path, block, unproven):
    run = Case(monkeypatch, tmp_path, [])
    run.ctx.sessions.new_entry({"jlink": block})
    run.ctx.sessions.look("MRAM write", js.Kind.MRAM_WRITE, js.Outcome.OK, None, 0, 1)
    run.ctx.sessions.new_entry()
    assert run.ctx.sessions.earlier_unproven is unproven


def test_no_words_of_a_list_can_keep_run_again():
    """Also for the outcomes that no table row has, for example a J-Link that hangs."""
    texts = [t for c, t in js.SENTENCES.items() if c is not js.Cause.JLINK_MISSING]
    for outcome in js.Outcome:
        if outcome is not js.Outcome.OK:
            for output in ("VTref=3.300V\n", "SEGGER J-Link Commander V9.74\nVTref=3.300V\n"):
                texts.append(js.SessionResult(
                    js.Kind.IDENTIFY, outcome, js.cause_of(outcome), (), None, seen=(read(output),),
                    returncode=1, problem="x", refused=True, limit_s=75, program="JLinkExe").message() or "")
    for text in texts:
        _can_work(listed.without_run_again(text))


def test_a_write_that_did_not_start_changes_nothing(monkeypatch, tmp_path):
    run = Case(monkeypatch, tmp_path, [_out("", 1)])
    _start(run, "unproven", starts=0)
    run.check()
    assert run.message == FAILURES["no output"][3]


def test_a_session_of_the_entry_is_enough_without_a_row(monkeypatch, tmp_path):
    run = Case(monkeypatch, tmp_path, [_out("", 1)])
    run.guard.block["session"] = {}
    run.check()
    assert run.message == f"{LOST} Correct that. {THIS} {_step(OPTION)}"


# ── whole runs ──────────────────────────────────────────────────────────────

BROKEN = flash_cmd._Outcome(success=False, returncode=1)
#: The cause and its hint alone, and that the check did not run.
BOOT = ("`no USB access`. tan has not checked this cause. The probe is on USB. Correct what this line names, "
        "for example close another program that uses the probe, before you start another command. "
        f"{NOT_STARTED}")


@pytest.mark.parametrize("differs", [False, True], ids=["good read-back", "failed read-back"])
def test_the_list_before_the_boot_check(tmp_path, monkeypatch, differs):
    """A read-back follows and says what is true about the data. So the warning about the reset does not."""
    probes = _listing_fails(monkeypatch, 1, NO_LISTING)
    opts = {**NO_HALT_AFTER, "emulators": ["000999000001"],
            **({"fresh_back": {0: b"\xff", 1: b""}} if differs else {})}
    _jlink_fake, out = _whole(tmp_path, monkeypatch, opts, readback=True, **probes)
    block = out[1]["entries"][0]["jlink"]
    assert block["bootProbe"]["reason"].endswith(BOOT), block["bootProbe"]["reason"]
    assert block["freshReadback"]["state"] == ("differs" if differs else "verified")
    assert out[0] == differs
    said = " ".join([*(i.message for i in out[2]), *out[3]])
    for words in ("not proven", "tan probe dump", "Keep the board switched on. Then"):
        assert words not in said, said
    if not differs:
        note = _reset_note(out)
        assert len(note) == 1 and "the boot check did not run: " in note[0] and BOOT in note[0]


def test_the_list_before_the_boot_check_without_a_read_back_after_it(tmp_path, monkeypatch):
    """After a time limit tan starts no other J-Link, so this message says what is true about the data."""
    probes = _listing_fails(monkeypatch, 1, _timed_out(""), times=2)
    opts = {**NO_HALT_AFTER, "emulators": ["000999000001"]}
    _jlink_fake, out = _whole(tmp_path, monkeypatch, opts, readback=True, **probes)
    reason = out[1]["entries"][0]["jlink"]["bootProbe"]["reason"]
    assert reason == f"{SLOW} {THIS} {_step(' --probe-usb-path 3-4.3')}"
    _can_work(" ".join(_reset_note(out)))


def test_flow_d_the_list_before_the_read_back(tmp_path, monkeypatch):
    _lists(monkeypatch, [BROKEN], 5)
    out = _flash(tmp_path, monkeypatch, **_seen())
    # The one probe was chosen without an option. tan knows its serial number, so the command names it.
    assert _jlink(out)["freshReadback"]["reason"] == f"{LOST} Correct that. {THIS} {_step(OPTION)}"
    # A good write has no `written`, and a list does not add one.
    assert out[0] == 0 and "written" not in _jlink(out)["haltBeforeWrite"]


def test_flow_d_a_later_entry(tmp_path, monkeypatch):
    """The first entry was compared with the chip, so nothing says that its data is not proven."""
    _two_slices(monkeypatch)
    _lists(monkeypatch, [BROKEN], 6)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "ok"
    said = _message(out, 1)
    _can_work(said)
    assert "not proven" not in said and said.endswith(f"Correct that. {NOTHING} {THE_REST}"), said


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
    for words in (THIS, EARLIER, "tan probe dump", "the command again."):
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
        assert said.endswith(f"{RUNS_WAIT}, then run the same command again.")
        return
    _can_work(said)
    assert THIS in said and "tan probe dump ADDR LENGTH --out FILE" in said
    assert [i.code for i in out[2] if i.severity == "error"] == ["flash.probe-verify-failed"]
