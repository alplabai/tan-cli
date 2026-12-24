# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: does a J-Link that was started detached still run? Any tan can ask, at any time."""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import signal
import sys
import threading
from pathlib import Path

import pytest

from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_token, system_identity
from tests.commands.detached_jlink import (  # noqa: F401 -- `write` is a fixture
    HERE, PYTHON, WAIT_S, End, Runs, new_ticket, posix, run_write, sees_all, waited, write,
)


def test_a_session_that_was_never_started(tmp_path, monkeypatch):
    ticket = jd.open_session(tmp_path, "r\n")
    assert jd.session_runs(ticket.folder) is Runs.YES  # a tan is about to start it
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.NO
    monkeypatch.setattr(jlink_token, "held", lambda _path: None)
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def test_a_start_without_a_record_is_not_called_ended(tmp_path):
    """tan was killed right after the start, and J-Link printed nothing."""
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.use("wrapper")
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def _played(tmp_path, out: str, err: str = "", code: int | None = 0,
            direct: bool | None = False) -> Path:
    """The folder of a session that is over and whose end no tan has seen."""
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.use("wrapper")
    ticket.close()
    # `None`: tan was stopped before it could say so
    (ticket.folder / "started").write_text(json.dumps(
        {"direct": direct} if direct is not None else {}))
    (ticket.folder / "stdout.log").write_bytes(out.encode())
    (ticket.folder / "stderr.log").write_bytes(err.encode())
    if code is not None:
        (ticket.folder / "exited.json").write_text(json.dumps({"returncode": code}))
    return ticket.folder


@pytest.mark.parametrize("lost", ["session.json", "stdout.log"])
def test_a_folder_with_a_missing_file_is_not_called_ended(tmp_path, lost):
    folder = _played(tmp_path, "Script processing completed.\n")
    assert jd.session_runs(folder) is Runs.NO
    (folder / lost).unlink()
    assert jd.session_runs(folder) is Runs.UNKNOWN


#: Every recorded session of the real J-Link that came to its end.
RECORDED = sorted(path for path in (HERE.parents[1] / "fixtures").glob("**/*.txt")
                  if "jlink" in str(path.relative_to(HERE.parents[1])) and path.read_text(
                      encoding="utf-8").rstrip().endswith("Script processing completed."))


def test_there_are_recorded_sessions_with_a_write():
    assert len(RECORDED) > 30 and any("flowd_write" in path.name for path in RECORDED)


@pytest.mark.parametrize("path", RECORDED, ids=lambda path: f"{path.parent.name}-{path.stem}")
def test_a_recorded_session_is_known_to_have_ended(tmp_path, path):
    """Plain and behind the wrapper. An end that no tan saw (`None`) is proven only by the count of
    the wrapper."""
    out = path.read_text(encoding="utf-8")
    for err in ("", "wrapper: using a port\nTAN_JLINK_STARTS=1\n"):
        for code in (0, 1, None):
            folder = _played(tmp_path, out.replace("\n", "\r\n"), err, code)
            assert jd.session_runs(folder) is (
                Runs.NO if err or code is not None else Runs.UNKNOWN), (err, code)


@pytest.mark.parametrize("out, err, code, runs", [
    ("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", 255, Runs.UNKNOWN),
    # Whose crash this is, that of J-Link or of its wrapper, is not known.
    *[("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", code, Runs.UNKNOWN)
      for code in (-11, -13, 139, 141, 0xC0000005, 0xC0000005 - (1 << 32))],
    # The last line is no proof when the wrapper did not see the end of J-Link: ssh lost its
    # connection (255), or something ended the wrapper. Its own count is one.
    *[("Script processing completed.\n", "", code, Runs.UNKNOWN)
      for code in (-11, 141, 0xC0000005, 255, 130, 2, None)],
    *[("Script processing completed.\n", "TAN_JLINK_STARTS=1\n", code, Runs.NO)
      for code in (-11, 141, 0xC0000005, 0, 1, None)],
    *[("Script processing completed.\n", "", code, Runs.NO) for code in (0, 1)],
    # J-Link never ran.
    ("", "sh: JLinkExe: not found\n", 127, Runs.NO),
    ("SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "", None, Runs.UNKNOWN),
    ("Script processing completed.\n", "TAN_JLINK_STARTS=2\n", 0, Runs.UNKNOWN),
    ("", "", 0, Runs.UNKNOWN),
])
def test_what_the_output_proves(tmp_path, out, err, code, runs):
    assert jd.session_runs(_played(tmp_path, out, err, code)) is runs


@pytest.mark.parametrize("direct", [False, True])
def test_a_process_list_that_cannot_be_read_is_no_proof(tmp_path, monkeypatch, direct):
    folder = _played(tmp_path, "Script processing completed.\n", direct=direct)
    monkeypatch.setattr(pt, "marked_pids", lambda _run_id: None)
    assert jd.session_runs(folder) is Runs.UNKNOWN
    monkeypatch.setattr(pt, "marked_pids", lambda _run_id: [1])  # a helper that J-Link started
    assert jd.session_runs(folder) is Runs.YES


#: In the middle of the work, and at the end.
CUT, WHOLE = "SEGGER J-Link Commander V9.99\nJ-Link>connect\n", "Script processing completed.\n"


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("code", [None, 0, 255, -11, 0xC0000005])
@pytest.mark.parametrize("out, direct, runs", [
    (CUT, True, Runs.NO), (WHOLE, True, Runs.NO), (CUT, False, Runs.UNKNOWN),
    (WHOLE, False, None), (CUT, None, Runs.UNKNOWN), (WHOLE, None, None)])
def test_only_j_link_itself_ends_without_its_last_line(tmp_path, out, direct, runs, code,
                                                       restarted):
    folder = _played(tmp_path, out, "", code, direct)
    if restarted:
        if system_identity.current()["host"] is None:
            pytest.skip("this system has no ID")
        _system(folder, boot="another", pids="another")
    wanted = runs or (Runs.NO if code == 0 else Runs.UNKNOWN)  # `None`: the code decides
    assert jd.session_runs(folder) is wanted


#: A real program of this system that a test may copy: it runs a command line.
SHELL = Path(os.environ.get("SystemRoot", "/"), *(
    ("System32", "cmd.exe") if os.name == "nt" else ("bin", "sh")))
NAME = "JLink.exe" if os.name == "nt" else "JLinkExe"


def test_what_counts_as_j_link_itself(tmp_path, monkeypatch):
    monkeypatch.delenv("TAN_JLINK_WRAPPER", raising=False)
    real, script = tmp_path / NAME, tmp_path / "script" / NAME
    shutil.copy(SHELL, real)
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    other = shutil.copy(SHELL, tmp_path / f"wrapper{real.suffix}")
    assert jd.is_jlink_itself(str(real))
    for no in (script, other, tmp_path / "missing" / NAME, tmp_path, NAME):
        assert not jd.is_jlink_itself(str(no)), no
    if os.name != "nt":
        (tmp_path / "link").symlink_to(real)
        (tmp_path / "links").mkdir()
        (tmp_path / "links" / NAME).symlink_to(other)
        assert jd.is_jlink_itself(str(tmp_path / "link"))
        assert not jd.is_jlink_itself(str(tmp_path / "links" / NAME))
    monkeypatch.setenv("TAN_JLINK_WRAPPER", str(other))
    assert jd.is_jlink_itself(str(real))
    monkeypatch.setenv("TAN_JLINK_WRAPPER", str(real))
    assert not jd.is_jlink_itself(str(real))


@pytest.mark.parametrize("name, end, runs", [
    (NAME, End.ENDED, Runs.NO),
    ("wrapper.exe" if os.name == "nt" else "wrapper", End.UNPROVEN, Runs.UNKNOWN)])
def test_a_crash_of_the_started_program(tmp_path, monkeypatch, name, end, runs):
    monkeypatch.delenv("TAN_JLINK_WRAPPER", raising=False)
    monkeypatch.setattr(jd, "_DOUBT_S", 0.3)
    shutil.copy(SHELL, tmp_path / name)
    ticket = jd.open_session(tmp_path / "sessions", "r\n")
    ticket.argv[:] = [name, "/c", "exit -1073741819"] if os.name == "nt" else [
        name, "-c", "ulimit -c 0; kill -SEGV $$"]
    result = run_write(ticket, str(tmp_path / name))
    assert result.end is end and result.returncode in (0xC0000005, -signal.SIGSEGV)
    (ticket.folder / "ended.json").unlink(missing_ok=True)
    assert jd.session_runs(ticket.folder) is runs


@sees_all
def test_proc_that_cannot_be_listed(write, monkeypatch):
    def refused(_path):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(jd, "_DOUBT_S", 0.3)
    monkeypatch.setattr(pt.os, "listdir", refused)
    assert pt.marked_pids("x") is None
    write.go()
    assert run_write(new_ticket(write), PYTHON).end is End.UNPROVEN
    monkeypatch.undo()
    monkeypatch.setattr(pt, "SEES_ALL", False)
    assert pt.marked_pids("x") is None


def _system(folder: Path, **changes) -> None:
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    session["system"].update(changes)
    (folder / "session.json").write_text(json.dumps(session), encoding="utf-8")


@pytest.mark.parametrize("change", [
    {"os": "another"}, {"host": "another"}, {"host": None}, {"boot": None},
    {"pids": "pid:[1]"}, {"host": "another", "boot": "another"}])
def test_a_session_of_another_system_is_never_called_ended(tmp_path, change):
    folder = _played(tmp_path, "Script processing completed.\n")
    never = jd.open_session(tmp_path, "r\n")
    never.close()
    for one in (folder, never.folder):
        assert jd.session_runs(one) is Runs.NO
        _system(one, **change)
        assert jd.session_runs(one) is Runs.UNKNOWN


def test_after_a_restart_the_file_must_still_be_readable(tmp_path, monkeypatch):
    folder = _played(tmp_path, CUT, code=None, direct=True)
    _system(folder, boot="another", pids="another")
    if system_identity.current()["host"] is None:
        pytest.skip("this system has no ID")
    assert jd.session_runs(folder) is Runs.NO
    monkeypatch.setattr(jlink_token, "held", lambda _path: None)
    assert jd.session_runs(folder) is Runs.UNKNOWN


def test_a_held_file_is_yes_on_every_system(tmp_path):
    ticket = jd.open_session(tmp_path, "r\n")
    _system(ticket.folder, host="another", boot="another")
    assert jd.session_runs(ticket.folder) is Runs.YES
    (ticket.folder / "session.json").unlink()
    ticket.use("wrapper")
    assert jd.session_runs(ticket.folder) is Runs.YES
    ticket.close()
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def test_a_session_in_the_making_is_left_alone(tmp_path, monkeypatch):
    """Another tan has made `stdout.log`, but may not have locked it yet."""
    (tmp_path / "stdout.log").touch()
    looks = []
    monkeypatch.setattr(jlink_token, "held", lambda path: looks.append(path) or False)
    assert jd.session_runs(tmp_path) is Runs.UNKNOWN
    assert looks == []


@posix
def test_a_look_while_the_session_is_made(tmp_path, monkeypatch):
    """The order that gave a wrong "no": the file is made, the other tan takes its first look, the
    file is locked and the session is ready, the other tan looks on."""
    import fcntl

    looked, made, first, answers = threading.Event(), threading.Event(), [], []
    looker = threading.Thread(daemon=True, target=lambda: answers.append(
        jd.session_runs(next(tmp_path.glob("jlink-*")))))

    def pausing(look):
        def paused(*args):
            got = look(*args)
            if threading.current_thread() is looker and not looked.is_set():
                first.append(look.__name__)
                looked.set()
                made.wait(WAIT_S)
            return got
        return paused

    def flock(fd, how, real=fcntl.flock):
        if how & fcntl.LOCK_EX and looker.ident is None:
            looker.start()
            assert looked.wait(WAIT_S)
        real(fd, how)

    monkeypatch.setattr(fcntl, "flock", flock)
    monkeypatch.setattr(jlink_token, "held", pausing(jlink_token.held))
    monkeypatch.setattr(jd, "_read", pausing(jd._read))
    ticket = jd.open_session(tmp_path, "r\n")
    made.set()
    looker.join(WAIT_S)
    assert (first, answers) == (["_read"], [Runs.UNKNOWN])
    assert jd.session_runs(ticket.folder) is Runs.YES
    ticket.close()


@pytest.mark.parametrize("module, look", [
    (pt, "marked_pids"), (jlink_token, "held"), (jd, "session_end")])
def test_an_error_of_tan_means_that_it_cannot_tell(tmp_path, monkeypatch, module, look):
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.argv[:] = [PYTHON, "-c", "print('Script processing completed.')"]
    monkeypatch.setattr(jd, "_DOUBT_S", 0.3)

    def broken(*_args):
        raise TypeError("a defect of tan")

    monkeypatch.setattr(module, look, broken)
    assert run_write(ticket, PYTHON).end is End.UNPROVEN
    assert jd.session_runs(ticket.folder) is Runs.UNKNOWN


def test_the_end_that_tan_saw_stays_known(write):
    write.go()
    running = jd.start(new_ticket(write), PYTHON)
    assert waited(running).end is End.ENDED
    _system(running.folder, host="another")
    (running.folder / "stdout.log").unlink()
    assert jd.session_runs(running.folder) is Runs.NO


@pytest.mark.skipif(not (os.name == "nt" or os.path.isfile("/etc/machine-id")), reason="no ID")
def test_a_copied_installation_with_another_name_is_another_system(monkeypatch):
    before = system_identity.current()
    if os.name == "nt":
        monkeypatch.setattr(system_identity.socket, "gethostname", lambda: "another")
    else:
        nodename = os.uname_result(("Linux", "another", "", "", ""))
        monkeypatch.setattr(system_identity.os, "uname", lambda: nodename)
    assert system_identity.current()["host"] not in (before["host"], None)


def test_the_system_is_known_and_named_by_no_readable_name(tmp_path):
    import platform

    system = system_identity.current()
    assert system == system_identity.current()
    assert re.fullmatch("[0-9a-f]{32}", system["boot"]) and system_identity.same(system, system)
    for part in (system["host"], system["pids"]):
        assert part is None or re.fullmatch("[0-9a-f]{32}", part)
    assert (system["pids"] is not None) == sys.platform.startswith("linux")
    unknown = {**system, "boot": None}
    assert not system_identity.same(unknown, unknown)
    ticket = jd.open_session(tmp_path, "r\n")
    ticket.close()
    text = (ticket.folder / "session.json").read_text(encoding="utf-8")
    assert json.loads(text)["system"] == system
    assert platform.node() not in text
    if os.path.isfile("/etc/machine-id"):
        assert not Path("/etc/machine-id").read_text().strip() or Path(
            "/etc/machine-id").read_text().strip() not in text


def test_nothing_starts_where_files_cannot_be_locked(tmp_path, monkeypatch):
    monkeypatch.setattr(jlink_token, "held", lambda _path: False)
    with pytest.raises(OSError, match="cannot lock"):
        jd.open_session(tmp_path, "r\n")


def test_two_looks_at_the_same_time_do_not_see_each_other(tmp_path):
    path = str(tmp_path / "log")
    os.close(jlink_token.take(path))
    if os.name == "nt":
        import ctypes

        handle, _ = jlink_token._open_windows(path, 0x80000000, 1 | 4, 3)
        assert handle and jlink_token.held(path) is False
        ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(handle))
    else:
        import fcntl

        with open(path, "rb") as other:
            fcntl.flock(other, fcntl.LOCK_SH)
            assert jlink_token.held(path) is False
