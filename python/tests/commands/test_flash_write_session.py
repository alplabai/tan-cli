# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: what `tan flash` does around its detached write session. The interruptions with
real processes are in `test_flash_detached.py`."""
from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_detached
from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.commands.flash_sessions import Sessions
from tan.core import flash_backup as backup
from tan.core.flash_plan import FlashPlan
from tests.commands import jlink_double
from tests.commands.test_flash_old_records import ON_C, _codes, _interrupted, _message, _rerun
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
            capture=True, workspace=str(workspace), ctrl_c_in=[], stopped_by=[], sessions=Sessions(),
            build_root=None)
        self.store, self.entry_id, self.report = tmp_path / "state" / "store", "m55", {}
        self.jlink_exe, self.calls = sys.executable, []
        self.probe = SimpleNamespace(
            env=lambda: env, serial_seen=None, snapshot=(),
            selection=SimpleNamespace(serial=None, usb_path=None))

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


def _waited(tmp_path, monkeypatch, looks, notes):
    """A J-Link behind a wrapper that has ended. `looks`: what each look says, and the time that it takes.
    `notes`: the time that each note on the disk takes. Returns the result, the clock and the notes."""
    clock, written, looks = [100.0], [], iter(looks)
    ticket = jd.open_session(tmp_path / "sessions", "r\n")
    ticket.clock = lambda: clock[0]
    ticket.close()

    def judge(*_a):
        says, takes = next(looks)
        clock[0] += takes
        return says

    def record(path, _data):
        written.append(path.name)
        clock[0] += notes

    monkeypatch.setattr(jd, "_record", record)
    monkeypatch.setattr(jd, "_STEP_S", 0)
    monkeypatch.setattr(jd, "_DOUBT_S", 0)
    running = jd.Running(ticket, SimpleNamespace(poll=lambda: 0, pid=7), True)
    monkeypatch.setattr(running._looks, "judge", judge)
    return running.wait([]), clock[0], written


def test_the_end_is_the_moment_of_the_proof_and_not_of_the_notes(tmp_path, monkeypatch):
    result, now, written = _waited(tmp_path, monkeypatch, [(Runs.NO, 0.25)], notes=5.0)
    assert result.end is End.ENDED and result.ended_at == 100.25
    assert now == 110.25 and written == ["exited.json", "ended.json"]


def test_a_j_link_that_outlives_its_wrapper_ends_with_the_proof(tmp_path, monkeypatch):
    """It can still write or reset the board after the end of the wrapper, also during the first note."""
    result, _now, written = _waited(
        tmp_path, monkeypatch, [(Runs.YES, 0.0), (Runs.NO, 0.0)], notes=5.0)
    assert result.ended_at == 105.0 and written == ["exited.json", "ended.json"]


def test_an_end_without_a_proof_has_no_time(tmp_path, monkeypatch):
    result, _now, written = _waited(tmp_path, monkeypatch, [(Runs.UNKNOWN, 0.0)], notes=5.0)
    assert result.end is End.UNPROVEN and result.ended_at is None and written == ["exited.json"]


def test_the_end_of_the_write_is_noted_before_the_pause(tmp_path, monkeypatch, slept):
    clock = [100.0]
    monkeypatch.setattr(flash_cmd, "_now", lambda: clock[0])
    monkeypatch.setattr(flash_detached.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    _result(monkeypatch, by_output=True, ended_at=100.0)
    outcome = flash_detached.execute(PLAN, _Guard(tmp_path), None)
    assert clock == [102.0] and outcome.ended_at == 100.0


def test_without_a_proven_end_the_folder_stays_and_the_reason_is_said(
        tmp_path, monkeypatch, slept, capsys):
    _result(monkeypatch, End.UNPROVEN, look_error="PermissionError: no")
    guard = _Guard(tmp_path)
    outcome = flash_detached.execute(PLAN, guard, None)
    assert outcome.ended_at is None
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


def test_a_character_that_the_console_does_not_know_loses_no_output(tmp_path, monkeypatch):
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(raw, encoding="cp1252", newline=""))
    (tmp_path / "stdout.log").write_bytes("one \u2713\n".encode())
    (tmp_path / "stderr.log").write_bytes(b"two\n")
    flash_detached.Follow(tmp_path).show()
    assert raw.getvalue() == b"one ?\ntwo\n"


def test_only_old_ended_sessions_that_no_record_names_are_deleted(tmp_path, monkeypatch):
    """Ended: J-Link's end is proven, by a note of tan or by the session itself."""
    sessions, runs = tmp_path / "jlink-sessions", {
        "jlink-ended": Runs.NO, "jlink-named": Runs.NO, "jlink-young": Runs.NO,
        "jlink-runs": Runs.YES, "jlink-unknown": Runs.UNKNOWN, "jlink-never": Runs.UNKNOWN,
        "other": Runs.NO}
    for name in runs:
        (sessions / name).mkdir(parents=True)
        if name != "jlink-never":
            (sessions / name / "started").touch()
        if name != "jlink-young":
            old = time.time() - flash_detached.MIN_AGE_S - 60
            os.utime(sessions / name, (old, old))
    monkeypatch.setattr(jd, "session_runs", lambda folder: runs[Path(folder).name])
    flash_detached.delete_ended(tmp_path / "store", [str(sessions / "jlink-named"), None])
    assert sorted(p.name for p in sessions.iterdir()) == [
        "jlink-named", "jlink-runs", "jlink-unknown", "jlink-young", "other"]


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
    real = jlink_double.now()

    def spawn(argv, script, *a, **k):
        outcome = real(argv, script, *a, **k)
        if fake.kinds[-1] in ("read", "write"):
            return outcome
        return flash_cmd._Outcome(False, (
            "SEGGER J-Link Commander V9.99\nConnecting to J-Link via USB...FAILED: Cannot connect "
            f"to the probe/programmer.\n{WHOLE}"), "", 1)

    jlink_double.put(monkeypatch, spawn)
    out = _flash(tmp_path, monkeypatch)
    (issue,) = [i for i in out[2] if i.code == "flash.probe-busy"]
    assert "The J-Link of this flash may still be closing." in issue.message
    assert fake.kinds.count("write") == 1


BUSY = ("SEGGER J-Link Commander V9.99\nConnecting to J-Link via USB...FAILED: Cannot connect to "
        f"the probe/programmer.\n{WHOLE}")


def test_a_busy_probe_before_the_write_has_another_reason(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    jlink_double.put(monkeypatch, lambda *_a, **_k: flash_cmd._Outcome(False, BUSY, "", 1))
    out = _flash(tmp_path, monkeypatch)
    (issue,) = [i for i in out[2] if i.code == "flash.probe-busy"]
    assert "another program seems to use the J-Link probe" in issue.message and fake.kinds == []
    assert "The J-Link of this flash" not in issue.message


def test_a_good_repeat_clears_the_warning_about_a_busy_probe():
    from tan.commands import flash_read_session as reads

    outcomes = [flash_cmd._Outcome(False, BUSY, "", 1), flash_cmd._Outcome(True, WHOLE, "", 0)]
    block: dict = {}
    for want in ({"probeBusy": reads.HALT}, {}):
        reads.repeated(lambda: outcomes.pop(0), reads.HALT, "exit\n",
                       SimpleNamespace(sessions=Sessions(), build_root=None), "e", block)
        assert block == want


def test_a_good_repeat_of_another_session_keeps_the_warning():
    from tan.commands import flash_read_session as reads

    block = {"probeBusy": reads.BOOT}
    reads.repeated(lambda: flash_cmd._Outcome(True, WHOLE, "", 0), reads.READ_BACK, "exit\n",
                   SimpleNamespace(sessions=Sessions(), build_root=None), "e", block)
    assert block == {"probeBusy": reads.BOOT}


def test_old_data_is_restored_when_a_signal_follows_a_good_write(tmp_path, monkeypatch, killed):
    board, _record = killed
    from tests.commands.test_flash_interrupt import _press

    fake = JLink(monkeypatch, board=board, before=_press(1, number=signal.SIGTERM))
    _fake, out = _rerun(tmp_path, monkeypatch, board, "restore", fake=fake)
    data = out[1]["entries"][0]["jlink"]["oldData"]
    assert out[1]["interrupted"] == "SIGTERM" and fake.kinds == ["read", "write"]
    assert data["restored"] is True and data["checked"] is False


# ── a tan that ends beside its write session ────────────────────────────────


@pytest.fixture
def no_list(monkeypatch):
    """As behind a wrapper on another PC: nobody can say whether a J-Link runs."""
    monkeypatch.setattr("tan.commands.jlink_running.running", lambda _exe=None: None)


@pytest.mark.parametrize("when, kinds, written", [
    ("boot", ["read", "write", "boot"], True), ("compare", ["read", "write", "boot", "compare"], True),
    ("read", ["read"], False)])
def test_only_a_write_without_a_proven_end_is_a_question(
        tmp_path, monkeypatch, no_list, when, kinds, written):
    """R1 of the review: tan is killed in a session that reads. The write has ended, or never was."""
    fake = JLink(monkeypatch)

    def before(_n, _script, _board):
        if fake.kinds[-1] == when:
            raise KeyboardInterrupt

    fake.before = before
    with pytest.raises(KeyboardInterrupt):
        _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    assert fake.kinds == kinds
    assert [(r.session, r.write_ended, r.jlink_may_run) for r in _records()] == (
        [(None, True, True)] if written else [])
    again, out = _rerun(tmp_path, monkeypatch, fake.board)
    assert out[0] == 0 and _codes(out) == [] and again.kinds.count("write") == 1


def test_no_mark_before_the_session_is_named(tmp_path, monkeypatch, no_list):
    """The look at the probe right before the write is cut off."""
    fake = JLink(monkeypatch)
    seen = []

    def rest(*_a):
        seen.extend(_records())
        if seen:
            raise KeyboardInterrupt
        return True

    with monkeypatch.context() as patch:
        patch.setattr(flash_detached.jlink_notes, "rest", rest)
        with pytest.raises(KeyboardInterrupt):
            _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)
    (record,) = _records()
    assert not record.jlink_may_run and record.session is None and "write" not in fake.kinds
    assert _rerun(tmp_path, monkeypatch, fake.board)[1][0] == 0


def test_the_mark_and_the_name_of_the_session_come_in_one_step(tmp_path, killed):
    _board, record = killed
    ended = backup.set_session(record, None)
    assert (ended.jlink_may_run, ended.session, ended.write_ended) == (True, None, True)
    assert _records()[0] == ended
    again = backup.set_session(ended, "/new")
    assert (again.jlink_may_run, again.session, again.write_ended) == (True, "/new", False)


# ── the next tan ────────────────────────────────────────────────────────────


@pytest.fixture
def killed(tmp_path, monkeypatch):
    """`(board, its record)` of a tan that was killed during the write."""
    monkeypatch.setattr("tan.commands.jlink_running.running", lambda _exe=None: False)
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


@pytest.mark.parametrize("reads", [True, False])
def test_the_code_of_a_crash_behind_a_script_proves_only_the_end_of_a_read(tmp_path, reads):
    """So a crashed read-back is still repeated once, also after a write that failed."""
    (tmp_path / "stdout.log").write_text("SEGGER J-Link Commander V10.16\nJ-Link>connect\n")
    looks = jd._Looks(tmp_path, "run", reads)
    assert looks.proves_the_end(139) is reads
    for code in (255, 137, None):  # a broken connection, SIGKILL, and nobody saw it
        assert not looks.proves_the_end(code)


@pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")
def test_the_start_time_of_a_program():
    assert pt.start_time(os.getpid()) == pt.start_time(os.getpid()) is not None
    assert pt.start_time(2**22 + 1) is None
