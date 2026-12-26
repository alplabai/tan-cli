# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: what `tan flash` and `tan flash --ram` say when a wrapper script around J-Link stops with
an error, and when another program holds the probe. The wrapper lines are made up; the output for a busy
probe is recorded (`fixtures/jlink_transcripts`). Each test compares the whole text."""
from __future__ import annotations

import os

import pytest

from tan.commands import jlink_runner
from tan.commands.jlink_process import Spawned
from tests.commands import jlink_double
from tests.commands import test_flash_ram as ram
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import Board
from tests.commands.flow_d_transcripts import is_halt_check
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_messages import BUSY, HEAD, NOTHING, ONE, _listed
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_write_guard import (
    ARMED, GOOD_BOOT, GOOD_CHECK, GOOD_WRITE, PC_SAMPLES, _O, _sessions,
)
from tests.commands.test_jlink_messages import recorded

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables")

#: The second line is only a guess of the wrapper.
LINES = "wrap: no answer\n  The board is POWERED OFF.\n"
#: The wrapper counts its starts of J-Link, so it is proven that none ran.
COUNTED = LINES + "TAN_JLINK_STARTS=0\n"
UNCHECKED = "`wrap: no answer`. tan has not checked this cause."


def _stopped(tmp_path, tools, on_usb=False):
    return (
        f"The J-Link program or its wrapper ({tmp_path / tools / 'JLinkExe'}) stopped before J-Link started "
        f"(exit 5): {UNCHECKED}{' The probe is on USB.' if on_usb else ''} Correct what this line names, for "
        "example close another program that uses the probe, then run the command again.")


def _fails(text):
    return _O(success=False, stderr=text, returncode=5)


def _entry(out):
    return out[1]["entries"][0]


# ── Flow D and `--raw` ──────────────────────────────────────────────────────


@pytest.mark.parametrize("session", ["id_check", "halt", "write"])
def test_a_wrapper_that_stops_in_a_session(tmp_path, monkeypatch, session):
    _seen, out = _sessions(tmp_path, monkeypatch, **{session: _fails(COUNTED)}, flash_args=ARMED,
                           real_preflight=True)
    assert out[0] == 1 and _entry(out)["message"] == HEAD + _stopped(tmp_path, "faketools") + NOTHING
    if session == "halt":
        assert _entry(out)["jlink"]["haltCheck"]["reason"] == "J-Link did not start: wrap: no answer"


def _nth_list_fails(tmp_path, monkeypatch, nth, text):
    lists, board = [], Board()

    def start(_argv, script, *_a, **_k):
        if "ShowEmuList" in script:
            lists.append(script)
            return _fails(text) if len(lists) == nth else _O(
                success=True, stdout=_listed(ONE.serial), returncode=0)
        good = (GOOD_BOOT if PC_SAMPLES in script else GOOD_CHECK if is_halt_check(script) else GOOD_WRITE)
        return board.answer(script, good)

    jlink_double.put(monkeypatch, start)
    return _flow_d_run(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": lambda: [ONE]})


@pytest.mark.parametrize("text", [LINES, COUNTED])
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_wrapper_that_stops_in_a_list_before_the_write(tmp_path, monkeypatch, nth, text):
    out = _nth_list_fails(tmp_path, monkeypatch, nth, text)
    assert out[0] == 1 and _entry(out)["message"] == _stopped(tmp_path, "faketools", True) + NOTHING


def test_after_the_write_tan_does_not_say_that_nothing_was_written(tmp_path, monkeypatch):
    out = _nth_list_fails(tmp_path, monkeypatch, 4, COUNTED)
    assert out[0] == 0 and _entry(out)["jlink"]["bootProbe"]["reason"] == (
        _stopped(tmp_path, "faketools", True) + " The J-Link session that needs this list was not started.")


@pytest.mark.parametrize("session", ["list", "halt", "write"])
def test_raw(tmp_path, monkeypatch, session):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    inner = raw.FakeJlink(monkeypatch)._spawn

    def start(argv, script, *a, **k):
        kind = "list" if "ShowEmuList" in script else "halt" if is_halt_check(script) else "write"
        return _fails(COUNTED) if kind == session else inner(argv, script, *a, **k)

    jlink_double.put(monkeypatch, start)
    out = raw._run(tmp_path, raw._specs(paths))
    nothing = NOTHING if session == "list" else " No --raw region was written."
    assert out[0] == 1
    assert _entry(out)["message"] == f"mram_raw[m55_he]: {_stopped(tmp_path, 'tools', True)}{nothing}"


# ── `--ram` ─────────────────────────────────────────────────────────────────


def _ram(tmp_path, monkeypatch, session, text):
    ram._setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch, **({} if session == "list" else {session: [("", 5, text)]}))
    if session == "list":
        monkeypatch.setattr(jlink_runner, "spawn", lambda *_a, **_k: Spawned(stderr=text, returncode=5))
    out = ram._run(tmp_path)
    assert out[0] == 1
    return _entry(out)["message"].removeprefix("ram_run[m55_he]: ").split(" [")[0]


@pytest.mark.parametrize("text", [LINES, COUNTED])
@pytest.mark.parametrize("session", ["list", "preflight", "check"])
def test_ram_before_the_load(tmp_path, monkeypatch, session, text):
    assert _ram(tmp_path, monkeypatch, session, text) == (
        f"{_stopped(tmp_path, 'tools')} Nothing was loaded.")


HALTED = " The program on the board may still be halted, and `tan reset` starts it again."


def test_ram_in_the_load_when_j_link_certainly_did_not_start(tmp_path, monkeypatch):
    assert _ram(tmp_path, monkeypatch, "load", COUNTED) == (
        f"the load session failed: {_stopped(tmp_path, 'tools')} Nothing was loaded.{HALTED}")


def test_ram_in_the_load_when_nothing_proves_that(tmp_path, monkeypatch):
    """A wrapper that does not count its starts: J-Link may have loaded something."""
    assert _ram(tmp_path, monkeypatch, "load", LINES) == (
        f"the load session failed: the J-Link program or its wrapper ({tmp_path / 'tools' / 'JLinkExe'}) "
        f"failed (exit 5): {UNCHECKED} Correct what this line names, then run the command again.{HALTED}")


# ── a probe that another program uses ───────────────────────────────────────

IN_USE = "m55_hp: another program seems to use the J-Link probe, so the {} could not open it. {}If JLinkExe " \
    "or JLink.exe runs, wait until it has ended; close any other program that uses the probe, for example " \
    "OpenOCD or another debugger, {}."


def _busy(tmp_path, monkeypatch, session, version):
    busy = _O(success=True, stdout=recorded(version, "probe-busy").stdout, returncode=0)
    _seen, out = _sessions(tmp_path, monkeypatch, **{session: busy}, flash_args=ARMED, real_preflight=True)
    (warning,) = [i for i in out[2] if i.code == "flash.probe-busy"]
    assert warning.severity == "warning"
    return out, warning.message


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_warning_and_the_error_agree_about_a_busy_probe(tmp_path, monkeypatch, version):
    out, warning = _busy(tmp_path, monkeypatch, "id_check", version)
    assert out[0] == 1 and _entry(out)["message"] == HEAD + BUSY + NOTHING
    assert warning == IN_USE.format("chip ID check", "", "and run the command again")


def test_a_busy_probe_after_a_good_write_is_no_reason_to_flash_again(tmp_path, monkeypatch):
    out, warning = _busy(tmp_path, monkeypatch, "boot", "V10.16")
    assert out[0] == 0 and warning == IN_USE.format(
        "boot check", "The J-Link of this flash may still be closing. ", "before you start another command")
