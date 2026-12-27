# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: tan refuses its own script of a session that must only read or halt, by its list of commands
or where J-Link starts. That is an error in tan, and says nothing about the board: before a write nothing is
written, and after one the write is not proven. No hardware and no J-Link."""
from __future__ import annotations

import os

import pytest

from tan.commands import (
    flash_jlink, flash_ram_sessions, flash_read_session, jlink_process, jlink_runner,
)
from tan.core.jlink_read_script import NotAllowed, Only
from tan.core.jlink_stop_messages import TAN_ERROR
from tests.commands import jlink_double
from tests.commands import test_flash_boot_list as boot_list
from tests.commands import test_flash_ram_halt as ram_halt
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import is_halted_read
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_ram_session_retry import _kinds as ram_kinds
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import ARMED, _two_slices

WAYS = pytest.mark.parametrize("by", ["list", "start"])


def _name(script):
    """The session of a script; the write has none."""
    if "SWDReadDP" in script:
        return "chip ID check"
    return {"boot": "boot check", "read": "halt check", "write": None}.get(_kind(script), "read-back")


def _refuse(monkeypatch, name, by, which=lambda _script: True, named=_name):
    """tan refuses its script of the session `name`."""
    if by == "list":
        real = flash_read_session.refuse_others

        def refuse(script, session="session", *rest):
            if session == name and which(script):
                raise NotAllowed(f"the {session} only reads, so tan does not send J-Link the line 'r'")
            real(script, session, *rest)

        monkeypatch.setattr(flash_read_session, "refuse_others", refuse)
        return
    start = jlink_double.now()

    def refused(argv, script, timeout, exe, *a, **k):
        if "ShowEmuList" in script or named(script) != name or not which(script):
            return start(argv, script, timeout, exe, *a, **k)
        with jlink_process.only(Only.READS):
            out = jlink_process.spawn(argv, f"{script}r\n", timeout, exe)
        return flash_jlink.ReadOutcome(
            out.success, out.stdout, out.stderr, out.returncode, captured=True, started=out.started)

    jlink_double.put(monkeypatch, refused)


def _is_an_error_in_tan(message):
    assert message.count(TAN_ERROR) == 1 and "does not send J-Link the line 'r'" in message


@WAYS
@pytest.mark.parametrize("session", ["halt check", "chip ID check"])
def test_before_a_write_nothing_is_written(tmp_path, monkeypatch, by, session):
    fake = JLink(monkeypatch)
    _refuse(monkeypatch, session, by)
    armed = {"flash_args": ARMED, "real_preflight": True} if session == "chip ID check" else {}
    out = _flash(tmp_path, monkeypatch, **armed)
    assert out[0] == 1 and fake.kinds == [] and _records() == []
    assert _codes(out) == ["flash.entry-failed"] and "sessionRetries" not in _jlink(out)
    said = _message(out)
    _is_an_error_in_tan(said)
    assert said.startswith("alif_mram_jlink[m55_hp]: tan did not start J-Link: ")
    assert said.endswith("So tan wrote nothing for this entry.")


@WAYS
def test_a_refused_read_of_the_boot_list_is_an_unread_list(tmp_path, monkeypatch, by):
    """Then tan asks before it writes. Here the manifest has the answer."""
    fake = JLink(monkeypatch, board=boot_list._board(*boot_list.NOW), after=boot_list._change(
        boot_list.CRC, boot_list.ZERO, 0))
    sent = []

    def named(script):
        sent.append(script)
        return "boot list read" if len(sent) == 2 else ""

    _refuse(monkeypatch, "boot list read", by, named=named)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] == 0 and fake.kinds == ["read", "read", "write", "boot", "compare"]
    found = boot_list._block(out)
    assert found["state"] == "unreadable" and found["decision"]["verdict"] == "ask"
    _is_an_error_in_tan(found["reason"])


@WAYS
@pytest.mark.parametrize("second", [False, True])
@pytest.mark.parametrize("bad", [False, True])
def test_after_a_write_a_refused_read_back_proves_nothing(tmp_path, monkeypatch, by, second, bad):
    """`second`: the one with the core halted, after a first one that shows a core in lockup."""
    def lockup(_n, script, _board, text):
        return text.replace("01010001", "02190001") if second and _kind(script) == "compare" else None

    fake = JLink(monkeypatch, after=lockup, stop_at=(
        lambda line: line.startswith("verifybin")) if bad else None)
    _refuse(monkeypatch, "read-back", by, is_halted_read if second else lambda _script: True)
    out = _flash(tmp_path, monkeypatch)
    assert fake.kinds == ["read", "write", *([] if bad else ["boot"]), *(["compare"] if second else [])]
    assert _records()[0].state == "open" and "tan wrote nothing" not in _message(out)
    block = _jlink(out)
    assert block["verification"] != "readback-verified"
    if bad:
        assert out[0] == 1 and block["failedWrite"]["state"] == "unreadable"
        _is_an_error_in_tan(block["failedWrite"]["reason"])
        assert "The write failed and tan could not read the board, so it may hold an incomplete program" in (
            _message(out))
        return
    assert out[0] == 0 and block["freshReadback"]["state"] == "unreachable"
    _is_an_error_in_tan(block["freshReadback"]["reason"])
    said = _issue(out, "flash.readback-fresh-unconfirmed").message
    assert "J-Link reported a good write; tan could not check the chip" in said
    assert "A program that sleeps can cause this" not in said
    if not second:
        _is_an_error_in_tan(said)


@WAYS
def test_after_a_refused_read_back_no_other_entry_starts(tmp_path, monkeypatch, by):
    fake = JLink(monkeypatch)
    _two_slices(monkeypatch)
    _refuse(monkeypatch, "read-back", by)
    out = _flash(tmp_path, monkeypatch)
    assert fake.kinds.count("write") == 1 and out[0] == 1


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@WAYS
def test_after_a_raw_write_a_refused_read_back_is_a_failure(tmp_path, monkeypatch, by):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    raw.FakeJlink(monkeypatch).blobs = blobs
    _refuse(monkeypatch, "read-back", by)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths), readback=True)
    entry = data["entries"][0]
    assert rc == 1 and [i.code for i in issues] == ["flash.readback-failed"]
    assert entry["jlink"]["verification"] != "readback-verified"
    assert "J-Link reported a good write, but the fresh read-back session failed: " in entry["message"]
    _is_an_error_in_tan(entry["message"])


@WAYS
def test_after_a_write_a_refused_boot_check_proves_no_start(tmp_path, monkeypatch, by):
    fake = JLink(monkeypatch)
    _refuse(monkeypatch, "boot check", by)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "compare"]
    block = _jlink(out)
    assert block["reset"] == "unconfirmed" and block["bootProbe"]["performed"] is False
    assert "PIN-reset" not in _message(out)
    said = _issue(out, "flash.jlink-reset-unconfirmed").message
    _is_an_error_in_tan(said)
    why = block["bootProbe"]["reason"]
    assert said == (
        f"m55_hp: tan did not check whether the new program started. The boot check did not run: {why}. "
        "J-Link reported a good write. If the console shows the new app it booted.")
    assert _message(out).count("tan did not check whether the new program started") == 1
    assert "could not reach the core" not in said + _message(out)


@pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")
def test_before_a_load_nothing_is_loaded(tmp_path, monkeypatch):
    """`tan flash --ram`: a line in the script of its halt check that no such session needs."""
    script = flash_ram_sessions.halt_script
    monkeypatch.setattr(flash_ram_sessions, "halt_script", lambda pre: script(pre).replace("exit", "r\nexit"))
    ram_halt._setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)
    double = jlink_runner.spawn

    def spawn(argv, sent, *a, **k):
        why = jlink_process.refused_here(sent)
        return double(argv, sent, *a, **k) if why is None else jlink_process.spawn(argv, sent, *a, **k)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, *_rest = ram_halt._run(tmp_path)
    said = data["entries"][0]["message"]
    assert rc == 1 and "loaded" not in data["entries"][0]["ram"]
    assert ram_kinds(jl)[:2] == ["preflight", "check"] and "load" not in ram_kinds(jl)
    assert "nothing was loaded" in said
    _is_an_error_in_tan(said)
