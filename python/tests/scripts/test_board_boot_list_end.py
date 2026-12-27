# SPDX-License-Identifier: Apache-2.0
"""How a board boot list test ends (tan-cli#1712): the fixed way back, the note about an open run,
and `--compare`. The simulated bench is that of `test_board_boot_list_test.py`."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import replace

import pytest

from tan.commands import flash_cmd, flash_raw, jlink_runner
from tan.core.jlink_probe import JLinkProbe
from tan.core.jlink_session import Cause
from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    AREA, AREA_END, BY_PROBE, CHIP, END, HALTED, HE_AT, HP_AT, RUNNING, SECTOR, SPOT, START, _area, _compare,
    _no_visible_jlinks, _own_flash_backup_store, _real, _refused, _written,
    _write_session_of_a_test_double, bench, ble, blj, blt, brt, pytestmark)

LIST_AT = END - SECTOR  # the only sector of the list that these small packages reach
OPEN = "an earlier run on this probe is not closed by a good --compare"


def _loaded(bench, first):
    """The sectors that J-Link wrote from session `first` on."""
    every, bench.link.scripts = bench.link.scripts, bench.link.scripts[first:]
    try:
        return _written(bench)[0]
    finally:
        bench.link.scripts = every


# ── a way back that `tan reset` would stop ──────────────────────────────────


def test_without_a_good_lease_nothing_starts(bench, monkeypatch):
    """With the check of `tan reset`: later, a reset that it refuses would leave the test programs
    on the board."""
    monkeypatch.setenv(ble.PLACE_ENV, "a-place")
    monkeypatch.setenv("TAN_LEASE_NONCE", "0" * 32)
    assert "`tan reset` would refuse to run" in _refused(bench, *_real(bench, "B1"))
    assert [c[0] for c in bench.commands] == ["--version"] and ble.notes() == []
    asked = []
    monkeypatch.setattr(ble, "_reservation_refusal", lambda *a: asked.append(a) or (None, "x"))
    monkeypatch.setattr(ble, "configured_wrapper", lambda: ("/wrapper", None))
    monkeypatch.setattr(blt.Test, "_real_builds", lambda _t: (_ for _ in ()).throw(
        blt.CannotRun("later")))
    assert "later" in _refused(bench, *_real(bench, "B1"), "--probe-usb-path", "1-2", name="b")
    assert asked == [("a-place", "/wrapper", "1-2")]


@pytest.mark.skipif(sys.platform == "win32", reason="labgrid places are only for Linux")
def test_a_start_in_a_folder_above_the_wrapper_is_refused(bench, monkeypatch):
    """The bench found it: from there `tan reset` does not trust the wrapper."""
    monkeypatch.setenv(ble.PLACE_ENV, "a-place")
    monkeypatch.setenv("TAN_JLINK_WRAPPER", str(bench.exe))
    monkeypatch.setattr(flash_raw, "_lease_refusal", lambda _place: (None, "x"))
    monkeypatch.chdir(bench.tmp)
    assert "`tan reset` would refuse to run" in _refused(bench, *_real(bench, "B1"))
    said = (bench.tmp / "out" / "results.json").read_text(encoding="utf-8")
    assert "lives under the current directory" in said and ble.notes() == []


# ── the way back ────────────────────────────────────────────────────────────


def _plan(monkeypatch):
    """The flashes of the way back as they were planned, and the number of flashes until then."""
    seen, real = [], blt.Test.plan_way_back

    def plan(test):
        real(test)
        seen.append([sorted(i.sizes) for images in test.back.values() for i in images])

    monkeypatch.setattr(blt.Test, "plan_way_back", plan)
    return seen


@pytest.mark.parametrize("wrong_reads, fails", [(False, 0), (True, 0), (False, 3), (False, 5)])
def test_the_way_back_is_fixed_and_written_completely(bench, monkeypatch, wrong_reads, fails):
    """The same writes, whatever a read says. Programs first, the list last. m55_hp is switched off
    before that, unless the last flash of B2 has done it already."""
    planned = _plan(monkeypatch)
    bench.fault = lambda n, e: e["data"]["entries"][0]["bootList"].update(
        state="x") if n == fails else None
    if wrong_reads:  # only in the first read of a sector, and in memory that the test writes
        bench.memory = lambda n, data: data[: HP_AT - START] + b"wrong" + data[
            HP_AT - START + 5 :] if len(data) == len(bench.content) and n > 1 else None
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code == (1 if fails else 4)
    assert bench.holds() == bench.content and bench.hp_crashes == 0
    back = [r["stage"] for r in record["runs"] if r["stage"].startswith("way back")]
    off = ["way back, m55_hp off", "way back, m55_hp off, reset"] if fails else []
    assert back == [*off, "way back", "way back"]
    assert planned == [[[HP_AT], [HE_AT, LIST_AT]]]
    order = [int(at, 16) for at in re.findall(r"loadbin .* 0x(\w+),", "".join(
        bench.link.scripts))][-5:]  # in both cases m55_he alone was written before
    assert order[2:] == [HP_AT, HE_AT, LIST_AT] and set(order[:2]) == {HE_AT, LIST_AT}


def test_nothing_is_left_out_when_the_board_is_equal_already(bench, monkeypatch):
    """The way back does not look at the board, so it writes what is there already."""
    planned, monkey = _plan(monkeypatch), []
    bench.after = lambda n: n == 2 and monkey.append(len(bench.link.scripts)) or [
        bench.board.poke(START + at, bench.content[at : at + SECTOR])
        for at in range(0, len(bench.content), SECTOR)] if n == 2 else None
    monkeypatch.setattr(blt.Test, "compare", lambda *_a: None)
    assert bench.run(*_real(bench, "B1"))[2].count("FAIL") == 0
    assert {at for flash in planned[0] for at in flash} <= _loaded(bench, monkey[0])


@pytest.mark.parametrize("group", ["B1", "B2", "B4"])
def test_a_read_that_is_wrong_two_times_writes_nothing(bench, capsys, group):
    """It can be another board of the same type, so a person looks before the next write."""
    bench.memory = lambda n, data: b"wrong" + data[5:] if bench.flashes >= 2 else None
    code, _record, text = bench.run(*(_area(group) if group == "B4" else _real(bench, group)))
    assert code == 1 and "is not what this test wrote" in text
    assert bench.commands[-1][0] == "probe" and blt.LEAVE in capsys.readouterr().out


@pytest.mark.parametrize("count", [1, 3, 4])
@pytest.mark.parametrize("group", ["B2", "B5"])
def test_ctrl_c_between_good_writes_does_the_way_back(bench, monkeypatch, capsys, group, count):
    stops, init = [], brt.StopRequests.__init__
    monkeypatch.setattr(
        brt.StopRequests, "__init__", lambda self: (init(self), stops.append(self))[0])
    bench.after = lambda n: n == count and setattr(stops[0], "count", 1)
    code, _record, text = bench.run(*(_real(bench, group) if group == "B2" else _area(group)))
    assert code == 2 and "interrupted by the user" in text
    assert bench.holds() == bench.content and bench.hp_crashes == 0
    bench.power_cycle()
    code, text = _compare(bench, capsys.readouterr().out)
    assert code == 2 and "interrupted by the user" in text  # never better than the run was


# ── an end after which nothing is written ───────────────────────────────────


@pytest.mark.parametrize("group", ["B1", "B2", "B5"])
@pytest.mark.parametrize("number", [1, 3, 5, 7])
def test_no_write_after_a_flash_that_is_not_good(bench, capsys, group, number):
    """Also not when it is a flash of the way back."""
    bench.fault = lambda n, e: e.update(ok=False) if n == number else None
    code, record, _text = bench.run(*(_area(group) if group == "B5" else _real(bench, group)))
    said = capsys.readouterr().out
    if bench.flashes < number:
        return  # B1 has three flashes
    assert code == 1 and bench.flashes == number and record["runs"][-1]["kind"] == "flash"
    assert "THE OLD CONTENT IS NOT BACK." in said and blt.LEAVE in said
    assert "--compare" not in said and str(bench.tmp / "out" / "before.bin") in said


def test_no_write_after_a_flash_that_wrote_nothing(bench, capsys):
    bench.refuses = 3
    assert bench.run(*_real(bench, "B1"))[0] == 1 and bench.flashes == 3
    assert "THE OLD CONTENT IS NOT BACK." in capsys.readouterr().out


def _once(bench, change):
    """`change` the J-Link output of the first read of the memory after a flash."""
    done = []

    def said(text):
        if bench.flashes and "savebin" in text and not done:
            done.append(1)
            return change(text)
        return text

    bench.said = said


def _no_memory(text):
    return re.sub(r"^Reading .*O\.K\.$", "Could not read memory.", text, flags=re.M)


def _not_halted(text):
    return text.replace(f"{HALTED:08X}", f"{RUNNING:08X}")


def _reads_that_failed(record):
    return [r for r in record["runs"] if r["kind"] == "dump" and r["result"] != brt.OK]


@pytest.mark.parametrize("change, error", [
    (_no_memory, "probe.read-failed"), (_not_halted, "probe.halt-failed")])
def test_no_write_after_a_read_that_failed(bench, capsys, change, error):
    _once(bench, change)
    code, record, text = bench.run(*_area("B4"))
    assert code != 4 and "| Reads of the memory that failed | 1 |" in text
    assert record["runs"][-1]["kind"] == "dump" and record["runs"][-1]["errorCodes"] == [error]
    said = capsys.readouterr().out
    assert "THE OLD CONTENT IS NOT BACK." in said and "--compare" not in said


@pytest.mark.parametrize("change, error", [
    (_no_memory, "probe.read-failed"), (_not_halted, "probe.halt-failed")])
def test_with_the_real_list_a_read_that_only_failed_lets_the_way_back_run(bench, capsys, change, error):
    _once(bench, change)
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code == 1 and [r["errorCodes"] for r in _reads_that_failed(record)] == [[error]]
    assert record["runs"][-1]["stage"] == "way back" and bench.holds() == bench.content
    assert " --compare " in capsys.readouterr().out


def test_a_read_that_failed_after_one_with_other_data_writes_nothing(bench, capsys):
    """The first read did show other data, so nobody knows which one is right."""
    wrong, places = [], []
    bench.memory = lambda _n, data: (
        wrong.append(1) or b"wrong" + data[5:] if bench.flashes and not wrong else None)

    def said(text):
        at = re.search(r"savebin .* 0x(\w+),? 0x", text)
        if not wrong or not at:
            return text
        places.append(at[1])
        return _no_memory(text) if places.count(at[1]) == 2 else text

    bench.said = said
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code != 4 and wrong and record["runs"][-1]["errorCodes"] == ["probe.read-failed"]
    assert "THE OLD CONTENT IS NOT BACK." in capsys.readouterr().out


@pytest.mark.parametrize("group", ["B2", "B4"])
def test_after_a_core_that_may_still_be_halted_only_the_real_list_goes_back(bench, capsys, group):
    bench.stays_halted = lambda: bench.flashes > 0
    code, record, text = bench.run(*(_area(group) if group == "B4" else _real(bench, group)))
    said = capsys.readouterr().out
    assert code != 4 and "the core may still be halted after tan has read the memory" in text
    assert len(_reads_that_failed(record)) == 1
    if group == "B2":
        assert record["runs"][-1]["stage"] == "way back" and bench.holds() == bench.content
        assert " --compare " in said
    else:
        assert record["runs"][-1]["kind"] == "dump" and "THE OLD CONTENT IS NOT BACK." in said


def test_a_core_that_may_be_halted_before_the_first_write_stops_everything(bench):
    bench.stays_halted = lambda: True
    assert bench.run(*_area("B4"))[0] == 2 and bench.flashes == 0 and ble.notes() == []


def _another_chip(bench, _patch):
    bench.said = lambda text: text.replace(CHIP, "0x0BC11477")


def _refused_probe(_bench, patch):
    patch.setattr(flash_cmd, "enumerate_jlinks", lambda: [JLinkProbe("1-2", "600000043")])


def _tans_own_limit(bench, patch):
    """It has the error of a read that only failed, so only the cause tells them apart."""
    def probe(argv, script, *args, **kwargs):
        ended = bench._probe(argv, script, *args, **kwargs)
        return replace(ended, returncode=-9, timed_out=True) if "savebin" in script else ended

    patch.setattr(jlink_runner, "spawn", probe)


def _no_json(_bench, _patch):
    return brt.Ended(0.1, 1)


def _too_slow(_bench, _patch):
    return brt.Ended(0.1, timed_out=True)


@pytest.mark.parametrize("group", ["B2", "B4"])
@pytest.mark.parametrize("fault", [
    _another_chip, _refused_probe, _tans_own_limit, _no_json, _too_slow])
def test_no_write_after_a_read_that_did_not_only_fail(bench, monkeypatch, capsys, group, fault):
    """The fault is there only for the first `tan probe dump` after a flash. In B2, the list of the
    allowed cases (`only_unread`) is all that stops the way back."""
    faults = []

    def tan(argv, out, *args, **kwargs):
        if argv[1:3] != ["probe", "dump"] or not bench.flashes or faults:
            return bench._tan(argv, out, *args, **kwargs)
        faults.append(bench.flashes)
        with monkeypatch.context() as patch:
            instead = fault(bench, patch)
            ended = bench._tan(argv, out, *args, **kwargs)
        bench.said = lambda text: text
        if instead:
            out.write_text("Traceback", encoding="utf-8")
        return instead or ended

    monkeypatch.setattr(brt, "run_program", tan)
    code, record, _text = bench.run(
        *([*_area(group), *BY_PROBE] if group == "B4" else _real(bench, group)))
    assert code != 4 and faults == [bench.flashes] and record["runs"][-1]["kind"] == "dump"
    if fault is _tans_own_limit:
        assert record["runs"][-1]["errorCodes"] == ["probe.read-failed"]
    assert "THE OLD CONTENT IS NOT BACK." in capsys.readouterr().out


def _dumped(tmp_path, issues=("error", "probe.read-failed"), cause=None, code=1, **run):
    out = tmp_path / "x.json"
    envelope = {"exitCode": 1, "data": {"connection": {"cause": cause}},
                "issues": [{"severity": issues[0], "code": c} for c in issues[1:]]}
    out.write_text(json.dumps(envelope), encoding="utf-8")
    return {"result": brt.FAILED, "reason": "x", "exitCode": code, "output": str(out),
            "errorCodes": blj.issue_codes(envelope, "error"), **run}


def test_which_failed_reads_let_the_way_back_run(tmp_path):
    def may(*args, **kwargs):
        return blj.only_unread(_dumped(tmp_path, *args, **kwargs))

    assert may() and may(cause="core-unreachable")
    assert all(may(("error", code)) for code in ("probe.halt-failed", "probe.dump-unreliable"))
    halted = blj.FAIL_CODES[blj.MAY_BE_HALTED]
    assert may(("warning", blj.MAY_BE_HALTED), reason=halted)
    assert not may(("warning", blj.MAY_BE_HALTED), reason="the read-back is incomplete")
    assert not may(("warning", "probe.something")) and not may(("error",))
    for other in ("probe.dpidr-mismatch", "probe.core-mismatch", "flash.probe-not-found", "probe.new"):
        assert not may(("error", other)) and not may(("error", "probe.read-failed", other))
    for cause in map(str, Cause):
        assert may(cause=cause) == (cause == "core-unreachable"), cause
    assert not may(code=2) and not may(result=brt.TIMEOUT)
    run = _dumped(tmp_path)
    (tmp_path / "x.json").write_text("", encoding="utf-8")
    assert not blj.only_unread(run)


def test_every_read_of_the_memory_halts_the_core(bench):
    bench.run(*_area("B4"))
    dumps = [c for c in bench.commands if c[:2] == ["probe", "dump"]]
    assert dumps and all("--halt" in c and c[c.index("--core") + 1] == "m55_he" for c in dumps)


def test_no_write_after_an_error_of_the_script(bench, monkeypatch, capsys):
    def broken(*_a):
        raise ValueError("x")

    monkeypatch.setattr(blt, "judge", broken)
    assert bench.run(*_real(bench, "B1"))[0] == 2 and bench.flashes == 1
    assert "THE OLD CONTENT IS NOT BACK." in capsys.readouterr().out and len(ble.notes()) == 1


# ── the note about an open run ──────────────────────────────────────────────


def test_the_next_run_waits_for_a_good_compare(bench, capsys):
    bench.fault = lambda n, e: e.update(ok=False) if n == 2 else None
    bench.run(*_area("B4"))
    brt.FlashRecord().release()  # the older guard of a flash that may still run
    bench.fault = lambda *_a: None
    for name, given in (("b", ()), ("c", BY_PROBE)):
        code, _record, text = bench.run(*_area("B4"), *given, name=name)
        assert code == 2 and OPEN in text and bench.flashes == 2
    for at in range(0, len(bench.content), SECTOR):
        bench.board.poke(START + at, bench.content[at : at + SECTOR])
    capsys.readouterr()
    assert bench.run(*_area("B4"), "--despite-open-run", name="d")[0] == 4
    said = capsys.readouterr().out
    assert OPEN in said and "nobody knows whether the board holds its old content" in said
    # Its own compare closes only that run.
    assert _compare(bench, said)[0] == 3 and len(ble.notes()) == 1
    assert OPEN in bench.run(*_area("B4"), name="e")[2]


def test_a_note_that_cannot_be_read_counts_and_another_probe_does_not(bench):
    ble.notes_folder().mkdir(parents=True)
    note = ble.notes_folder() / "x.json"
    note.write_text("{")
    assert OPEN in bench.run(*_area("B4"))[2] and bench.flashes == 0
    note.write_text('{"serial": "7"}')
    assert OPEN in bench.run(*_area("B4"), name="not named")[2] and bench.reads == 0
    assert bench.run(*_area("B4"), *BY_PROBE, name="again")[0] == 4


def test_the_same_probe_at_another_usb_port_counts(bench):
    """The option names only the port. The serial number is known after the first read."""
    ble.notes_folder().mkdir(parents=True)
    (ble.notes_folder() / "x.json").write_text('{"serial": "600000042", "usbPath": "9-9"}')
    code, _record, text = bench.run(*_area("B4"), "--probe-usb-path", "1-2")
    assert code == 2 and OPEN in text and bench.flashes == 0 and bench.reads == 1


def test_no_note_no_write(bench, monkeypatch):
    monkeypatch.setattr(ble, "sha256", lambda _d: (_ for _ in ()).throw(OSError("full")))
    assert bench.run(*_area("B4"))[0] == 2 and bench.flashes == 0


def test_a_run_that_wrote_nothing_leaves_no_note(bench, capsys):
    bench.board.poke(AREA, b"data")
    assert bench.run(*_area("B4"))[0] == 2 and ble.notes() == []
    assert "NOT BACK" not in capsys.readouterr().out


# ── --compare ───────────────────────────────────────────────────────────────


def _gate(bench, capsys):
    assert bench.run(*_real(bench), *SPOT)[0] == 4
    return capsys.readouterr().out


def test_a_compare_names_what_differs_and_the_run_stays_open(bench, capsys):
    said = _gate(bench, capsys)
    assert bench.crashed  # no power cycle yet: a read without a halt would have wrong words
    for at in (0x64000, 0x68000, 0x70000):
        bench.board.poke(START + at, b"other")
    bench.reads = 0
    code, text = _compare(bench, said, name="other")
    assert code == 1 and "0x80064000-0x8006C000, 0x80070000-0x80074000" in text
    assert "3 sectors differ" in text and "A read can be wrong while" in text
    assert bench.reads == 1 + 2  # all of it, and the two places again
    assert len(ble.notes()) == 1
    bench.power_cycle()
    for at in (0x64000, 0x68000, 0x70000):
        bench.board.poke(START + at, bench.content[at : at + 5])
    bench.reads, bench.memory = 0, lambda n, data: b"wrong" + data[5:] if n == 1 else None
    code, text = _compare(bench, said, name="good")
    assert code == 0 and "showed to be right | 1 |" in text and ble.notes() == []
    code, text = _compare(bench, said, name="twice")
    assert code == 2 and "closed already" in text


def test_a_compare_needs_the_same_run_file_and_probe(bench, capsys, monkeypatch):
    said, other = _gate(bench, capsys), bench.tmp / "other.bin"
    bench.power_cycle()
    other.write_bytes(b"x" + bench.content[1:])
    for n, (more, why) in enumerate([
            (("--reference", str(other)), "is not the old content that this run has saved"),
            (("--results", str(bench.tmp)), "closed already, or it never wrote")]):
        code, text = _compare(bench, said, *more, name=f"n{n}")
        assert code == 2 and why in text
    notes = ble.notes
    monkeypatch.setattr(ble, "notes", lambda: [(p, {**n, "serial": "7"}) for p, n in notes()])
    code, text = _compare(bench, said, name="probe")
    assert code == 2 and "this is not the probe of that run" in text and len(notes()) == 1


def test_a_run_that_was_killed_is_closed_but_never_good(bench, capsys):
    said = _gate(bench, capsys)
    bench.power_cycle()
    (bench.tmp / "out" / "summary.md").unlink()
    results = bench.tmp / "out" / "results.json"
    results.write_text(results.read_text().replace('"exitCode": 4', '"exitCode": 2'))
    assert _compare(bench, said)[0] == 2 and ble.notes() == []


def test_the_options_that_do_not_fit_together(bench, capsys):
    ref = ("--reference", "x")
    for args, why in [
            (("--compare", "--results", "x", *ref), "need --probe-serial or --probe-usb-path"),
            (("--replace-programs", *ref, *SPOT), "need --probe-serial or --probe-usb-path"),
            (("--compare", *BY_PROBE, *ref), "belong together"),
            ((*SPOT, "--results", "x"), "belong together"),
            (("--compare", "--results", "x", *BY_PROBE), "--compare only reads"),
            (("--compare", "--results", "x", *BY_PROBE, *ref, *SPOT), "--compare only reads")]:
        with pytest.raises(SystemExit):
            bench.run(*args)
        assert why in capsys.readouterr().err
    assert bench.commands == []


def test_the_way_back_of_the_area_stays_in_the_area(bench):
    assert bench.run(*_area())[0] == 4
    assert _written(bench)[0] <= {*range(AREA, AREA_END, SECTOR)}
