# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a run with several entries never advises a power cycle while one of them failed or
was not started. The harness is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import signal

import pytest

from tan.core import flow_d_running as running
from tan.core.flow_d_messages import (
    FLOW_D, RAW, START_RAW, data_is_there, not_started, previous_program_runs,
)
from tan.core.flow_d_power_advice import check, may_advise, without_advice
from tests.commands import jlink_double
from tests.commands.test_flash_sector_guard import JLink, _codes, _flash, _issue, _kind, _message
from tests.commands.test_flash_write_guard import END, _two_slices

SECOND = "80010000"  # `m55_hp`; the first entry is `m55_he` at 0x80200000
STILL = "The new program is in the flash, but the previous program is still running."
LATER = "When a later flash has ended without an error, switch the board's power off and on."
OTHERS_FIRST = f"First do what the other messages of this run say. {LATER}"


@pytest.fixture
def old_program_runs(monkeypatch):
    monkeypatch.setattr(running, "judge", lambda *_a: running.OTHER)


def _run(tmp_path, monkeypatch, stop_at=None, before=None, **options):
    """Two entries. `stop_at(address, line)`: where J-Link stops the write to `address`."""
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, before=before)
    spawn = fake._spawn

    def stopping(argv, script, *a, **k):
        address = next(n for n in (SECOND, "80200000", "") if f"0x{n}" in script)
        fake.stop_at = stop_at and (lambda line: stop_at(address, line))
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, stopping)
    return fake, _flash(tmp_path, monkeypatch, probe_kwargs=options)


def _texts(value):
    if isinstance(value, dict):
        return [t for v in value.values() for t in _texts(v)]
    if isinstance(value, list):
        return [t for v in value for t in _texts(v)]
    return [value] if isinstance(value, str) else []


def _advice(out):
    """Every text of the run that speaks about the power, but not only after a later flash."""
    texts = _texts(out[1]) + [i.message for i in out[2]] + out[3]
    return [t for t in (t.replace(LATER, "") for t in texts)
            if "power off and on" in t or "power-cycle the" in t]


def _statuses(out):
    return [e["status"] for e in out[1]["entries"]]


def _load(at):
    return lambda address, line: address == at and line.startswith("loadbin")


@pytest.mark.parametrize("options", [{}, {"no_reset": True}])
def test_good_then_failed(tmp_path, monkeypatch, old_program_runs, options):
    _f, out = _run(tmp_path, monkeypatch, _load(SECOND), **options)
    assert _statuses(out) == ["ok", "failed"] and _advice(out) == []
    assert "Keep the board switched on" in _message(out, 1)
    if not options:
        assert _issue(out, "flash.previous-program-running").message == (
            f"m55_he: {STILL} {OTHERS_FIRST}")


def test_failed_then_nothing_further(tmp_path, monkeypatch, old_program_runs):
    fake, out = _run(tmp_path, monkeypatch, _load("80200000"))
    assert _statuses(out) == ["failed", "skipped"] and _advice(out) == []
    assert fake.kinds.count("write") == 1


def test_nothing_written_then_good(tmp_path, monkeypatch, old_program_runs):
    """The second entry starts, because the first one wrote nothing: J-Link did not connect."""
    def no_connection(self, argv, script, *a, **k):
        outcome = spawn(self, argv, script, *a, **k)
        if _kind(script) != "write" or f"0x{SECOND}" in script:
            return outcome
        return type(outcome)(success=False, returncode=1, stdout=(
            "J-Link>connect\nCannot connect to target." + END))

    spawn = JLink._spawn
    monkeypatch.setattr(JLink, "_spawn", no_connection)
    _f, out = _run(tmp_path, monkeypatch)
    assert _statuses(out) == ["failed", "ok"] and _advice(out) == []


@pytest.mark.parametrize("options", [{}, {"no_reset": True}])
def test_two_good_entries_keep_the_advice(tmp_path, monkeypatch, old_program_runs, options):
    _f, out = _run(tmp_path, monkeypatch, **options)
    assert _statuses(out) == ["ok", "ok"]
    assert sum("to start the new" in i.message for i in out[2]) == (0 if options else 2)
    if options:
        assert all("switch the board's power off and on" in _message(out, n) for n in (0, 1))


def test_an_unconfirmed_reset_beside_a_failure(tmp_path, monkeypatch):
    def quiet(self, _a, script, *_x, **_k):
        outcome = spawn(self, _a, script, *_x, **_k)
        failed = outcome.stdout.replace("J-Link>g\n", "****** Error: Failed to halt CPU.\nJ-Link>g\n")
        return type(outcome)(success=outcome.success, returncode=outcome.returncode, stdout=(
            failed if _kind(script) == "write" else outcome.stdout))

    spawn = JLink._spawn
    monkeypatch.setattr(JLink, "_spawn", quiet)
    _f, out = _run(tmp_path, monkeypatch, _load(SECOND))
    assert _statuses(out) == ["ok", "failed"] and _advice(out) == []
    if "flash.jlink-reset-unconfirmed" in _codes(out):
        assert _issue(out, "flash.jlink-reset-unconfirmed").message.endswith(
            "If the console shows the new app it booted.")


@pytest.mark.parametrize("second_fails", [False, True])
def test_complete_data_after_a_failed_session(tmp_path, monkeypatch, second_fails):
    """The first entry failed, but its data is there: that alone is no reason to be careful."""
    def stop_at(address, line):
        if address == "80200000":
            return line.startswith("RSetType")
        return second_fails and line.startswith("loadbin")

    _f, out = _run(tmp_path, monkeypatch, stop_at)
    assert _statuses(out) == ["failed", "failed" if second_fails else "ok"]
    there = _message(out).partition("holds all the new data. ")[2]
    if second_fails:
        assert there.startswith(OTHERS_FIRST) and _advice(out) == []
    else:
        assert there.startswith("Next step: switch the board's power off and on to start the new")


def test_a_ctrl_c_that_skips_the_second_entry(tmp_path, monkeypatch, old_program_runs):
    """The next run flashes only the second one, so this message must name the later step."""
    def press(_n, script, _board):
        if "loadbin" in script:
            signal.raise_signal(signal.SIGINT)

    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        _f, out = _run(tmp_path, monkeypatch, before=press)
    finally:
        signal.signal(signal.SIGINT, old)
    assert _statuses(out) == ["ok", "skipped"] and _advice(out) == []
    assert _issue(out, "flash.previous-program-running").message == (
        f"m55_he: {STILL} {OTHERS_FIRST}")


def test_the_rule():
    ok, failed = {"status": "ok"}, {"status": "failed"}
    helper = {"status": "skipped", "message": "flash_policy: never"}
    skipped = {"status": "skipped", "message": not_started("m55_hp", "m55_he", "ctrl-c")}
    complete = {"status": "failed", "jlink": {"failedWrite": {"state": "matches"}}}
    assert may_advise([ok, complete], []) and may_advise([ok], [])
    # `tan flash` never writes this helper MCU, whatever else stopped the run.
    assert may_advise([ok, helper], []) and may_advise([ok, helper], [("m55_he", "no-halt")])
    assert not may_advise([ok, failed], [])
    assert not may_advise([ok, helper, skipped], [])
    # The check of a good write has no end, so J-Link may still run.
    assert not may_advise([ok, ok], [("m55_hp", "check")])


def test_texts_in_lists_change_too():
    said = data_is_there(FLOW_D)
    entries = [{"status": "failed", "message": said, "jlink": {"notes": [said, 1, {"a": [said]}]}}]
    check(entries, [], [], [])
    new = without_advice(said)
    assert new != said and entries[0]["jlink"]["notes"] == [new, 1, {"a": [new]}]


def test_raw_texts():
    assert without_advice(data_is_there(RAW)).endswith(f"new data. {OTHERS_FIRST}")
    assert without_advice(data_is_there(FLOW_D)) == without_advice(data_is_there(RAW))
    assert without_advice(f"was halted; {START_RAW}") == "was halted"


@pytest.mark.parametrize("compared", [True, False])
def test_the_later_power_cycle_is_named_only_beside_a_failure(compared):
    alone = previous_program_runs(compared)
    assert LATER not in alone and without_advice(alone).endswith(OTHERS_FIRST)
    assert ("did not compare" in without_advice(alone)) is not compared
