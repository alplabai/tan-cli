# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: `tan probe ... --jlink-ended ID`, the way out when tan cannot see whether the J-Link of
an earlier command has ended."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import jlink_detached as jd
from tan.commands import jlink_ended, jlink_lease, jlink_notes, jlink_running
from tan.commands.jlink_runner import find_jlink
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tests.commands.detached_jlink import WAIT_S, until
from tests.commands.test_flash_detached import COUNT, Flash
from tests.commands.test_flash_sector_guard import _store
from tests.commands.test_jlink_lease import (  # noqa: F401 -- fixtures too
    PORT, READ, SERIAL, UNSEEN, _other, _record, _runner, clock, host, posix, started,
)
from tests.commands.test_other_commands_random import _command


def _ids(text: str) -> list[str]:
    """Of the command in the message, which must be complete."""
    (command,) = re.findall(r"`(tan probe identify [^`]*)`", text)
    return re.findall(r"--jlink-ended (\w{8})", command)


def _end(*ids, run=lambda: (0, {}, [], ["next"])):
    return jlink_ended.before(ids, "identify", None, None, run)


def _marked():
    return {r.path: r.jlink_may_run for r in backup.read_store(_store())[0]}


def test_the_message_has_the_command_and_it_works(tmp_path, monkeypatch, started):  # noqa: F811
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    (tmp_path / "session" / "started").touch()
    said = _runner(tmp_path).run(READ).message()
    assert f" --probe-serial {SERIAL} --probe-usb-path {PORT} --jlink-ended " in said
    assert started == []
    code, data, issues, lines = _end(*_ids(said))
    assert (code, issues) == (0, []) and lines[1:] == ["next"] and str(record.path) in lines[0]
    assert "the next `tan flash` still compares the board with the saved data" in lines[0]
    (row,) = data["jlinkEnded"]["cleared"]
    assert row == {"id": _ids(said)[0], "kind": "write", "folder": str(record.path),
                   "probeSerial": SERIAL, "usbPath": PORT}
    # Only the mark has gone: the write is still unfinished.
    (now,) = backup.read_store(_store())[0]
    assert now.state == backup.OPEN and not now.jlink_may_run and now.images == record.images
    # Nobody saw its end, so the probe can still restart.
    (note,) = jlink_notes._all()
    assert note.ended and note.fresh
    assert _runner(tmp_path).run(READ).ok and started


def _program(path):
    path.parent.mkdir(exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("which", ["write", "session"])
@pytest.mark.parametrize("how", ["search", "option", "TAN_JLINK", "venv"])
def test_the_command_has_the_same_j_link(tmp_path, monkeypatch, started, how, which):  # noqa: F811
    """It is copied into another terminal. Only a program that tan finds there by itself is not named."""
    name = "JLinkExe.cmd" if os.name == "nt" else "JLinkExe"
    program = _program(tmp_path / "my tools" / name)
    monkeypatch.delenv("TAN_JLINK", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / ("other" if how == "option" else "my tools")))
    if how == "option":
        _program(tmp_path / "other" / name)
    elif how == "TAN_JLINK":
        monkeypatch.setenv("TAN_JLINK", program)
    elif how == "venv":  # as in `.venv/bin`
        (tmp_path / "pyvenv.cfg").write_text("", encoding="utf-8")
    if which == "write":
        _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    else:
        _sees(monkeypatch, jlink_notes.Runs.SOME)
        _note()
    runner = _runner(tmp_path)
    named = {"option": program, "venv": find_jlink(None, None).path}.get(how)  # the same spelling as in PATH
    runner.binary = find_jlink(named, None)
    path = runner.binary.path
    said = runner.run(READ).message()
    (command,) = re.findall(r"`(tan probe identify [^`]*)`", said)
    assert started == [] and os.path.samefile(path, program)
    assert (f'--jlink "{path}" ' in command) is ("--jlink " in command) is (how != "search")
    if os.name != "nt" and how != "search":
        assert shlex.split(command)[3:5] == ["--jlink", path]


@posix
def test_the_shell_does_not_change_the_path():
    path = '/a b/$HOME/`x`/"q"/\\z'
    command = messages.ended_command((None, None), ["x"], path)[1:-1]
    said = subprocess.run(["/bin/sh", "-c", f'for a in {command}; do printf "%s\\n" "$a"; done'],
                          capture_output=True, text=True, check=True).stdout
    assert path in said.splitlines()


def test_a_mark_that_has_just_gone_is_not_cleared_again(tmp_path, monkeypatch):
    """Another command had the answer between the first look and the lock."""
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    real = backup.probe_lock

    def lock(*a):
        backup.set_jlink_may_run(record, False)
        return real(*a)

    monkeypatch.setattr(backup, "probe_lock", lock)
    wanted = messages.ended_id(record.path.name)
    code, data, issues, _lines = _end(wanted)
    assert (code, issues) == (0, []) and data["jlinkEnded"] == {"cleared": [], "notFound": [wanted]}
    assert jlink_notes._all() == []


def test_only_the_named_session_is_cleared(tmp_path, monkeypatch, started):  # noqa: F811
    first = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN, session=False)
    second = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN, session=False)
    _end(messages.ended_id(first.path.name))
    assert _marked() == {first.path: False, second.path: True}
    said = _runner(tmp_path).run(READ).message()
    assert _ids(said) == [messages.ended_id(second.path.name)] and started == []


@pytest.mark.parametrize("runs, listed, says", [
    (jd.Runs.YES, False, "do not end it"), (jd.Runs.UNKNOWN, True, "a J-Link runs on this PC")])
def test_a_write_that_tan_sees_is_never_cleared(tmp_path, monkeypatch, started, runs, listed, says):  # noqa: F811
    record = _record(tmp_path, monkeypatch, runs)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: listed)
    said = _runner(tmp_path).run(READ).message()
    assert says in said and "--jlink-ended" not in said  # no way out is offered
    code, data, (issue,), lines = _end(
        messages.ended_id(record.path.name), run=lambda: pytest.fail("nothing may run"))
    assert code == 1 and issue.code == "flash.jlink-still-running" and says in issue.message
    assert data["jlinkEnded"]["cleared"] == [] and says in lines[0] and _marked() == {record.path: True}


def test_the_wrapper_is_looked_for_under_its_own_name(tmp_path, monkeypatch):
    record, asked = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN), []
    (wrapper := tmp_path / "my-jlink").write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("TAN_JLINK", str(wrapper))
    monkeypatch.setattr(jlink_running, "running", lambda exe=None: asked.append(exe) or True)
    assert _end(messages.ended_id(record.path.name))[0] == 1 and asked == [str(wrapper)]


def test_a_flash_that_prepares_its_write_is_never_cleared(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN, session=False)
    with _other("tan flash"):
        code, _data, (issue,), _lines = _end(messages.ended_id(record.path.name))
    assert code == 1 and issue.code == "flash.probe-busy" and _marked() == {record.path: True}


def test_an_unknown_id_changes_nothing(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    wanted = messages.ended_id(record.path.name)
    code, data, issues, lines = _end("1a2b3c4d", " " + "x" * 8)
    assert (code, issues) == (0, []) and data["jlinkEnded"] == {
        "cleared": [], "notFound": ["1a2b3c4d", "xxxxxxxx"]}
    assert "tan changed nothing" in lines[0] and _marked() == {record.path: True}
    _end(wanted)
    assert _end(wanted)[1]["jlinkEnded"]["notFound"] == [wanted]  # a second time


def test_a_command_without_the_option_has_no_new_field():
    assert jlink_ended.before(None, "read", None, None, lambda: (0, {}, [], [])) == (0, {}, [], [])


def _note(reads=True, **more):
    note = jlink_notes._new(more.pop("run_id", "a" * 32), (SERIAL, None), False, reads)
    jlink_notes._write(note)
    return note


def _sees(monkeypatch, runs, programs=()):
    monkeypatch.setattr(jlink_notes, "_runs", lambda note, _exe: (
        (jlink_notes.Runs.NO, []) if note.ended else (runs, list(programs))))


def test_a_reading_session_that_can_be_another_j_link(tmp_path, monkeypatch, started):  # noqa: F811
    """Windows and macOS, behind a wrapper: a J-Link runs, and nothing ties it to the note."""
    _sees(monkeypatch, jlink_notes.Runs.SOME)
    _note()
    _note(run_id="b" * 32)
    said = _runner(tmp_path).run(READ).message()
    assert "If you know that it is another one" in said and len(_ids(said)) == 2 and started == []
    _end(_ids(said)[0])
    assert _ids(_runner(tmp_path).run(READ).message()) == _ids(said)[1:] and started == []
    _code, data, _issues, _lines = _end(_ids(said)[1])
    assert [r["kind"] for r in data["jlinkEnded"]["cleared"]] == ["session"]
    assert _runner(tmp_path).run(READ).ok


def test_a_reading_session_that_tan_sees_is_never_cleared(monkeypatch):
    note = _note()
    _sees(monkeypatch, jlink_notes.Runs.YES, ["PID 12 (JLinkExe)"])
    code, data, (issue,), _lines = _end(messages.ended_id(note.run_id))
    assert code == 1 and issue.code == "flash.jlink-still-running" and "PID 12" in issue.message
    assert data["jlinkEnded"]["cleared"] == [] and not jlink_notes._all()[0].ended


def test_a_note_of_a_write_has_no_way_out(tmp_path, monkeypatch, started):  # noqa: F811
    _sees(monkeypatch, jlink_notes.Runs.SOME)
    note = _note(reads=False)
    assert "--jlink-ended" not in _runner(tmp_path).run(READ).message() and started == []
    assert _end(messages.ended_id(note.run_id))[1]["jlinkEnded"]["cleared"] == []
    assert not jlink_notes._all()[0].ended


def test_a_store_that_cannot_be_changed(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)

    def full(*_a):
        raise backup.StoreError("the disk is full")

    monkeypatch.setattr(backup, "set_jlink_may_run", full)
    code, data, (issue,), _lines = _end(messages.ended_id(record.path.name))
    assert code == 1 and issue.code == "flash.backup-store-unusable" and "the disk is full" in issue.message
    assert data["jlinkEnded"]["cleared"] == []


def test_doctor_names_the_command(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    said = messages.version_skipped(jlink_lease.write_runs())
    assert _ids(said) == [messages.ended_id(record.path.name)]
    assert f" --probe-serial {SERIAL} --jlink-ended " in said  # several probes can be connected


def test_without_a_name_for_the_probe(tmp_path, monkeypatch, started):  # noqa: F811
    _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN)
    said = _runner(tmp_path, **UNSEEN).run(READ).message()
    assert "--probe-usb-path" not in said and "With `--probe-serial`" in said


@posix
def test_the_option_of_the_command(host, monkeypatch, started):  # noqa: F811
    record = _record(host, monkeypatch, jd.Runs.UNKNOWN)
    wanted = messages.ended_id(record.path.name)
    for ids, cleared, refused in ((["00000000"], 0, True), ([wanted], 1, False)):
        out = CliRunner().invoke(app, [
            "probe", "identify", "--project", str(host), "--probe-serial", SERIAL, "--format", "json",
            *(part for i in ids for part in ("--jlink-ended", i))])
        said = json.loads(out.stdout)
        assert len(said["data"]["jlinkEnded"]["cleared"]) == cleared, said
        assert ("flash.jlink-still-running" in [i["code"] for i in said["issues"]]) is refused
        assert bool(started) is not refused


@posix
def test_after_a_wrapper_that_counts_nothing(tmp_path):
    """With real programs: tan is killed, the write ends well, and nothing on this PC proves that."""
    flash = Flash(tmp_path)
    (tmp_path / "usb").touch()
    wrapper = tmp_path / "JLinkExe"
    wrapper.write_text(wrapper.read_text(encoding="utf-8").replace(COUNT, ""), encoding="utf-8")

    def probe(*args):
        flash.env["TAN_TEST_ARGS"] = " ".join(args)
        out, _err = _command(flash, "probe", "probe", 0).communicate(timeout=WAIT_S)
        return json.loads(out)

    def refusal(*args):
        """Without the J-Link of another test, which this PC can have too."""
        said = []
        until(lambda: said.append(probe(*args)) or "a J-Link runs on this PC" not in json.dumps(
            said[-1]), "the end of other J-Links")
        return said[-1]

    flash.start(start_new_session=True).half()
    flash.tan.kill()
    flash.tan.wait(WAIT_S)
    flash.go()
    until(lambda: (tmp_path / "done").exists() and jd.session_runs(flash.session) is jd.Runs.UNKNOWN, "the end")
    (issue,) = [i for i in refusal()["issues"] if i["code"] == "flash.jlink-still-running"]
    wanted = _ids(issue["message"])
    said = refusal("--jlink-ended", *wanted)
    assert said["exitCode"] == 0 and [r["id"] for r in said["data"]["jlinkEnded"]["cleared"]] == wanted
    assert probe()["exitCode"] == 0
    # The unfinished write is still there for the next flash, which asks nothing about J-Link now.
    (record,) = [r for r in backup.read_store(flash.state / "tan" / "flash-backups")[0]]
    assert record.state == backup.OPEN
    code, again = flash.again()
    assert code == 0, again


@posix
def test_after_a_flash_that_was_killed_before_its_j_link(tmp_path):
    """With real programs, and a wrapper: tan had noted the start, but nothing was started."""
    flash = Flash(tmp_path)
    for name in ("usb", "dies-before-start"):
        (tmp_path / name).touch()
    flash.start(start_new_session=True)
    flash.tan.wait(WAIT_S)
    assert (flash.session / "started").exists() and "write" not in flash.kinds(), flash.said()

    def probe(wanted):
        """Again while the J-Link of another test, which this PC can have too, is in the way."""
        said = []
        flash.env["TAN_TEST_ARGS"] = " ".join(f"--jlink-ended {i}" for i in wanted)
        end = time.monotonic() + WAIT_S
        while not said or "a J-Link runs on this PC" in said[-1]:
            assert time.monotonic() < end, said[-1:]
            said.append(_command(flash, "probe", "probe", 0).communicate(timeout=WAIT_S)[0].decode())
        return json.loads(said[-1])

    (issue,) = [i for i in probe([])["issues"] if i["severity"] == "error"]
    assert issue["code"] == "flash.jlink-still-running"
    wanted, before = _ids(issue["message"]), flash.kinds()
    assert len(wanted) == 1 and "identify" not in before
    assert probe(wanted)["exitCode"] == 0 and probe([])["exitCode"] == 0
    assert flash.kinds()[len(before):].count("identify") == 2
