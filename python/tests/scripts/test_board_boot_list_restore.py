# SPDX-License-Identifier: Apache-2.0
"""How the board boot list test puts the old content back (tan-cli#1712): the power cycle,
`--restore` and what the way back needs. The simulated bench is that of
`test_board_boot_list_test.py`."""
from __future__ import annotations

import pytest

from tests.scripts.test_board_boot_list_test import (  # noqa: F401 -- fixtures
    AREA, AREA_END, BY_PROBE, CYCLE, FIRST_BAD, SECTOR, SPOT, START, _area, _no_visible_jlinks,
    _own_flash_backup_store, _real, _restore, _write_session_of_a_test_double, _written, bench, blr,
    blt, brt, pytestmark)


@pytest.mark.parametrize("group", ["B1", "B2", "B3"])
def test_a_stop_before_a_write_offers_the_way_back(bench, capsys, monkeypatch, group):
    """In B2 the program of m55_hp still runs then."""
    monkeypatch.setitem(blt.SHORT, "B3", 3)
    bench.refuses = 3
    code, _record, text = bench.run(*_real(bench, group))
    assert code == 1 and "a flash failed before it wrote anything" in text
    assert bench.holds() != bench.content and bench.cycled == 0
    assert _restore(bench, capsys.readouterr().out)[0] == 0


def test_a_restore_after_the_area_groups_writes_only_there(bench, capsys):
    bench.refuses = FIRST_BAD
    assert bench.run(*_area(), *BY_PROBE, "--power-cycle-command", CYCLE)[0] == 1
    said = capsys.readouterr().out
    assert "--replace-programs" not in said
    assert _restore(bench, said)[0] == 0
    assert _written(bench)[0] <= {*range(AREA, AREA_END, SECTOR)}


def test_a_restore_stops_when_other_memory_differs(bench, capsys):
    bench.refuses = 3
    bench.run(*_real(bench, "B1"))
    bench.board.poke(START + 0x64000, b"other")
    bench.board.poke(START + 0x6C000, b"other")
    said, now, wrote = capsys.readouterr().out, bench.holds(), _written(bench)[1]
    code, text = _restore(bench, said)
    assert code == 2 and "2 sectors that a test with these options never writes" in text
    assert "0x80064000-0x80068000, 0x8006C000-0x80070000" in text
    assert bench.holds() == now and _written(bench)[1] == wrote and bench.cycled == 0
    said = capsys.readouterr().out
    assert "DOES NOT HOLD" not in said and not blr.marker().exists()


def test_a_restore_with_nothing_to_write_still_compares_after_a_power_cycle(bench, capsys):
    code, _record, text = bench.run("--restore", *_real(bench))
    assert code == 0 and bench.cycled == 1 and _written(bench)[1] == 0
    assert "the board holds the reference file" in text
    assert "DOES NOT HOLD" not in capsys.readouterr().out


def test_a_power_cycle_that_fails_is_no_pass_and_can_be_done_again(bench, capsys):
    bench.cycles = [1, 0]
    code, _record, text = bench.run(*_real(bench, "B1"))
    said = capsys.readouterr().out
    assert code == 2 and "the power cycle at the end is not confirmed" in text
    assert "DOES NOT HOLD" not in said and "The old content is written back" in said
    assert _restore(bench, said)[0] == 0


def test_a_board_that_is_slow_after_the_power_cycle(bench, monkeypatch):
    """Two small reads fail, the third one is good."""
    real, tries = bench._tan, []

    def slow(argv, out, *args, **kwargs):
        ended = real(argv, out, *args, **kwargs)
        if out.name == "after-power-cycle.json":
            tries.append(1)
            return ended if len(tries) > 2 else brt.Ended(0.1, 1)
        return ended

    monkeypatch.setattr(brt, "run_program", slow)
    assert bench.run(*_real(bench, "B1"))[0] == 3 and len(tries) == 3


@pytest.mark.parametrize("answer, code", [("", 3), (EOFError(), 2)])
def test_a_person_does_the_power_cycle(bench, monkeypatch, capsys, answer, code):
    def person():
        assert "SWITCH THE BOARD OFF" in capsys.readouterr().out
        bench.crashed = False
        if answer:
            raise answer
        return ""

    monkeypatch.setattr(blr.sys, "stdin", type("Terminal", (), {"isatty": lambda _s: True})())
    monkeypatch.setattr("builtins.input", person)
    given = [a for a in _real(bench, "B1") if a not in ("--power-cycle-command", CYCLE)]
    assert bench.run(*given)[0] == code and bench.cycled == 0
    assert bench.holds() == bench.content


@pytest.mark.parametrize("without, why", [
    (("--power-cycle-command", CYCLE), "start it in a terminal"),
    ((CYCLE, "x"), "the program of --power-cycle-command was not found"),
    (BY_PROBE, "need --probe-serial or --probe-usb-path")])
@pytest.mark.parametrize("mode", ["--restore", "--group=B1"])
def test_what_the_way_back_needs_is_asked_at_the_start(bench, capsys, mode, without, why):
    given = _real(bench)
    if without[1] == "x":
        given[given.index(CYCLE)] = "no-such-program"
    else:
        given = [a for a in given if a not in without]
    with pytest.raises(SystemExit):
        bench.run(mode, *given)
    assert why in capsys.readouterr().err and bench.commands == []


def test_a_script_error_after_a_write_began_leaves_the_marker(bench, monkeypatch, capsys):
    def broken(*_a):
        raise ValueError("x")

    monkeypatch.setattr(blt, "judge", broken)
    assert bench.run(*_real(bench, "B1"))[0] == 2 and blr.marker().exists()
    assert "--restore" not in capsys.readouterr().out


def test_a_restore_needs_the_reference_a_place_and_no_group(bench, capsys):
    for args in ([], ["--reference", "x"], SPOT, ["--reference", "x", *SPOT, "--group", "B4"]):
        with pytest.raises(SystemExit):
            bench.run("--restore", *BY_PROBE, *args)
        assert "--restore takes no group" in capsys.readouterr().err
    assert bench.commands == []


def test_no_power_cycle_after_a_way_back_that_is_not_good(bench, capsys):
    bench.fault = lambda n, e: e.update(ok=False) if n == 5 else None  # the way back of B1
    code, _record, _text = bench.run(*_real(bench, "B1"))
    said = capsys.readouterr().out
    assert code == 1 and bench.flashes == 5 and blt.LEAVE in said and "--restore" not in said
    assert bench.cycled == 0 and blr.marker().exists()
