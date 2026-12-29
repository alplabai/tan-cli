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
    ARMED, GOOD_BOOT, GOOD_CHECK, GOOD_WRITE, NO_HALT_AFTER, PC_SAMPLES, _O, FakeJlink, _listing_fails,
    _reset_note, _run, _sessions,
)
from tests.commands.test_jlink_messages import recorded

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables")

#: The second line is only a guess of the wrapper.
LINES = "wrap: no answer\n  The board is POWERED OFF.\n"
#: The wrapper counts its starts of J-Link, so it is proven that none ran.
COUNTED = LINES + "TAN_JLINK_STARTS=0\n"
UNCHECKED = "`wrap: no answer`. tan has not checked this cause."


#: The wrapper says nothing else.
SILENT = "TAN_JLINK_STARTS=0\n"
NO_SESSION = " The J-Link session that needs this list was not started."


def _stopped(tmp_path, tools, on_usb=False, then="then run the command again", status=5):
    return (
        f"The J-Link program or its wrapper ({tmp_path / tools / 'JLinkExe'}) stopped before J-Link started "
        f"(exit {status}): {UNCHECKED}{' The probe is on USB.' if on_usb else ''} Correct what this line "
        f"names, for example close another program that uses the probe, {then}.")


def _after_write(tmp_path, tools, text=COUNTED):
    """The words for a list after the write: they do not say to flash again."""
    if text != SILENT:
        return _stopped(tmp_path, tools, True, "before you start another command") + NO_SESSION
    return (f"The J-Link wrapper ({tmp_path / tools / 'JLinkExe'}) refused to start J-Link and gave no "
            "reason (exit 5). Check the wrapper's own log or its reservation before you start another "
            f"command.{NO_SESSION}")


def _fails(text):
    return _O(success=False, stderr=text, returncode=5)


def _entry(out):
    return out[1]["entries"][0]


def _not_proven(said, option):
    """`said` without the sentence of the session that did not run, then the data and the next step."""
    return (f"{said.removesuffix(NO_SESSION)} The data of this write may be on the board, but it is not proven. "
            "Keep the board switched on. Then read the data with `tan probe dump ADDR LENGTH --out FILE "
            f"{option}` and compare it; do not start another flash before that.")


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


@pytest.mark.parametrize("text", [COUNTED, SILENT])
@pytest.mark.parametrize("nth, block", [(4, "bootProbe"), (5, "freshReadback")])
def test_after_the_write_a_list_does_not_say_to_flash_again(tmp_path, monkeypatch, nth, block, text):
    """Nor that nothing was written."""
    out = _nth_list_fails(tmp_path, monkeypatch, nth, text)
    said = _after_write(tmp_path, "faketools", text)
    if block == "freshReadback":  # no read-back follows this list, so it says what is true about the data
        said = _not_proven(said, f"--probe-serial {ONE.serial}")
    assert out[0] == 0 and _entry(out)["jlink"][block]["reason"] == said


@pytest.mark.parametrize("text", [COUNTED, SILENT])
def test_the_warning_after_a_good_write_does_not_say_to_flash_again(tmp_path, monkeypatch, text):
    probes = _listing_fails(monkeypatch, 1, _fails(text))
    _fake, out = _run(tmp_path, monkeypatch, {**NO_HALT_AFTER, "emulators": [ONE.serial]},
                      readback=True, **probes)
    assert out[0] == 0 and _reset_note(out) == [
        "m55_hp: J-Link sent the pin reset but could not reach the core afterwards; this is usual on this "
        "module (Failed to halt CPU); the boot check did not run: "
        f"{_after_write(tmp_path, 'faketools', text)} If the console shows the new app it booted; otherwise "
        "switch the board's power off and on."]


def test_the_read_back_after_the_write(tmp_path, monkeypatch):
    inner, wrote = FakeJlink._spawn, []

    def spawn(self, argv, script, *a, **k):
        done = inner(self, argv, script, *a, **k)
        if "loadbin" in script:
            wrote.append(script)
        return _fails(COUNTED) if wrote and "savebin" in script and "loadbin" not in script else done

    monkeypatch.setattr(FakeJlink, "_spawn", spawn)
    _fake, out = _run(tmp_path, monkeypatch, {}, readback=True)
    assert out[0] == 0
    assert _entry(out)["jlink"]["freshReadback"]["reason"] == UNCHECKED.removesuffix(".")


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


@pytest.mark.parametrize("session", ["ShowEmuList", "savebin"])
def test_raw_readback(tmp_path, monkeypatch, session):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake, wrote = raw.FakeJlink(monkeypatch), []
    fake.blobs, inner = blobs, fake._spawn

    def start(argv, script, *a, **k):
        if "loadbin" in script:
            wrote.append(script)
        elif wrote and session in script:
            return _fails(COUNTED)
        return inner(argv, script, *a, **k)

    jlink_double.put(monkeypatch, start)
    out = raw._run(tmp_path, raw._specs(paths), readback=True)
    listed = session == "ShowEmuList"
    said = _not_proven(_after_write(tmp_path, "tools"), "--probe-serial 000999000001") if listed else (
        "J-Link reported a good write, but the fresh read-back session failed: "
        + UNCHECKED.removesuffix("."))
    assert out[0] == 1 and len(wrote) == 1
    assert _entry(out)["message"] == f"mram_raw[m55_he]: {said}"


# ── `--ram` ─────────────────────────────────────────────────────────────────


def _ram(tmp_path, monkeypatch, session, text, status=5):
    ram._setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch, **({} if session == "list" else {session: [("", status, text)]}))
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


@pytest.mark.parametrize("text", [COUNTED, SILENT])
def test_ram_in_the_load_when_the_exit_status_of_the_wrapper_is_0(tmp_path, monkeypatch, text):
    said = _stopped(tmp_path, "tools", status=0) if text == COUNTED else (
        f"The J-Link wrapper ({tmp_path / 'tools' / 'JLinkExe'}) refused to start J-Link and gave no reason "
        "(exit 0). Check the wrapper's own log or its reservation, then run the command again.")
    assert _ram(tmp_path, monkeypatch, "load", text, 0) == (
        f"the load session failed: {said} Nothing was loaded.{HALTED}")


def test_ram_in_the_load_when_nothing_proves_that(tmp_path, monkeypatch):
    """A wrapper that does not count its starts: J-Link may have loaded something."""
    assert _ram(tmp_path, monkeypatch, "load", LINES) == (
        f"the load session failed: the J-Link program or its wrapper ({tmp_path / 'tools' / 'JLinkExe'}) "
        f"failed (exit 5): {UNCHECKED} Correct what this line names, then run the command again.{HALTED}")


# ── a probe that another program uses ───────────────────────────────────────

IN_USE = "m55_hp: another program seems to use the J-Link probe, so the {} could not open it. {}If " \
    "JLinkExe or JLink.exe runs, wait until it has ended; close any other program that uses the probe, " \
    "for example OpenOCD or another debugger, {}."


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


def test_a_busy_probe_in_a_list_after_a_good_write_says_the_same(tmp_path, monkeypatch):
    busy = _O(success=False, stdout=recorded("V10.16", "probe-busy").stdout, returncode=1)
    probes = _listing_fails(monkeypatch, 1, busy)
    _fake, out = _run(tmp_path, monkeypatch, {**NO_HALT_AFTER, "emulators": [ONE.serial]},
                      readback=True, **probes)
    said = IN_USE.removeprefix("m55_hp: a").format(
        "J-Link that lists the probes", "The J-Link of this flash may still be closing. ",
        "before you start another command")
    assert out[0] == 0 and _entry(out)["jlink"]["bootProbe"]["reason"] == f"A{said}{NO_SESSION}"
