# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: a command that starts while the probe restarts after a stopped J-Link. tan must wait before
it chooses, or it says that there is no such probe, or takes the only one it sees, which is another board.
No hardware: `fake_probe.Probe` and its clock. `test_jlink_missing_programs` has the real programs."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from tan.commands import (
    doctor_jlink, flash_raw, flash_west, jlink_choice, jlink_detached, jlink_ended, jlink_missing, jlink_notes,
    jlink_running, probe_boot_list, probe_cmd, reset_cmd,
)
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Sessions
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError, probe_set
from tests.commands import jlink_double
from tests.commands import test_flash_ram as ram
from tests.commands import test_flash_raw as raw
from tests.commands.detached_jlink import posix
from tests.commands.fake_probe import SERIAL, Probe
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_probe_selection import _NO_SERIAL_ARGS
from tests.commands.test_jlink_lease import _record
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


def _wrong(other):
    """What is wrong, and the name of the probe that is there."""
    if other.serial == SERIAL:
        return (f"The J-Link probe with serial {SERIAL}, which an earlier command used, is not at USB path {PATH} "
                "any more"), f"the one with this serial at USB path {other.usb_path}"
    return NOT_BACK, _there(other)


def _stop(other, option):
    wrong, there = _wrong(other)
    return (f"{wrong}, and {there} can be on another board. Nothing was written. Connect the first "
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
    bench.passes(181)
    assert bench.choose(reads=True)[0] == OTHER_PATH
    assert capsys.readouterr().err == ("" if ended else said)  # until a write has stopped once


@pytest.mark.parametrize("ended", [True, False])
@pytest.mark.parametrize("named, other, option", [
    ("nothing", OTHER, f"--probe-serial {OTHER_SERIAL}"), ("nothing", TWIN, f"--probe-usb-path {OTHER_PATH}"),
    ("the serial", TWIN, f"--probe-usb-path {OTHER_PATH}"),
    ("the manifest", TWIN, f"--probe-usb-path {OTHER_PATH}")])
def test_a_command_that_writes_does_not_take_another_probe(bench, named, other, option, ended):
    """Not after the wait, and not later without one; until 180 s after the stop, or after the wait when
    nobody saw the end."""
    bench.others = [other]
    start = bench.stopped_and_away(ended=ended) - 3.1
    bench.gone = True
    for n in range(3):
        selection, probes = jlink_missing.chosen(bench.on_usb, **NAMED[named])
        if n == 0 and not ended:
            start = bench.now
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
    jlink_notes._write(jlink_notes.replace(note, since=bench.now - 200))
    first = bench.now
    for after, answer in ((0, "ambiguous"), (90, "ambiguous"), (179, "ambiguous"), (181, OTHER_PATH),
                          (300, OTHER_PATH), (5000, OTHER_PATH)):
        bench.now = first + after
        jlink_notes._write(jlink_notes.replace(jlink_notes._all()[0], at=bench.now, sought=bench.now))
        assert bench.choose()[0] == answer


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
    # Another test can run a stand-in J-Link at the same time.
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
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
    bench.now = note.sought_at + 181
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
    assert bench.choose()[0] == (OTHER_PATH if cleared else "ambiguous")
    assert len(jlink_notes._all()) == (0 if cleared else 1)


@pytest.mark.parametrize("age", [200, 86400, 400 * 86400])
@pytest.mark.parametrize("kind", ["write", "read"])
@pytest.mark.parametrize("reads_first", [True, False])
def test_a_long_session_that_was_killed_stops_one_time_at_any_age(
        tmp_path, monkeypatch, bench, kind, age, reads_first):
    """Nobody knows when it ended. The next command can come at once, or on the next day with another board."""
    if kind == "write":
        since = jlink_missing._created(_record(tmp_path, monkeypatch, jlink_detached.Runs.NO))
        (tmp_path / "session" / "started").touch()
    else:
        jlink_notes.left_early((SERIAL, PATH), ended=False)
        since = jlink_notes._all()[0].since
    bench.others, bench.gone, bench.now = [OTHER], True, since + age
    assert bench.choose(reads=reads_first)[0] == (OTHER_PATH if reads_first else "ambiguous")
    first, (note,) = bench.now, jlink_notes._all()
    assert first - since - age == pytest.approx(16.0, abs=0.3)
    assert note.sought_at == (0 if reads_first else first)
    if reads_first:  # a command that only reads answers nothing for the first write, however much later
        first += 5000
    for after, answer in ((0, "ambiguous"), (90, "ambiguous"), (179, "ambiguous"), (181, OTHER_PATH)):
        bench.now = first + after
        assert bench.choose()[0] == answer and bench.now == first + after  # no second wait
        assert bench.choose(cli_serial=OTHER_SERIAL)[0] == OTHER_PATH  # the way out


def test_an_old_note_without_the_new_time_can_be_read(bench):
    """A tan before this field wrote only `sought`."""
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(ended=False)
    (note,) = jlink_notes._all()
    data = {**note.data(), "since": note.since - 1000, "sought": note.at}
    assert "soughtAt" not in data
    note.path.write_text(json.dumps(data), encoding="ascii")
    now = bench.now
    assert bench.choose()[0] == "ambiguous" and bench.now == now  # that tan stopped no write
    bench.passes(181)
    assert bench.choose()[0] == OTHER_PATH


def test_a_note_whose_end_the_user_told_waits_for_no_write(bench):
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(ended=False)
    assert bench.choose(reads=True)[0] == OTHER_PATH
    jlink_notes._write(jlink_notes.replace(jlink_notes._all()[0], ended=True))
    bench.passes(200)
    assert bench.choose()[0] == OTHER_PATH


def test_the_first_time_stays_when_the_note_moves_on(bench):
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(ended=False)
    (note,) = jlink_notes._all()
    jlink_notes._write(jlink_notes.replace(note, since=bench.now - 1000))
    assert bench.choose()[0] == "ambiguous"
    (note,) = jlink_notes._all()
    bench.passes(300)
    jlink_notes._write(jlink_notes.replace(note, at=bench.now))
    assert bench.choose()[0] == "ambiguous"  # its own wait
    assert jlink_notes._all()[0].sought_at == note.sought_at
    assert bench.choose()[0] == OTHER_PATH


def test_after_jlink_ended_an_old_record_stops_nothing_for_long(tmp_path, monkeypatch, bench):
    """`--jlink-ended` leaves a note of its own, which counts from then on."""
    record = _record(tmp_path, monkeypatch, jlink_detached.Runs.UNKNOWN)
    (tmp_path / "session" / "started").touch()
    bench.now = jlink_missing._created(record) + 86400
    ended = messages.ended_id(record.path.name)
    assert jlink_ended.before((ended,), "identify", None, None, lambda: (0, {}, [], []))[0] == 0
    bench.others, bench.gone = [OTHER], True
    bench.passes(181)
    now = bench.now
    assert bench.choose()[0] == OTHER_PATH and bench.now == now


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
            run = " In place of `tan run`, use `tan flash` with that option." if command == "flash" else ""
            assert said.endswith(_stop(OTHER, f"--probe-serial {OTHER_SERIAL}") + run), said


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
    ctx = SimpleNamespace(enumerate_probes=None, capture=True, sessions=Sessions())
    out = flash_west.run(None, ctx, "app", {"west": {"runner": runner}})
    assert (out.success, out.started, out.probe_refusal) == (False, False, "ambiguous")
    assert out.stderr == (
        f"{NOT_BACK}, and {_there(OTHER)} can be on another board. Nothing was written for this entry. Connect the "
        "first one again and run the command again, or, if the one that is there is right, run it again in 3 minutes.")


@pytest.mark.parametrize("ended", [False, True])
def test_west_without_a_folder_for_the_notes(bench, monkeypatch, ended):
    """Then no time ends the stop of a session without a seen end."""
    bench.others, bench.gone = [OTHER], True
    bench.stopped_and_away(ended=ended)
    monkeypatch.setattr(jlink_notes, "_write", lambda _note: None)
    ctx = SimpleNamespace(enumerate_probes=None, capture=True, sessions=Sessions())
    said = flash_west.run(None, ctx, "app", {"west": {"runner": "jlink"}}).stderr
    assert ("run it again in 3 minutes." in said) is ended
    assert said.endswith(
        f" or make the folder {jlink_notes._store()} writable: tan cannot note this stop there, so it stops "
        "`west` each time.") is not ended


@pytest.mark.parametrize("gone", [False, True])
def test_an_unknown_runner_of_west_starts_after_the_restart_of_the_probe(bench, monkeypatch, gone):
    bench.stopped_and_away()
    bench.gone, started = gone, []
    monkeypatch.setattr(flash_west, "_detached", lambda *_a: started.append(bench.now))
    ctx = SimpleNamespace(enumerate_probes=None, capture=True, sessions=Sessions())
    flash_west.run(None, ctx, "app", {"west": {"runner": None}})
    assert len(started) == 1 and started[0] - bench.stops[0] > 10.0
