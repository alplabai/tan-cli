# SPDX-License-Identifier: Apache-2.0
"""A board boot list test (tan-cli#1712) that cannot go on as planned: a full disk, a closed
terminal, Ctrl-C, a changed project, a failed reset. The simulated bench is that of
`test_board_boot_list_test.py`."""
from __future__ import annotations

import errno
import json
import shlex
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    BY_PROBE, REGION, SPOT, _area, _compare, _no_visible_jlinks, _own_flash_backup_store, _real,
    _write_session_of_a_test_double, bench, ble, blj, blt, brt, pytestmark)

NOT_BACK, NO_SPACE = "THE OLD CONTENT IS NOT BACK.", OSError(errno.ENOSPC, "No space left")


def _given(bench, group):
    return _real(bench, group) if group in blt.REAL else _area(group)


# ── what the user must know is always said ──────────────────────────────────


def _full_disk(monkeypatch, when):
    real = brt.Test._replace

    def replace(test, name, text):
        if when(name):
            raise NO_SPACE
        real(test, name, text)

    monkeypatch.setattr(brt.Test, "_replace", replace)


@pytest.mark.parametrize("group", ["B1", "B5"])
def test_a_full_disk_does_not_hide_that_the_old_content_is_not_back(
        bench, monkeypatch, capsys, group):
    _full_disk(monkeypatch, lambda _name: bench.flashes >= 2)
    with pytest.raises(FileNotFoundError):  # there is no summary to read
        bench.run(*_given(bench, group))
    said = capsys.readouterr().out
    assert bench.flashes == 2 and NOT_BACK in said and blt.LEAVE in said
    assert str(bench.tmp / "out" / "before.bin") in said and "--compare" not in said
    assert [NOT_BACK in note["end"] for _path, note in ble.notes()] == [True]


def test_a_full_disk_after_the_way_back_still_gives_the_compare(bench, monkeypatch, capsys):
    _full_disk(monkeypatch, lambda name: name == "summary.md")
    with pytest.raises(FileNotFoundError):
        bench.run(*_area("B4"))
    said = capsys.readouterr().out
    assert NOT_BACK not in said and bench.holds() == bench.content
    monkeypatch.undo()  # also the simulated bench, so only the command is checked here
    assert " --compare " in said


class _Closed:
    encoding = "utf-8"

    def write(self, _text):
        raise OSError(errno.EIO, "Input/output error")

    flush = isatty = lambda self: None


@pytest.mark.parametrize("both", [False, True])
def test_a_closed_terminal_does_not_hide_it(bench, monkeypatch, capsys, both):
    bench.fault = lambda n, e: e.update(ok=False) if n == 2 else None
    monkeypatch.setattr(sys, "stdout", _Closed())
    if both:
        monkeypatch.setattr(sys, "stderr", _Closed())
    assert bench.run(*_area("B4"))[0] == 1
    [(_path, note)] = ble.notes()
    assert NOT_BACK in note["end"] and blt.LEAVE in note["end"]
    assert note["oldContent"] == ble.sha256(bench.content)
    assert both or NOT_BACK in capsys.readouterr().err


def test_a_full_disk_does_not_damage_the_note(bench, monkeypatch):
    write = Path.write_text

    def full(path, text, **kwargs):
        if '"end"' in text and '"oldContent"' in text:
            write(path, text[:9], **kwargs)
            raise NO_SPACE
        return write(path, text, **kwargs)

    monkeypatch.setattr(Path, "write_text", full)
    assert bench.run(*_area("B4"))[0] == 4
    [(_path, note)] = ble.notes()
    assert note["results"] == str(bench.tmp / "out")


# ── more than one Ctrl-C ────────────────────────────────────────────────────


@pytest.mark.parametrize("count", [1, 3, 5])
@pytest.mark.parametrize("group", ["B2", "B5"])
def test_two_stops_do_not_end_the_reads_of_an_open_run(bench, monkeypatch, capsys, group, count):
    """SIGHUP and SIGTERM are two. All writes were good, so the old content must come back."""
    stops, init = [], brt.StopRequests.__init__
    monkeypatch.setattr(
        brt.StopRequests, "__init__", lambda self: (init(self), stops.append(self))[0])
    bench.after = lambda n: n == count and setattr(stops[0], "count", 2)
    code, record, _text = bench.run(*_given(bench, group))
    assert code == 2 and bench.holds() == bench.content
    assert not [r for r in record["runs"] if r["result"] != "ok"]
    assert " --compare " in capsys.readouterr().out


def test_two_stops_end_a_read_when_nothing_was_written(bench, monkeypatch):
    stops, init = [], brt.StopRequests.__init__
    monkeypatch.setattr(
        brt.StopRequests, "__init__", lambda self: (init(self), stops.append(self))[0])
    bench.memory = lambda _n, _data: setattr(stops[0], "count", 2)
    assert bench.run(*_area("B4"))[0] == 2
    assert bench.reads == 1 and bench.flashes == 0


def test_the_time_limit_of_a_read_stays(tmp_path):
    stop = brt.StopRequests()
    stop.count = 5
    for seconds, limit in ((0.4, 30), (30, 0.4)):
        ended = brt.run_program(
            [sys.executable, "-c", f"import time; time.sleep({seconds})"], tmp_path / "o",
            tmp_path / "e", limit, ble.OneStop(stop))
        assert (ended.returncode, ended.timed_out) == ((0, False) if seconds < 1 else (None, True))


# ── previews and projects ───────────────────────────────────────────────────


def test_every_preview_comes_before_the_first_write(bench):
    """A preview that fails later would end the run without the way back."""
    assert bench.run(*_real(bench), *SPOT)[0] == 4
    flashes = ["--dry-run" in c for c in bench.commands if c[0] == "flash"]
    assert flashes == sorted(flashes, reverse=True)


@pytest.mark.parametrize("what", ["zephyr.bin", "system-manifest.yaml"])
@pytest.mark.parametrize("group", ["B1", "B2"])
def test_a_project_built_again_during_the_run_is_not_written(bench, monkeypatch, group, what):
    """The new build can go to other places than those of the way back."""
    flash, after = blt.Test.flash_once, {"B1": 1, "B2": 2}[group]

    def build(test, *args, **kwargs):
        if bench.flashes == after:
            files = [f for project in bench.projects for f in Path(project).rglob(what)]
            assert files
            for path in files:
                path.write_bytes(path.read_bytes() + b"\n")
        return flash(test, *args, **kwargs)

    monkeypatch.setattr(blt.Test, "flash_once", build)
    code, record, text = bench.run(*_real(bench, group))
    assert code == 1 and "a project was changed after its preview" in text
    stages = [r["stage"] for r in record["runs"] if r["kind"] == "flash"]
    assert len([s for s in stages if not s.startswith("way back")]) == after
    assert bench.holds() == bench.content and bench.hp_crashes == 0


def test_a_project_built_again_after_the_area_leaves_the_real_list_alone(bench, monkeypatch):
    way_back = blt.Test.way_back

    def changed(test, sdk):
        way_back(test, sdk)
        for project in bench.projects:
            path = Path(project, "build", "system-manifest.yaml")
            path.write_text(path.read_text() + "\n")

    monkeypatch.setattr(blt.Test, "way_back", changed)
    code, record, _text = bench.run(*_real(bench), *SPOT)
    assert code == 1 and bench.holds() == bench.content
    stages = [r["stage"] for r in record["runs"] if r["kind"] == "flash"]
    assert stages.index("way back") == len(stages) - 1 and stages[-2] == "B5"


def test_a_project_built_again_before_the_first_write_ends_the_run(bench, monkeypatch, capsys):
    plan = blt.Test.plan_way_back

    def changed(test):
        plan(test)
        path = Path(bench.projects[0], "build", "system-manifest.yaml")
        path.write_text(path.read_text() + "\n")

    monkeypatch.setattr(blt.Test, "plan_way_back", changed)
    assert bench.run(*_real(bench, "B1"))[0] == 2 and bench.flashes == 0 and ble.notes() == []
    assert NOT_BACK not in capsys.readouterr().out


def test_a_second_read_of_a_good_list_in_the_way_back_is_a_hidden_retry(bench):
    def again(n, envelope):
        if n == 7:
            envelope["data"]["entries"][0]["jlink"].setdefault("sessionRetries", []).append(
                {"session": "x", "reason": blj.SECOND_READ})

    bench.fault = again
    code, record, text = bench.run(*_area("B4"))
    assert [r["stage"] for r in record["runs"] if r["kind"] == "flash"].index("way back") == 6
    assert code == 1 and "hidden retries: 1, none is allowed" in text


# ── what B5 tests ───────────────────────────────────────────────────────────


def test_each_bad_list_is_refused_by_another_check_of_tan(bench):
    _code, record, _text = bench.run(*_area("B5"))
    reasons = [json.loads(Path(r["output"]).read_text())["data"]["entries"][0]["bootList"]["reason"]
               for r in record["runs"] if r["stage"] == "B5"]
    assert len(set(reasons)) == len(reasons) == 5
    assert reasons[1] == "m55_he: the entry does not lead to a certificate"


def test_another_reason_for_a_bad_list_is_a_failure(bench):
    def other(n, envelope):
        if n == 6:
            envelope["data"]["entries"][0]["bootList"]["reason"] = (
                "the checksum of the list is wrong")

    bench.fault = other
    code, record, text = bench.run(*_area("B5"))
    assert [r["result"] for r in record["runs"] if r["stage"] == "B5"] == ["ok", "failed"]
    assert code == 1 and "tan does not say about the list" in text
    assert bench.holds() == bench.content


# ── the reset after a flash ─────────────────────────────────────────────────


def _failed(envelope):
    envelope.update(ok=False, exitCode=1)
    return 1


def test_a_failed_reset_after_a_good_flash_still_brings_the_old_content_back(bench, capsys):
    bench.reset_fault = _failed
    code, record, text = bench.run(*_real(bench, "B1"))
    assert code == 1 and "tan could not reset the board" in text
    assert bench.holds() == bench.content and " --compare " in capsys.readouterr().out
    assert not [r for r in record["runs"] if r["stage"] == "B1"]


def _after_b2(bench, resets):
    """The first `resets` resets after the last flash of B2 fail."""
    seen = []

    def fault(envelope):
        if bench.flashes >= 5:
            seen.append(1)
            if len(seen) <= resets:
                return _failed(envelope)
        return None

    bench.reset_fault = fault


def test_the_way_back_switches_m55_hp_off_itself_when_the_last_reset_failed(bench):
    _after_b2(bench, 1)
    code, record, text = bench.run(*_real(bench, "B2"))
    assert code == 1 and "tan could not reset the board" in text
    assert [r["stage"] for r in record["runs"] if r["kind"] == "flash"][-3:] == [
        "way back, m55_hp off", "way back", "way back"]
    assert bench.holds() == bench.content and bench.hp_crashes == 0


def _never_off(bench):
    """m55_hp may still run, so its memory must not be written."""
    _after_b2(bench, 2)


def _still_runs(bench):
    bench.reset_fault = lambda e: e["data"].update(connection={"cause": "jlink-not-stopped"})


@pytest.mark.parametrize("group, change", [("B2", _never_off), ("B1", _still_runs)])
def test_no_write_after_a_reset_that_must_not_fail(bench, capsys, group, change):
    change(bench)
    code, record, _text = bench.run(*_real(bench, group))
    assert code == 1 and record["runs"][-1]["kind"] == "reset"
    assert NOT_BACK in capsys.readouterr().out


# ── a good write, and tan could not confirm its own reset ───────────────────


def _unconfirmed(envelope):
    """The result of the first flash of B2 on the board, in what differs from a confirmed reset."""
    block = envelope["data"]["entries"][0]["jlink"]
    block.update(reset="unconfirmed", restarted=False, coreRunning=True, runningProgram="new",
                 resetFailures=["Failed to halt CPU", "Reset: Failed"])
    block["bootProbe"].update(dhcsr="0x01110001", dhcsrEnd="0x01110001", crashed=False)
    envelope["issues"].append({
        "code": blj.RESET_UNCONFIRMED, "severity": "info", "message": "core running, reset not "
        "proven: a read-only DHCSR/PCSR check shows a running core but not a reset"})


def _at_flash(bench, number, *changes):
    bench.fault = lambda n, e: [change(e) for change in changes if n == number] and None


@pytest.mark.parametrize("number", [2, 3])  # after the preparation: the two flashes of both
def test_the_old_content_comes_back_after_a_reset_that_was_not_confirmed(bench, capsys, number):
    _at_flash(bench, number, _unconfirmed)
    code, record, text = bench.run(*_real(bench, "B2"))
    assert code == 1 and "the reset after the flash was not confirmed" in text
    assert f"B2: {number - 1} of 4 runs were done" in text
    after = [r["stage"] for r in record["runs"]][-11:]
    after = after[len(after) - after[::-1].index("B2") :]
    assert after == ["read-back", "way back, m55_hp off", "way back, m55_hp off, reset",
                     "way back", "way back"]  # the script looks itself before it writes
    assert bench.holds() == bench.content and bench.hp_crashes == bench.after_crash == 0
    assert f"| {number + 3} in the real places, 0 in the area |" in text
    said = capsys.readouterr().out
    assert NOT_BACK not in said
    bench.power_cycle()
    code, text = _compare(bench, said)
    assert code == 1 and "The run that this compare has closed" in text and ble.notes() == []


def _only_the_code(envelope):
    envelope["issues"].append({"code": blj.RESET_UNCONFIRMED, "severity": "info", "message": "x"})


def _only_the_word(envelope):
    envelope["data"]["entries"][0]["jlink"]["reset"] = "unconfirmed"


@pytest.mark.parametrize("sign", [_only_the_code, _only_the_word])
def test_one_sign_of_an_unconfirmed_reset_is_enough(bench, capsys, sign):
    _at_flash(bench, 2, sign)
    code, _record, text = bench.run(*_real(bench, "B2"))
    assert code == 1 and "the reset after the flash was not confirmed" in text
    assert NOT_BACK not in capsys.readouterr().out and bench.holds() == bench.content


@pytest.mark.parametrize("sign", [_only_the_code, _only_the_word])
def test_a_reset_that_nobody_wanted_still_stops(bench, capsys, sign):
    """The flash of B1 has `--no-reset`."""
    _at_flash(bench, 2, sign)
    assert bench.run(*_real(bench, "B1"))[0] == 1 and bench.flashes == 2
    assert NOT_BACK in capsys.readouterr().out


def _fresh(state):
    return lambda e: e["data"]["entries"][0]["jlink"]["freshReadback"].update(state=state)


@pytest.mark.parametrize("more", [
    _fresh("differs"), _fresh("not-performed"), lambda e: e.update(ok=False),
    lambda e: e["issues"].append({"code": "flash.program-crashed", "severity": "error"}),
    lambda e: e["issues"].append({"code": "flash.jlink-not-stopped", "severity": "warning"}),
    lambda e: e["data"]["entries"][0]["jlink"]["readback"]["regions"].pop()])
def test_an_unconfirmed_reset_does_not_excuse_another_fault(bench, capsys, more):
    _at_flash(bench, 2, _unconfirmed, more)
    code, record, text = bench.run(*_real(bench, "B2"))
    assert code == 1 and record["runs"][-1]["stage"] == "B2" and bench.flashes == 2
    assert "| 2 in the real places, 0 in the area |" in text
    assert NOT_BACK in capsys.readouterr().out


def test_a_read_that_differs_after_an_unconfirmed_reset_does_not_stop_the_way_back(bench, capsys):
    _at_flash(bench, 2, _unconfirmed)
    bench.memory = lambda _n, data: b"wrong" + data[5:] if bench.flashes == 2 else None
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code == 1 and [r["stage"] for r in record["runs"] if r["kind"] == "flash"][2:] == [
        "way back, m55_hp off", "way back", "way back"]
    assert bench.holds() == bench.content and NOT_BACK not in capsys.readouterr().out


def test_no_write_when_the_reset_after_m55_hp_off_is_not_confirmed_either(bench, capsys):
    _at_flash(bench, 2, _unconfirmed)
    bench.reset_fault = lambda e: _failed(e) if bench.flashes == 3 else None
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code == 1 and record["runs"][-1]["stage"] == "way back, m55_hp off, reset"
    assert NOT_BACK in capsys.readouterr().out


@pytest.mark.parametrize("block, wrote", [
    ({}, False), ({"backup": {}}, True), ({"haltBeforeWrite": {"halted": True}}, True),
    ({"backup": {}, "haltBeforeWrite": {"written": "nothing"}}, False),
    ({"backup": {}, "haltBeforeWrite": {"written": "unknown"}}, True)])
def test_which_failed_flash_may_have_written(block, wrote):
    assert blj.may_have_written({"data": {"entries": [{"id": "x", "jlink": block}]}}) == wrote
    assert blj.may_have_written(None)


# ── M55-HE after a stop of tan ──────────────────────────────────────────────


@pytest.mark.parametrize("group, n", [("B2", 1), ("B4", 2), ("B5", 1)])
def test_a_core_that_stays_halted_after_a_stop_fails(bench, group, n):
    """tan has halted the core before its question, so it must run again when tan has stopped."""
    bench.dhcsr = lambda read: 0x00030003 if read == n else 0x01010001
    code, record, text = bench.run(*_given(bench, group))
    assert code == 1 and "the core was still halted after tan had stopped" in text
    assert f"runs: {n - 1}, halted: 1, not judged: 0 |" in text
    assert record["runs"][-1]["stage"] == "way back" and bench.holds() == bench.content


@pytest.mark.parametrize("word", [0x000B0003, 0x00090001, 0xFFFFFFFF, 0x00010000])
def test_a_core_in_lockup_or_without_an_answer_is_not_judged(bench, word):
    bench.dhcsr = lambda _read: word
    code, _record, text = bench.run(*_area("B4"))
    assert code == 4 and "runs: 0, halted: 0, not judged: 2 |" in text


def test_without_a_program_for_the_core_a_halted_one_is_not_judged(bench, monkeypatch):
    real = ble.table_of

    def table(whole, region):
        found = real(whole, region)
        return replace(found, entries=tuple(e for e in found.entries if e.core != "M55_HE"))

    monkeypatch.setattr(ble, "table_of", table)
    bench.dhcsr = lambda _read: 0x00030003
    code, _record, text = bench.run(*_area("B4"))
    assert code == 4 and "runs: 0, halted: 0, not judged: 2 |" in text


def test_a_core_that_cannot_be_read_ends_the_run(bench, capsys, monkeypatch):
    """As every read that fails: J-Link can have reset the board to connect."""
    monkeypatch.setattr(blt, "judge_core", lambda *_a: (brt.FAILED, "not read", {}))
    code, record, text = bench.run(*_area("B4"))
    assert code != 4 and record["runs"][-1]["stage"] == "B4, core"
    assert "| Reads of the memory that failed | 1 |" in text
    assert "the state of the core could not be read" in text
    assert NOT_BACK in capsys.readouterr().out


@pytest.mark.parametrize("result, back", [
    ("FAILED", True), ("TIMEOUT", False), ("CHANGED", False), ("STOPPED", False)])
def test_with_the_real_list_a_core_that_cannot_be_read_lets_the_old_content_back(
        bench, capsys, monkeypatch, result, back):
    result = getattr(brt, result)
    monkeypatch.setattr(blt, "judge_core", lambda *_a: (result, "not read", {}))
    code, record, text = bench.run(*_real(bench, "B2"))
    assert code == (1 if back or result != brt.STOPPED else 2)
    assert "the state of the core could not be read" in text
    assert "| Reads of the memory that failed | 1 |" in text
    assert (NOT_BACK in capsys.readouterr().out) != back
    assert (bench.holds() == bench.content) == back and bench.hp_crashes == 0
    assert record["runs"][-1]["stage"] == ("way back" if back else "B2, core")


def test_with_the_real_list_a_j_link_that_still_runs_after_the_core_read_stops(
        bench, capsys, monkeypatch):
    read = blt.Test.tan_run

    def tan_run(test, stage, *args, **kwargs):
        run = read(test, stage, *args, **kwargs)
        if stage == "B2, core":
            run["result"], test.hands_off = brt.FAILED, True
        return run

    monkeypatch.setattr(blt.Test, "tan_run", tan_run)
    assert bench.run(*_real(bench, "B2"))[0] == 1
    assert NOT_BACK in capsys.readouterr().out


def test_what_a_read_of_the_core_must_say():
    def say(word="0x01010001", **more):
        read = {"address": "0xE000EDF0", "data": [word], **more}
        return {"command": "probe", "ok": True, "issues": [], "data": {
            "verb": "read", "read": read, "attached": {"dpidr": "0x4C013477"}, "probe": {}}}

    assert blj.judge_core(0, say())[::2] == (brt.OK, {0xE000EDF0: "0x01010001"})
    reset = {**say(), "issues": [{"code": "probe.connect-under-reset", "severity": "warning"}]}
    for code, envelope in ((1, say()), (0, say(address="0xE000EDF4")), (0, say(data=[])),
                           (0, say("word")), (0, {**say(), "ok": False}), (0, reset), (0, None)):
        assert blj.judge_core(code, envelope)[0] == brt.FAILED


# ── the way back by hand ────────────────────────────────────────────────────


#: The flash that starts B2: 1-17 are in the area, 18-20 in B3 and B1, 25 and 26 in the way back.
B2_STARTS = 21


@pytest.mark.parametrize("stop", range(1, 27))
def test_the_prepared_flashes_bring_the_old_content_back_by_hand(bench, monkeypatch, stop):
    """The run ends after good flash `stop`. Then a person flashes `builds/back-area-N` when it was
    in B4 or B5, else `builds/back-N`, in the order of their numbers, and compares. When B2 had
    started, `builds/hp-off` and `tan reset` come first."""
    flash, done, command = blt.Test.flash_once, [], []

    def once(test, *args, **kwargs):
        run = flash(test, *args, **kwargs)
        done.append(args[3] != test.sdk)
        command[:] = [test.compare_command()]
        if len(done) == stop:
            raise brt.CannotRun("stopped here")
        return run

    monkeypatch.setattr(blt.Test, "flash_once", once)
    code, _record, _text = bench.run(*_real(bench), *SPOT)
    assert code == 2 and len(done) == stop
    by_hand(bench, *(["hp-off"] if stop >= B2_STARTS else []), "back-area" if done[-1] else "back")
    assert bench.holds() == bench.content and bench.hp_crashes == 0
    bench.power_cycle()
    code, text = _compare(bench, command[0])
    assert code == 2 and "PASS" not in text and ble.notes() == []


def test_the_way_by_hand_after_m55_hp_could_not_be_switched_off(bench, capsys):
    """Only then the board is switched off and on before the way back: its list has only m55_he."""
    _never_off(bench)
    assert bench.run(*_real(bench, "B2"))[0] == 1 and NOT_BACK in capsys.readouterr().out
    assert blj.raw_names(bench.holds(), REGION) == ["DEVICE", "m55_he"]
    bench.power_cycle()
    by_hand(bench, "back")
    assert bench.holds() == bench.content and bench.hp_crashes == 0


def test_after_a_full_disk_the_way_by_hand_and_the_compare_work_too(bench, monkeypatch):
    """`results.json` is then the one of the last save that worked."""
    command, tell = [], blt.Test.tell
    monkeypatch.setattr(blt.Test, "tell", lambda test, text: (
        command.append(test.compare_command()), tell(test, text))[1])
    with monkeypatch.context() as full:
        _full_disk(full, lambda _name: bench.flashes >= 3)
        with pytest.raises(FileNotFoundError):
            bench.run(*_area("B5"))
    by_hand(bench, "back-area")
    assert bench.holds() == bench.content
    code, text = _compare(bench, command[0])
    assert code == 2 and "PASS" not in text and ble.notes() == []


def by_hand(bench, *names):
    """`hp-off`, `back-area` or `back`: the commands of the board plan. `as_posix`: `shlex` would
    drop the backslashes of a Windows path."""
    out = bench.tmp / "out"

    def tan(command):
        said = bench.tmp / "hand.json"
        ended = bench._tan(["tan", *shlex.split(command), "--format", "json", *BY_PROBE], said,
                           bench.tmp / "hand.err", 300, brt.StopRequests(), writes=True)
        assert ended.returncode == 0 and json.loads(said.read_text())["ok"] is True

    for name in names:
        sdk = out / "alp-sdk" if name == "back-area" else bench.tmp / "sdk"
        folders = sorted((out / "builds").glob(name if name == "hp-off" else f"{name}-[0-9]"))
        assert folders
        for folder in folders:
            tan(f"flash {folder.as_posix()} --sdk-root {sdk.as_posix()} --core m55_he "
                "--readback --confirm --atoc-unqueryable --no-reset")
        if name == "hp-off":
            tan(f"reset --project {Path(bench.projects[0]).as_posix()}")
