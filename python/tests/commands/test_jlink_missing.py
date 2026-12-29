# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: a command that starts while the probe restarts after a stopped J-Link. tan must wait before
it chooses, or it says that there is no such probe, or takes the only one it sees, which is another board.
No hardware: `fake_probe.Probe` and its clock, and at the end real programs with stand-ins for J-Link."""
from __future__ import annotations

import json
import os
import signal
import time
from types import SimpleNamespace

import pytest

from tan.commands import (
    doctor_jlink, flash_raw, flash_west, jlink_choice, jlink_detached, jlink_ended, jlink_missing, jlink_notes,
    jlink_running, probe_boot_list, probe_cmd, reset_cmd,
)
from tan.commands import jlink_runner as jr
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, probe_set
from tests.commands import jlink_double
from tests.commands import test_flash_ram as ram
from tests.commands import test_flash_raw as raw
from tests.commands.detached_jlink import WAIT_S, posix, until
from tests.commands.fake_probe import SERIAL, Probe
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_detached import Flash
from tests.commands.test_flash_probe_selection import _NO_SERIAL_ARGS
from tests.commands.test_jlink_lease import _record
from tests.commands.test_other_commands_random import _command
from tests.commands.test_probe_boot_list import REGION

PATH, OTHER_PATH, OTHER_SERIAL = "3-4.3", "3-4.1", "000999000002"
OTHER, TWIN = JLinkProbe(OTHER_PATH, OTHER_SERIAL), JLinkProbe(OTHER_PATH, SERIAL)


class Bench(Probe):
    """The probe that restarts, and perhaps another one that never leaves."""

    def __init__(self, monkeypatch, **kw) -> None:
        self.others: list[JLinkProbe] = []
        self.gone = self.unreadable = False
        super().__init__(monkeypatch, **kw)
        monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)

    def on_usb(self):
        mine = super().on_usb()
        if self.unreadable and not mine:
            raise ProbeEnumerationError(f"{PATH}: idVendor is unreadable")
        return [*self.others, *([] if self.gone else mine)]

    def stopped_and_away(self, names=(SERIAL, PATH), **note) -> float:
        """tan stopped its J-Link 3.1 s ago. The time now."""
        self.stopped()
        jlink_notes.left_early(names, **{"broken": True, **note})
        self.passes(3.1)
        return self.now

    def choose(self, reads=False, **named):
        selection, probes = jlink_missing.chosen(self.on_usb, reads=reads, **named)
        return selection.refusal_code or selection.usb_path, probes


@pytest.fixture
def bench(monkeypatch):
    return Bench(monkeypatch)


# ── the choice ──────────────────────────────────────────────────────────────

NAMED = {"nothing": {}, "the serial": {"cli_serial": SERIAL}, "the path": {"cli_usb_path": PATH},
         "the manifest": {"manifest_serial": SERIAL}}


@pytest.mark.parametrize("named, other, wanted", [
    ("nothing", None, PATH), ("the serial", None, PATH), ("the path", None, PATH),
    ("the manifest", None, PATH),
    ("nothing", OTHER, "ambiguous"), ("the serial", OTHER, PATH), ("the path", OTHER, PATH),
    ("the manifest", OTHER, PATH),
    ("nothing", TWIN, "ambiguous"), ("the serial", TWIN, "ambiguous"), ("the path", TWIN, PATH),
    ("the manifest", TWIN, "ambiguous")])
def test_the_choice_waits_for_the_probe_that_restarts(bench, capsys, named, other, wanted):
    bench.others = [other] if other else []
    now = bench.stopped_and_away()
    assert bench.choose(**NAMED[named])[0] == wanted
    assert 0.9 < bench.now - now < 2.0  # it is back after 4.2 s
    said = capsys.readouterr().err
    assert said == (f"The J-Link probe at USB path {PATH} with serial {SERIAL} is not on USB now. An earlier "
                    "J-Link was stopped or crashed, so the probe can be restarting. tan waits up to 13 s until "
                    "it is back.\n")


@pytest.mark.parametrize("named, other, wrong", [
    ("nothing", None, None), ("the serial", None, "not-found"), ("the path", None, "not-found"),
    ("nothing", OTHER, OTHER_PATH), ("the serial", TWIN, OTHER_PATH), ("the manifest", TWIN, OTHER_PATH)])
def test_without_the_wait_the_choice_is_wrong(bench, monkeypatch, named, other, wrong):
    """So the test above can fail. The last three take another board."""
    monkeypatch.setattr(jlink_missing, "_missing", lambda *_a: [])
    bench.others = [other] if other else []
    bench.stopped_and_away()
    assert bench.choose(reads=True, **NAMED[named])[0] == wrong


@pytest.mark.parametrize("named", [{"cli_serial": OTHER_SERIAL}, {"cli_usb_path": OTHER_PATH}])
def test_a_named_probe_that_is_there_waits_for_no_other_one(bench, capsys, named):
    bench.others = [OTHER]
    now = bench.stopped_and_away()
    assert bench.choose(**named)[0] == OTHER_PATH
    assert bench.now == now and capsys.readouterr().err == ""


@pytest.mark.parametrize("named", [{"cli_serial": "000999000003"}, {"cli_usb_path": "3-9"}])
def test_a_named_probe_that_nobody_used_gets_its_answer_at_once(bench, capsys, named):
    now = bench.stopped_and_away()
    assert bench.choose(**named)[0] == "not-found"
    assert bench.now == now and capsys.readouterr().err == ""


@pytest.mark.parametrize("named", NAMED)
@pytest.mark.parametrize("note", ["none", "old"])
def test_without_a_fresh_note_nothing_waits(bench, capsys, named, note):
    bench.others, bench.gone = [OTHER], True
    if note == "old":
        bench.stopped_and_away()
        bench.passes(178.0)
    now = bench.now
    assert bench.choose(**NAMED[named])[0] == (OTHER_PATH if named == "nothing" else "not-found")
    assert bench.now == now and capsys.readouterr().err == ""


NOT_BACK = (f"The J-Link probe at USB path {PATH} with serial {SERIAL}, which an earlier command used, has not "
            "come back to USB")


def _there(other):
    return f"the one at USB path {other.usb_path} with serial {other.serial}"


def _stop(other, option):
    return (f"{NOT_BACK}, and {_there(other)} can be on another board. Nothing was written. Connect the first "
            f"one again and run the command again, or choose the one that is there with {option}.")


@pytest.mark.parametrize("ended", [True, False])
def test_a_command_that_reads_says_that_it_takes_another_probe(bench, capsys, ended):
    """It waits only once; `ended`: without it, no age ends the wait."""
    bench.others = [OTHER]
    now = bench.stopped_and_away(ended=ended)
    bench.gone = True
    assert bench.choose(reads=True)[0] == OTHER_PATH
    assert bench.now - now == pytest.approx(13.0 if ended else 16.0, abs=0.3)
    said = f"{NOT_BACK}, so tan takes {_there(OTHER)}. It can be on another board.\n"
    assert capsys.readouterr().err.endswith(said)
    now = bench.now
    assert bench.choose(reads=True)[0] == OTHER_PATH and capsys.readouterr().err == said
    assert bench.choose(reads=True, **NAMED["the serial"])[0] == "not-found"
    assert bench.now == now and len(list(jlink_notes._store().glob("*.json"))) == 1
    bench.passes(180)
    assert bench.choose(reads=True)[0] == OTHER_PATH and capsys.readouterr().err == ""


@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("named, other, option", [
    ("nothing", OTHER, f"--probe-serial {OTHER_SERIAL}"), ("nothing", TWIN, f"--probe-usb-path {OTHER_PATH}"),
    ("the serial", TWIN, f"--probe-usb-path {OTHER_PATH}"),
    ("the manifest", TWIN, f"--probe-usb-path {OTHER_PATH}")])
def test_a_command_that_writes_does_not_take_another_probe(bench, named, other, option, ended):
    """Not after the wait, and not later without one; until the last use is 180 s ago."""
    bench.others = [other]
    start = bench.stopped_and_away(ended=ended) - 3.1
    bench.gone = True
    for _ in range(3):
        selection, probes = jlink_missing.chosen(bench.on_usb, **NAMED[named])
        assert selection.refusal_code == "ambiguous"
        assert jlink_choice.selection_words(selection, probe_set(probes)) == _stop(other, option)
        bench.passes(5)
    now = bench.now
    bench.choose(**NAMED[named])
    assert bench.now == now  # no second wait
    bench.passes(start + 179 - bench.now)
    assert bench.choose(**NAMED[named])[0] == "ambiguous"
    bench.passes(2)
    assert bench.choose(**NAMED[named])[0] == OTHER_PATH


@pytest.mark.parametrize("named", [
    {"cli_serial": OTHER_SERIAL}, {"cli_usb_path": OTHER_PATH}, {"manifest_serial": OTHER_SERIAL}])
def test_a_named_probe_needs_no_other_one(bench, named):
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away()
    assert bench.choose(**named)[0] == OTHER_PATH


def test_the_same_probe_stops_nothing(bench):
    bench.stopped_and_away()
    bench.passes(5)
    assert bench.choose()[0] == PATH


def test_a_note_without_a_name_stops_nothing(bench):
    """It names no probe that could be missing."""
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(names=(None, None))
    assert bench.choose()[0] == OTHER_PATH


def test_a_time_that_moves_on_does_not_stop_for_ever(bench):
    """`still_run` writes a new `at` as long as a program of that session runs."""
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(ended=False)
    (note,) = jlink_notes._all()
    jlink_notes._write(jlink_notes.replace(note, at=bench.now, since=bench.now - 200, sought=bench.now))
    assert bench.choose()[0] == OTHER_PATH


def test_a_new_stop_after_a_wait_in_vain_counts_again(bench):
    bench.stopped_and_away(ended=False)
    bench.gone = True
    bench.choose()
    (note,) = jlink_notes._all()
    jlink_notes._write(jlink_notes.replace(note, at=bench.now))
    now = bench.now
    bench.choose()
    assert bench.now > now


@pytest.mark.parametrize("change", ["removed", "a new stop", "its end", "nothing"])
def test_what_another_command_did_with_the_note_during_the_wait_stays(bench, monkeypatch, change):
    bench.stopped_and_away(ended=False)
    bench.gone, (note,) = True, jlink_notes._all()
    changed = {"a new stop": {"at": note.at + 5}, "its end": {"ended": True}, "nothing": {}}
    passes, wanted = bench.passes, []

    def other_command(seconds):
        passes(seconds)
        if not wanted:
            wanted.append(changed.get(change))
            if wanted[0] is None:
                note.path.unlink()
            else:
                jlink_notes._write(jlink_notes.replace(note, **wanted[0]))

    monkeypatch.setattr(jr, "_sleep", other_command)
    bench.choose(**NAMED["the serial"])
    after = [jlink_notes.replace(note, **wanted[0])] if wanted[0] is not None else []
    if change == "nothing":
        after = [jlink_notes.replace(note, sought=note.at)]
    assert jlink_notes._all() == after


@pytest.mark.parametrize("last_path, wanted", [(PATH, "ambiguous"), (None, OTHER_PATH)])
def test_a_note_without_a_path_is_not_about_the_twin(bench, last_path, wanted):
    """`flash_old_records` and `jlink_ended` give no path, because the probe can have another one now."""
    bench.others = [TWIN]
    bench.stopped()
    jlink_notes.left_early((SERIAL, None), last_path=last_path)
    bench.passes(3.1)
    assert bench.choose(**NAMED["the serial"])[0] == wanted


def test_a_command_on_the_twin_keeps_that_note(bench):
    bench.others, bench.gone = [TWIN], True
    bench.stopped()
    jlink_notes.left_early((SERIAL, None), last_path=PATH)
    bench.passes(30)
    for path, left in ((OTHER_PATH, 1), (PATH, 0)):
        selection = SimpleNamespace(serial=SERIAL, usb_path=path)
        bench.gone = path != PATH
        assert jlink_notes.rest(SimpleNamespace(
            serial_seen=None, selection=selection, enumerate_probes=bench.on_usb,
            snapshot=probe_set(bench.on_usb())))
        assert len(jlink_notes._all()) == left


def test_the_answer_about_a_write_gives_its_note_the_last_path(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, jlink_detached.Runs.UNKNOWN)
    (tmp_path / "session" / "started").touch()
    ended = messages.ended_id(record.path.name)
    assert jlink_ended.before((ended,), "identify", None, None, lambda: (0, {}, [], []))[0] == 0
    assert [(n.usb_path, n.last_path) for n in jlink_notes._all()] == [("", record.usb_path)]


@pytest.fixture
def killed_write(tmp_path, monkeypatch, bench):
    """`(run, record)`: a write 20 s ago whose tan and J-Link were killed. It left no note."""
    record = _record(tmp_path, monkeypatch, jlink_detached.Runs.NO)
    (tmp_path / "session" / "started").touch()
    bench.others, bench.gone = [OTHER], True
    bench.now = jlink_missing._created(record) + 20
    assert jlink_notes._all() == []
    return record


def test_the_record_of_a_killed_write_is_as_good_as_a_note(bench, killed_write):
    for waits in (16.0, 0.0):
        now = bench.now
        selection, _probes = jlink_missing.chosen(bench.on_usb)
        assert selection.missing == (killed_write.probe_serial, killed_write.usb_path)
        assert bench.now - now == pytest.approx(waits, abs=0.3)
    (note,) = jlink_notes._all()
    assert note.sought == note.at == note.since == jlink_missing._created(killed_write)
    bench.now = note.since + 181
    assert bench.choose()[0] == OTHER_PATH


@pytest.mark.parametrize("how", ["the write has ended", "nothing runs", "ended well", "never started"])
def test_a_record_without_a_killed_write_stops_nothing(bench, killed_write, monkeypatch, how):
    if how == "the write has ended":
        backup.set_session(killed_write, None)
    elif how == "nothing runs":
        backup.set_jlink_may_run(killed_write, False)
    elif how == "ended well":
        monkeypatch.setattr(jlink_detached, "ended_well", lambda _folder: True)
    else:
        os.unlink(os.path.join(killed_write.session, "started"))
    now = bench.now
    assert bench.choose()[0] == OTHER_PATH and bench.now == now


@pytest.mark.parametrize("cleared", [True, False])
def test_a_record_that_was_cleared_during_the_wait_makes_no_note(bench, killed_write, monkeypatch, cleared):
    passes = bench.passes

    def other_command(seconds):
        passes(seconds)
        if cleared and backup.read_store(killed_write.path.parent)[0][0].jlink_may_run:
            backup.set_jlink_may_run(killed_write, False)

    monkeypatch.setattr(jr, "_sleep", other_command)
    bench.choose(**NAMED["nothing"])
    assert len(jlink_notes._all()) == (0 if cleared else 1)


def test_a_store_that_cannot_be_read_stops_nothing(bench, monkeypatch):
    def broken(_store):
        raise backup.StoreError("x")

    monkeypatch.setattr(backup, "read_store", broken)
    bench.others, bench.gone = [OTHER], True
    assert bench.choose()[0] == OTHER_PATH


def test_a_note_without_a_name_can_be_about_any_probe(bench, capsys):
    """`west` chose between two boards, and tan cannot know which one it took."""
    bench.others = [OTHER]
    bench.stopped_and_away(names=(None, None), broken=False)
    assert bench.choose()[0] == "ambiguous"
    assert capsys.readouterr().err.startswith(
        "Perhaps a J-Link probe is not on USB now. tan did not see how an earlier J-Link ended, so ")


def test_a_list_that_cannot_be_read_while_the_probe_leaves(bench):
    bench.stopped_and_away()
    bench.unreadable = True
    assert bench.choose()[0] == PATH


def test_a_system_without_a_usb_list_waits_only_later(bench):
    """There `rest` waits before J-Link lists the probes, and no choice was made yet."""
    now = bench.stopped_and_away()
    selection, probes = jlink_missing.chosen(lambda: None)
    assert (selection.usb_path, selection.visible, probes) == (None, None, None) and bench.now == now


@pytest.mark.parametrize("back", [2.0, -2.0, -3600.0])
def test_a_clock_that_was_changed_never_makes_it_wait_longer(bench, back):
    bench.others = [OTHER]
    bench.stopped_and_away()
    bench.gone = True
    bench.now, now = bench.now - 3.1 + back, bench.now - 3.1 + back
    bench.choose()
    assert bench.now - now <= jlink_missing.WAIT_S


# ── every command ───────────────────────────────────────────────────────────


def _errors(issues):
    return [(i.code, i.message) for i in issues if i.severity == "error"]


def _probe(*args, build="build", core=None, **kw):
    def run(host, _monkeypatch, serial):
        return _errors(probe_cmd._run(
            *args, core, str(host / build), serial, None, None, str(host), **kw)[2])
    return run


def _doctor(host, _monkeypatch, serial):
    status, said, _fix = doctor_jlink.connection_verdict(
        doctor_jlink.Commander(str(host / "tools" / "JLinkExe")), str(host), serial)
    return [("flash.probe-ambiguous" if said.startswith("Several J-Link probes are") else status, said)]


def _raw(host, monkeypatch, serial):
    _blobs, paths = raw._setup(host, monkeypatch)
    monkeypatch.setattr(flash_raw, "_reservation_refusal", lambda _place, exe, _usb: (None, exe))
    return _errors(raw._run(
        host, raw._specs(paths), enumerate_probes=None, probe_usb_path=None, probe_serial=serial)[2])


def _flow_d(host, monkeypatch, serial):
    return _errors(_flow_d_run(
        host / "flow", monkeypatch, flash_args=_NO_SERIAL_ARGS, probe_kwargs={"probe_serial": serial})[2])


COMMANDS = {
    "identify": _probe("identify", None, None), "read": _probe("read", "0x0", "4"),
    "dump": _probe("dump", "0x0", "16", out="x.bin"), "boot-list": _probe("boot-list", None, None),
    "regs": _probe("regs", None, None, build="none", core="m55_he"),
    "reset": lambda host, _m, serial: _errors(reset_cmd._run(100, serial, None, None, str(host))[2]),
    "flash --ram": lambda host, _m, serial: _errors(ram._run(host, probe_serial=serial)[2]),
    "doctor": _doctor, "flash --raw": _raw, "flash": _flow_d}


@pytest.fixture
def host(tmp_path, monkeypatch, bench):
    ram._setup(tmp_path, monkeypatch)
    (tmp_path / "flow").mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv(reset_cmd.PLACE_ENV, raising=False)
    monkeypatch.setattr(probe_boot_list, "_region", lambda _run: REGION)
    monkeypatch.setattr(jr, "_sleep", bench.passes)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def nothing_starts(monkeypatch):
    seen = []

    def spawn(*a, **_k):
        seen.append(a)
        raise AssertionError("J-Link was started")

    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    return seen


@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_takes_the_other_board(host, monkeypatch, bench, nothing_starts, command):
    """Two boards, no option, and the first one restarts: the same refusal as at any other time."""
    bench.others = [OTHER]
    bench.stopped_and_away()
    ((code, said),) = COMMANDS[command](host, monkeypatch, None)
    assert code == "flash.probe-ambiguous" and nothing_starts == [], said
    assert f"{OTHER_PATH} (serial 999000002), {PATH} (serial 999000001)" in said


READS = {"identify", "read", "dump", "boot-list", "regs", "doctor"}


@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_only_a_command_that_reads_goes_on_with_another_probe(host, monkeypatch, bench, capsys, command):
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away()

    class Started(BaseException):
        pass

    def spawn(*_a, **_k):
        raise Started

    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    if command in READS:
        with pytest.raises(Started):
            COMMANDS[command](host, monkeypatch, None)
        assert f"{NOT_BACK}, so tan takes {_there(OTHER)}" in capsys.readouterr().err
    else:
        for _ in range(2):
            ((code, said),) = COMMANDS[command](host, monkeypatch, None)
            assert code == "flash.probe-ambiguous"
            assert said.endswith(_stop(OTHER, f"--probe-serial {OTHER_SERIAL}")), said


@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_calls_a_probe_missing_that_restarts(host, monkeypatch, bench, command):
    """It goes on to its first J-Link, which is all that this test needs."""
    bench.stopped_and_away()

    class Started(BaseException):
        pass

    def spawn(*_a, **_k):
        assert bench.now - bench.stops[0] > 10.0  # and not earlier than before (`jlink_notes.rest`)
        raise Started

    monkeypatch.setattr(jr, "spawn", spawn)
    jlink_double.put(monkeypatch, spawn)
    with pytest.raises(Started):
        print(COMMANDS[command](host, monkeypatch, SERIAL))


@pytest.mark.parametrize("others, seen", [([], 1), ([OTHER], 2)])
def test_west_does_not_take_the_other_board_either(bench, others, seen):
    bench.others = others
    bench.stopped_and_away()
    guard, probes = flash_west._guard(SimpleNamespace(enumerate_probes=None), "app")
    assert probes == seen and guard.selection.usb_path == (None if others else PATH)


@pytest.mark.parametrize("runner", ["jlink", None])
def test_west_does_not_start_with_the_other_board_alone(bench, monkeypatch, runner):
    """It takes no option from tan, so the way out is another one."""
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away()
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: pytest.fail("west was started"))
    ctx = SimpleNamespace(enumerate_probes=None, capture=True)
    out = flash_west.run(None, ctx, "app", {"west": {"runner": runner}})
    assert (out.success, out.started, out.probe_refusal) == (False, False, "ambiguous")
    assert out.stderr == (
        f"{NOT_BACK}, and {_there(OTHER)} can be on another board. Nothing was written. Connect the first one "
        "again and run the command again, or, if the one that is there is right, run it again in 3 minutes.")


@pytest.mark.parametrize("gone", [False, True])
def test_an_unknown_runner_of_west_starts_after_the_restart_of_the_probe(bench, monkeypatch, gone):
    bench.stopped_and_away()
    bench.gone, started = gone, []
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: started.append(bench.now))
    ctx = SimpleNamespace(enumerate_probes=None, capture=True)
    flash_west.run(None, ctx, "app", {"west": {"runner": None}})
    assert len(started) == 1 and started[0] - bench.stops[0] > 10.0


# ── the real command ────────────────────────────────────────────────────────


@pytest.fixture
def stopped(tmp_path):
    """`probe identify` whose J-Link was stopped with Ctrl-C, and its probe leaves at the next look."""
    flash = Flash(tmp_path)
    for name in ("usb", "no-serial", "go"):
        (tmp_path / name).touch()
    flash.env["TAN_TEST_ARGS"] = f"--probe-usb-path {PATH}"
    first = _command(flash, "probe", "first", 60)
    until(lambda: "identify" in flash.kinds() or first.poll() is not None, "the first J-Link")
    first.send_signal(signal.SIGINT)
    out = first.communicate(timeout=WAIT_S)
    assert flash.lines("stops") and first.returncode, out
    flash.env["TAN_TEST_ARGS"] = ""
    (tmp_path / "leaves-now").write_text("0.6")
    return flash


def _children(pid: int) -> list[int]:
    """Of a program on Linux, the last ones first."""
    try:
        with open(f"/proc/{pid}/task/{pid}/children", encoding="ascii") as fh:
            found = [int(n) for n in fh.read().split()]
    except OSError:
        return []
    return [n for child in found for n in (*_children(child), child)]


def _next(flash, what: str, name: str = "next"):
    proc = _command(flash, what, name, 0)
    out, err = proc.communicate(timeout=WAIT_S)
    envelope = json.loads(out)
    codes = [i["code"] for i in envelope["issues"] if i["severity"] == "error"]
    opened = {line.split()[1] for line in flash.lines("opened") if line.startswith(f"{name} ")}
    return proc.returncode, codes, opened, err.decode()


@posix
@pytest.mark.parametrize("what", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_with_two_boards_the_other_one_is_never_opened(stopped, what, other):
    (stopped.folder / "other").write_text(f"{other.usb_path} {other.serial}")
    if other is TWIN:
        stopped.env["TAN_TEST_ARGS"] = f"--probe-serial {SERIAL}"
    code, codes, opened, err = _next(stopped, what)
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()), err
    assert (stopped.folder / "back").exists() and "is not on USB now" in err
    assert not [line for line in stopped.lines("lists") if line == "next"]


@posix
@pytest.mark.parametrize("what", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("option", ["", f"--probe-serial {SERIAL}", f"--probe-usb-path {PATH}"])
def test_the_next_command_gets_its_result(stopped, what, option):
    if option:
        (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    stopped.env["TAN_TEST_ARGS"] = option
    code, codes, opened, err = _next(stopped, what)
    assert (code, codes) == (0, []) and opened == {SERIAL.lstrip("0")}, err
    assert (stopped.folder / "back").exists() and "is not on USB now" in err
    assert not [line for line in stopped.lines("gap") if line.startswith("next")]


@posix
def test_where_tan_cannot_see_usb_the_list_comes_after_the_wait(stopped):
    """As on Windows and macOS: the list of J-Link would show only the other board in that moment."""
    (stopped.folder / "unlisted").touch()
    (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    code, codes, opened, err = _next(stopped, "probe")
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()), err
    assert stopped.lines("lists")[-1] == "next" and not [
        line for line in stopped.lines("gap") if line.startswith("next")]


@posix
@pytest.mark.parametrize("first", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_no_command_writes_to_the_other_board_when_the_first_one_stays_away(stopped, first, other):
    """The first command, and a write after it, which has nothing to wait for."""
    (stopped.folder / "leaves-now").write_text("1e6")
    (stopped.folder / "other").write_text(f"{other.usb_path} {other.serial}")
    if other is TWIN:
        stopped.env["TAN_TEST_ARGS"] = f"--probe-serial {SERIAL}"
    refused = (1, ["flash.probe-ambiguous"], set())
    code, codes, opened, err = _next(stopped, first)
    if first == "probe":
        assert (code, codes, opened) == (0, [], {other.serial.lstrip("0")})
        assert f"so tan takes {_there(other)}" in err
    else:
        assert (code, codes, opened) == refused, err
    for what in ("write", "reset", "raw"):
        code, codes, opened, err = _next(stopped, what, f"{what}-2")
        assert (code, codes, opened) == refused and "tan waits" not in err, err
    # The way out in the message.
    stopped.env["TAN_TEST_ARGS"] = (
        f"--probe-usb-path {OTHER_PATH}" if other is TWIN else f"--probe-serial {OTHER_SERIAL}")
    assert _next(stopped, "write", "chosen")[:3] == (0, [], {other.serial.lstrip("0")})


@posix
@pytest.mark.parametrize("before", ["probe", "reset", "raw", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_another_board_after_a_good_command_is_flashed_at_once(tmp_path, before, other):
    """The usual exchange of two boards. A clean end leaves no note."""
    flash = Flash(tmp_path)
    for name in ("usb", "no-serial", "go"):
        (tmp_path / name).touch()
    assert _next(flash, before, "before")[:3] == (0, [], {SERIAL.lstrip("0")})
    assert list(tmp_path.rglob("jlink-notes/*.json")) == []
    (tmp_path / "usb").unlink()
    (tmp_path / "back").write_text(str(time.time() + 1e6))  # nor in the list of J-Link
    (tmp_path / "other").write_text(f"{other.usb_path} {other.serial}")
    code, codes, opened, err = _next(flash, "write")
    assert (code, codes, opened) == (0, [], {other.serial.lstrip("0")}), err
    assert "tan waits" not in err and "has not come back" not in err


@posix
@pytest.mark.parametrize("back", [True, False])
@pytest.mark.parametrize("first", ["probe", "write"])
@pytest.mark.parametrize("other", [OTHER, TWIN], ids=["another serial", "the same serial"])
def test_after_a_killed_write_no_command_writes_to_the_other_board(tmp_path, other, first, back):
    """tan and its J-Link are killed in the middle, as by `kill -9` or the memory killer of Linux."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    flash.start(start_new_session=True).half()
    program = json.loads(next(flash.state.glob("tan/jlink-sessions/*/process.json")).read_text())
    pids = [flash.tan.pid, *_children(program["pid"]), program["pid"]]
    for pid in pids:
        os.kill(pid, signal.SIGKILL)
    flash.tan.wait(timeout=WAIT_S)
    assert list(flash.state.rglob("jlink-notes/*.json")) == []
    (tmp_path / "stops").write_text(str(time.time()))  # the killed J-Link cannot log it
    for name in ("no-serial", "go"):
        (tmp_path / name).touch()
    (tmp_path / "leaves-now").write_text("0.6" if back else "1e6")
    (tmp_path / "other").write_text(f"{other.usb_path} {other.serial}")
    option = f"--probe-serial {SERIAL}" if other is TWIN else ""
    flash.env["TAN_TEST_ARGS"] = option
    refused = (1, ["flash.probe-ambiguous"], set())
    # A record with the serial number of this probe, and no proof of the end: a rule of `jlink_lease`.
    reads = (1, ["flash.jlink-still-running"], set()) if other is TWIN else (0, [], {"999000002"})
    code, codes, opened, err = _next(flash, first)
    assert (code, codes, opened) == (refused if back or first == "write" else reads), err
    assert f"The J-Link probe at USB path {PATH} with serial" in err and "is not on USB now" in err
    code, codes, opened, err = _next(flash, "write", "second")
    assert (code, codes, opened) == refused, err


@posix
def test_a_dry_run_gives_the_same_answer(stopped):
    (stopped.folder / "leaves-now").write_text("1e6")
    (stopped.folder / "other").write_text(f"{OTHER_PATH} {OTHER_SERIAL}")
    stopped.env["TAN_TEST_ARGS"] = "--dry-run"
    code, codes, opened, err = _next(stopped, "write")
    assert (code, codes, opened) == (1, ["flash.probe-ambiguous"], set()) and "is not on USB now" in err
