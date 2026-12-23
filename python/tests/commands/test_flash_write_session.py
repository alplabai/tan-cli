# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: what `tan flash` does around its detached write session. The interruptions with
real processes are in `test_flash_detached.py`."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_detached
from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.core import flash_backup as backup
from tan.core.flash_plan import FlashPlan
from tests.commands.test_flash_old_records import _codes, _interrupted, _message, _rerun
from tests.commands.test_flash_sector_guard import JLink, _flash, _records

End, Runs = jd.End, jd.Runs
PLAN = FlashPlan(
    argv=("JLinkExe", "-device", "PART", "-if", "SWD", "-NoGui", "1", "-CommanderScript"),
    ok_message="", jlink_script="loadbin x.bin, 0x0\n")
WHOLE = "Script processing completed.\n"


class _Guard:
    """The part of `SectorGuard` that the write session needs."""

    def __init__(self, tmp_path: Path, env: dict | None = None) -> None:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        self.ctx = SimpleNamespace(
            capture=True, workspace=str(workspace), ctrl_c_in=[], stopped_by=[])
        self.store, self.entry_id, self.report = tmp_path / "state" / "store", "m55", {}
        self.jlink_exe, self.calls = sys.executable, []
        self.probe = SimpleNamespace(env=lambda: env)

    def note_session(self, folder):
        self.calls.append("note")

    def forget_session(self, folder):
        self.calls.append("forget")

    @property
    def folders(self) -> list[Path]:
        return list((self.store.parent / "jlink-sessions").glob("*"))


@pytest.fixture
def slept(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(flash_detached, "CLOSING_S", 2.0)
    monkeypatch.setattr(flash_detached.time, "sleep", waits.append)
    monkeypatch.setattr(flash_cmd, "_probe_guard_refusal", lambda *_a: None)
    return waits


def _result(monkeypatch, end=End.ENDED, **kw):
    def run_write(ticket, _exe, _show):
        ticket.close()
        return jd.WriteResult(end, ticket.folder, WHOLE, returncode=0, pid=7, **kw)

    monkeypatch.setattr(jd, "run_write", run_write)


def test_j_link_gets_the_options_the_folder_and_the_probe_of_the_plan(
        tmp_path, monkeypatch, slept):
    seen = []

    def popen(argv, **kw):
        seen.append((argv, kw))
        raise OSError("not in this test")

    monkeypatch.setattr("tan.commands.jlink_process.subprocess", SimpleNamespace(
        Popen=popen, DEVNULL=subprocess.DEVNULL))
    guard = _Guard(tmp_path, {"TAN_PROBE_USB_PATH": "3-4.3"})
    outcome = flash_detached.execute(PLAN, guard, None)
    assert not outcome.started and "not in this test" in outcome.stderr
    ((argv, kw),) = seen
    assert argv[:-1] == list(PLAN.argv) and argv[-1].endswith("session.jlink")
    assert kw["cwd"] == guard.ctx.workspace and "timeout" not in kw
    assert kw["env"]["TAN_PROBE_USB_PATH"] == "3-4.3"
    assert kw["env"]["JLINK_RUN_MAX_ATTEMPTS"] == "1"
    assert guard.calls == ["note", "forget"]  # it never ran


@pytest.mark.parametrize("kw, waits", [
    ({"by_output": True}, [2.0]), ({"by_output": False}, []),
    ({"by_output": True, "signals": (int(signal.SIGTERM),)}, [])])  # no session follows
def test_only_an_end_that_the_output_shows_needs_a_pause(tmp_path, monkeypatch, slept, kw, waits):
    _result(monkeypatch, **kw)
    guard = _Guard(tmp_path)
    outcome = flash_detached.execute(PLAN, guard, None)
    assert outcome.success and outcome.ended is True and slept == waits
    assert guard.calls == ["note", "forget"]


def test_without_a_proven_end_the_folder_stays_and_the_reason_is_said(
        tmp_path, monkeypatch, slept, capsys):
    _result(monkeypatch, End.UNPROVEN, look_error="PermissionError: no")
    guard = _Guard(tmp_path)
    outcome = flash_detached.execute(PLAN, guard, None)
    assert outcome.ended is False and guard.calls == ["note"] and len(guard.folders) == 1
    assert "tan could not check whether J-Link has ended (PermissionError: no)" in (
        capsys.readouterr().err)
    assert guard.report["jlink"]["session"]["lookError"] == "PermissionError: no"


def test_a_record_that_cannot_be_changed_starts_nothing(tmp_path, monkeypatch, slept):
    guard = _Guard(tmp_path)

    def note_session(_folder):
        raise backup.StoreError("full")

    guard.note_session = note_session
    monkeypatch.setattr(jd, "run_write", lambda *_a: pytest.fail("a start without a record"))
    outcome = flash_detached.execute(PLAN, guard, None)
    assert not outcome.started and "full" in outcome.stderr and guard.folders == []


def test_the_output_is_shown_while_it_grows(tmp_path, capsys):
    follow = flash_detached.Follow(tmp_path)
    follow.show()  # no file yet
    out = tmp_path / "stdout.log"
    out.write_bytes(b"one\r\ntwo \xc3")  # half of a character
    follow.show()
    with open(out, "ab") as fh:
        fh.write(b"\xa4\n")
    follow.show()
    follow.show()
    assert capsys.readouterr().err == "one\ntwo \u00e4\n"


def test_only_ended_sessions_that_no_record_names_are_deleted(tmp_path):
    sessions = tmp_path / "jlink-sessions"
    for name in ("jlink-ended", "jlink-named", "jlink-open", "other"):
        (sessions / name).mkdir(parents=True)
        if name != "jlink-open":
            (sessions / name / "ended.json").touch()
    flash_detached.delete_ended(tmp_path / "store", [str(sessions / "jlink-named"), None])
    assert sorted(p.name for p in sessions.iterdir()) == ["jlink-named", "jlink-open", "other"]


# ── the verdict of the whole command ────────────────────────────────────────


def _ran(monkeypatch, change):
    """The write session of the test double, but `change` replaces parts of its result."""
    import dataclasses

    real = jd.run_write
    monkeypatch.setattr(
        jd, "run_write", lambda *a, **k: dataclasses.replace(real(*a, **k), **change))


def test_a_look_error_is_the_reason_that_the_user_sees(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    _ran(monkeypatch, {"end": End.UNPROVEN, "look_error": "OSError: broken"})
    out = _flash(tmp_path, monkeypatch)
    jlink = out[1]["entries"][0]["jlink"]
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert jlink["failedWrite"]["reason"] == (
        "tan could not check whether J-Link has ended (OSError: broken)")
    (record,) = _records()
    assert record.jlink_may_run and Path(record.session).is_dir()


def test_a_write_that_ran_twice_is_not_good(tmp_path, monkeypatch):
    JLink(monkeypatch)
    _ran(monkeypatch, {"stderr": "TAN_JLINK_STARTS=2\n"})
    out = _flash(tmp_path, monkeypatch)
    facts = out[1]["entries"][0]["jlink"]["haltBeforeWrite"]
    assert out[0] == 1 and facts["written"] == "unknown"


def test_a_busy_probe_after_the_write_is_explained(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    real = flash_cmd._spawn_jlink

    def spawn(argv, script, *a, **k):
        outcome = real(argv, script, *a, **k)
        if fake.kinds[-1] in ("read", "write"):
            return outcome
        return flash_cmd._Outcome(False, (
            "SEGGER J-Link Commander V9.99\nConnecting to J-Link via USB...FAILED: Cannot connect "
            f"to the probe/programmer.\n{WHOLE}"), "", 1)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    out = _flash(tmp_path, monkeypatch)
    (issue,) = [i for i in out[2] if i.code == "flash.probe-busy"]
    assert "The J-Link of this flash may still be closing." in issue.message
    assert fake.kinds.count("write") == 1


# ── the next tan ────────────────────────────────────────────────────────────


@pytest.fixture
def killed(tmp_path, monkeypatch):
    """`(board, its record)` of a tan that was killed during the write."""
    board, _data = _interrupted(tmp_path, monkeypatch)
    (record,) = _records()
    return board, record


@pytest.mark.parametrize("runs, code", [
    (Runs.YES, "flash.jlink-still-running"), (Runs.UNKNOWN, "flash.jlink-still-running")])
def test_the_session_decides_and_not_the_process_list(
        tmp_path, monkeypatch, killed, runs, code):
    board, record = killed
    monkeypatch.setattr(jd, "session_runs", lambda _folder: runs)
    fake, out = _rerun(tmp_path, monkeypatch, board, "restore" if runs is Runs.YES else None)
    assert _codes(out) == [code] and fake.scripts == [] and _records() == [record]
    assert ("--old-data" in _message(out)) is (runs is Runs.UNKNOWN)  # it is a question


def test_an_ended_session_leaves_its_output_as_a_transcript(tmp_path, monkeypatch, killed):
    board, record = killed
    Path(record.session, "stderr.log").write_text("the last words\n", encoding="utf-8")
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore")
    (earlier,) = out[1]["entries"][0]["jlink"]["earlierWrites"]
    assert earlier["folder"] == str(record.path)
    assert "the last words" in Path(earlier["transcriptPath"]).read_text(encoding="utf-8")
    assert not Path(record.session).exists()


def test_the_folder_stays_when_its_output_cannot_be_kept(tmp_path, monkeypatch, killed):
    board, record = killed
    monkeypatch.setattr(flash_cmd, "_save_session_log", lambda *_a: {"transcriptPath": None})
    _rerun(tmp_path, monkeypatch, board, "restore")
    assert Path(record.session).is_dir()


def test_the_record_names_its_session(tmp_path, killed):
    _board, record = killed
    manifest = record.path / "manifest.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["session"] == record.session
    assert backup.set_jlink_may_run(record, True).session == record.session
    assert backup.set_jlink_may_run(record, False).session is None
    assert "session" not in json.loads(manifest.read_text(encoding="utf-8"))
    assert _records()[0].session is None


# ── what tan remembers of the programs ──────────────────────────────────────


def test_a_program_that_lost_its_marker_still_counts(tmp_path, monkeypatch):
    seen, alive = [[41, 42]], {41: "a", 42: "b"}
    monkeypatch.setattr(pt, "marked_pids", lambda _run_id: seen[0])
    monkeypatch.setattr(pt, "start_time", alive.get)
    looks = jd._Looks(tmp_path, "run")
    assert looks.marked() == [41, 42]
    seen[0] = []
    assert looks.marked() == [41, 42] and looks.judge(False, True, 0) is Runs.YES
    alive[42] = "c"  # another program has the number now
    assert looks.marked() == [41]
    seen[0] = None  # the list cannot be read any more, but this one can
    assert looks.marked() == [41]
    del alive[41]
    assert looks.marked() is None and looks.judge(False, True, 0) is Runs.UNKNOWN


@pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")
def test_the_start_time_of_a_program():
    assert pt.start_time(os.getpid()) == pt.start_time(os.getpid()) is not None
    assert pt.start_time(2**22 + 1) is None
