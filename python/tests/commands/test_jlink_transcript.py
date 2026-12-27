# SPDX-License-Identifier: Apache-2.0
"""The two ways in which tan keeps a J-Link transcript (tan-cli#1693). Customers can see the differences, so
each one is fixed here: which old files go, what a failed write leaves, and the text itself."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd as fc
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Judged, Sessions
from tan.core import jlink_session as js

DAY = 24 * 3600.0


def _old_files(folder, count, age_s):
    folder.mkdir()
    for n in range(count):
        path = folder / f"p-20260101T0000{n:02d}Z.log"
        path.write_text("old", encoding="utf-8")
        os.utime(path, (path.stat().st_atime, path.stat().st_mtime - age_s))
    return str(folder / "p-20260102T000000Z.log")


@pytest.mark.parametrize("write, age_s, left", [
    (fc._write_transcript, 0, 10), (fc._write_transcript, 2 * DAY, 10),
    # One for the whole run can belong to a command that still runs.
    (jr._create, 0, 13), (jr._create, 2 * DAY, 10)])
def test_which_old_files_go(tmp_path, write, age_s, left):
    path = _old_files(tmp_path / "logs", 12, age_s)
    assert write(path, "new") == path
    names = sorted(os.listdir(tmp_path / "logs"))
    assert len(names) == left and names[-1] == os.path.basename(path)


@pytest.mark.parametrize("write", [fc._write_transcript, jr._create])
def test_the_number_that_stays_is_one_setting(tmp_path, monkeypatch, write):
    monkeypatch.setattr(fc, "_LOG_KEEP", 3)
    write(_old_files(tmp_path / "logs", 6, 2 * DAY), "new")
    assert len(os.listdir(tmp_path / "logs")) == 3


@pytest.mark.parametrize("write", [fc._write_transcript, jr._create])
def test_a_name_that_is_taken(tmp_path, write):
    path = str(tmp_path / "logs" / "p-20260101T000000Z.log")
    assert [write(path, str(n)) for n in range(3)] == [
        path, f"{path[:-4]}-1.log", f"{path[:-4]}-2.log"]
    with open(path, encoding="utf-8") as fh:
        assert fh.read() == "0"
    if os.name == "posix":
        assert os.stat(path).st_mode & 0o777 == 0o600


def test_what_a_failed_write_leaves(tmp_path):
    """The one for a single session appears only when it is complete."""
    path, bad = str(tmp_path / "logs" / "p-20260101T000000Z.log"), "x\ud800"
    with pytest.raises(UnicodeEncodeError):
        fc._write_transcript(path, bad)
    assert os.listdir(tmp_path / "logs") == []
    with pytest.raises(UnicodeEncodeError):
        jr._create(path, bad)
    assert os.listdir(tmp_path / "logs") == [os.path.basename(path)]


def _outcome(**more):
    return SimpleNamespace(**{"stdout": "out", "stderr": "err", "returncode": 1, "started": True,
                              "success": False, **more})


def test_the_text_of_one_session(tmp_path):
    ctx = SimpleNamespace(build_root=str(tmp_path))
    log = fc._save_session_log(ctx, "m55/hp", "halt-check", "connect\nexit\n", _outcome())
    name = os.path.basename(log["transcriptPath"])
    assert name.startswith("alif_mram_jlink-m55_hp-halt-check-") and name.endswith("Z.log")
    with open(log["transcriptPath"], encoding="utf-8", newline="") as fh:
        assert fh.read() == (
            "# tan flash alif_mram_jlink[m55/hp] halt-check session rc=1\n## J-Link Commander script\n"
            "exec DisableAutoUpdateFW\nconnect\nexit\n\n## stdout\nout\n## stderr\nerr\n")
    log = fc._save_session_log(ctx, "m55", "x", "asked", _outcome(script="sent"))
    with open(log["transcriptPath"], encoding="utf-8") as fh:
        assert "\nexec DisableAutoUpdateFW\nsent\n## stdout\n" in fh.read()


def test_the_text_of_a_write(tmp_path):
    report: dict = {}
    fc._flow_d_record(SimpleNamespace(jlink_script="loadbin\n"), _outcome(),
                      SimpleNamespace(build_root=str(tmp_path)), "m55", report, {})
    with open(report["jlink"]["transcriptPath"], encoding="utf-8", newline="") as fh:
        assert fh.read() == (
            "# tan flash alif_mram_jlink[m55] rc=1\n## J-Link Commander script\n"
            "exec DisableAutoUpdateFW\nloadbin\n\n## stdout\nout\n## stderr\nerr\n")


def test_the_text_of_a_run(tmp_path):
    """`tan flash` and the other commands write the same."""
    sessions, found = Sessions(), Judged(js.Outcome.FAILED, None, None, True)
    for script in ("one\n", "two\n"):
        sessions.add("halt check", js.Kind.READ, _outcome(), found, script, str(tmp_path))
    runner = jr.JlinkRunner(None, "tan probe read", jr.transcript_file("probe-read", str(tmp_path)))
    runner._log("read", "one\n", _outcome())
    runner._log("read (retry)", "two\n", _outcome(), "## result\nstopped\n")
    (tmp_path / "flash-logs").mkdir(exist_ok=True)

    def text(first, second, title, more=""):
        return (f"# {title}\n## {first} script (exactly as sent)\nexec DisableAutoUpdateFW\none\n\n"
                "## stdout\nout\n## stderr\nerr\n"
                f"## {second} script (exactly as sent)\nexec DisableAutoUpdateFW\ntwo\n\n"
                f"## stdout\nout\n## stderr\nerr\n{more}")

    with open(sessions.transcript_path, encoding="utf-8", newline="") as fh:
        assert fh.read() == text("halt check", "halt check (try 2)", "tan flash")
    with open(runner.transcript_path, encoding="utf-8", newline="") as fh:
        assert fh.read() == text("read", "read (retry)", "tan probe read", "## result\nstopped\n")
