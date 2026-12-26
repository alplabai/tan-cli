# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash` lists every J-Link start in `data.connection`, and repeats a list of the
probes and the chip ID check by the rules of `jlink_runner`. The board and J-Link are simulated."""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_jlink, flash_listing, flash_stopped
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Sessions, judge
from tan.core import jlink_session as js
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_halted_read import _crash_loop
from tests.commands.test_flash_probe_selection import A, C
from tests.commands.test_flash_read_session import CRASHED, _crash
from tests.commands.test_flash_sector_guard import (
    APP_AT, JLink, _change_before, _codes, _flash, _issue, _jlink, _message,
)
from tests.commands.test_flash_write_guard import ARMED, DP, NO_START, _sessions, _timed_out

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import board_repeat_judge as repeat_judge  # noqa: E402

LIST = "probe check before "
#: Every J-Link start of a flash without an old boot list and without `expect_dpidr`.
NORMAL = [LIST + "flash", LIST + "halt check", "halt check", LIST + "MRAM write", "MRAM write", LIST + "boot check",
          "boot check", LIST + "read-back", "read-back"]
O = flash_cmd._Outcome


def _seen(probe=C):
    return {"probe_kwargs": {"enumerate_probes": lambda: [probe]}}


def _rows(out):
    return [(r["session"], r["attempt"], r["outcome"]) for r in out[1]["connection"]["attempts"]]


def _lists(monkeypatch, outcomes, nth=1, **kw):
    """The lists from the `nth` one on give `outcomes`, then good ones."""
    fake = JLink(monkeypatch, **kw)
    spawn, left, lists = fake._spawn, list(outcomes), []

    def start(argv, script, *a, **k):
        if "ShowEmuList" in script:
            lists.append(script)
            if len(lists) >= nth and left:
                return left.pop(0)
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, start)
    fake.lists = lists
    return fake


# ── the list of the sessions ────────────────────────────────────────────────


def test_a_good_flash_lists_every_start_once(tmp_path, monkeypatch):
    fake = _lists(monkeypatch, [])
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and _rows(out) == [(name, 1, "ok") for name in NORMAL]
    assert len(fake.lists) + len(fake.scripts) == len(NORMAL)  # no other J-Link than before
    connection = out[1]["connection"]
    assert connection["cause"] is None
    assert [r["kind"] for r in connection["attempts"]] == [
        "identify", "identify", "read", "identify", "mram-write"] + ["identify", "read"] * 2
    whole = Path(connection["transcriptPath"]).read_text(encoding="utf-8")
    assert whole.count("\n## stdout\n") == len(NORMAL) and "loadbin" in whole
    assert repeat_judge.hidden_retries("flash", {"data": out[1]}) == 0


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_a_raw_write_lists_its_sessions_too(tmp_path, monkeypatch):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    raw.FakeJlink(monkeypatch)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    assert rc == 0, (data, issues)
    rows = [r for r in data["connection"]["attempts"] if not r["session"].startswith(LIST)]
    assert [(r["session"], r["kind"], r["attempt"], r["outcome"]) for r in rows] == [
        ("halt check", "read", 1, "ok"), ("MRAM write", "mram-write", 1, "ok")]


def test_a_dry_run_has_no_list(tmp_path, monkeypatch):
    out = _flash(tmp_path, monkeypatch, dry_run=True, **_seen())
    assert "connection" not in out[1]


def test_a_repeat_is_counted_as_a_hidden_retry(tmp_path, monkeypatch):
    _crash(monkeypatch, "compare", 1)
    out = _flash(tmp_path, monkeypatch, **_seen())
    first, second = [r for r in _rows(out) if r[0] == "read-back"]
    assert out[0] == 0 and first[1] == 1 and first[2].startswith("crashed")
    assert second == ("read-back", 2, "ok")
    assert repeat_judge.hidden_retries("flash", {"data": out[1]}) == 1


@pytest.mark.parametrize("failed_halts", [0, 1, 2])
def test_a_second_read_back_is_a_hidden_retry(tmp_path, monkeypatch, failed_halts):
    """The first read ended well but showed other data. Each failed halt is one more."""
    _crash_loop(monkeypatch, failed_halts, wrong_at=APP_AT)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and "haltedRead" in _jlink(out)["freshReadback"]
    assert repeat_judge.hidden_retries("flash", {"data": out[1], "issues": []}) == 1 + failed_halts
    assert repeat_judge.second_reads({"data": out[1]}) == 1


def test_a_second_round_after_changed_old_data_is_a_hidden_retry(tmp_path, monkeypatch):
    JLink(monkeypatch, before=_change_before(1))
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and "oldDataRetry" in _jlink(out)
    assert repeat_judge.hidden_retries("flash", {"data": out[1]}) == 1


def test_a_failed_write_says_so_in_the_list(tmp_path, monkeypatch):
    JLink(monkeypatch, stop_at=lambda line: line.startswith("verifybin"))
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1
    (row,) = [r for r in _rows(out) if r[0] == "MRAM write"]
    assert row[1] == 1 and row[2] != "ok"
    assert repeat_judge.hidden_retries("flash", {"data": out[1]}) is None


def test_a_transcript_that_cannot_be_written_does_not_stop_a_flash(tmp_path, monkeypatch):
    def full(*_a):
        raise OSError("no space")

    monkeypatch.setattr(jr, "_create", full)
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and out[1]["connection"]["transcriptPath"] is None
    assert len(_rows(out)) == len(NORMAL)


def test_a_session_without_a_proven_end_is_not_ok():
    seen = Sessions()
    outcome = O(success=True, stdout="S/N: 999000001\n", returncode=0)
    seen.add("halt check", js.Kind.READ, outcome, judge(outcome), "exit\n", None)
    assert seen.cause is js.Cause.JLINK_NOT_STOPPED
    assert seen.attempts[0].outcome is not js.Outcome.OK


# ── the list of the probes ──────────────────────────────────────────────────


@pytest.mark.parametrize("nth, session", [
    (1, "flash"), (2, "halt check"), (3, "MRAM write"), (5, "read-back")])
@pytest.mark.parametrize("bad, tries, how", [
    (CRASHED, 3, "crashed"), (_timed_out(""), 2, "timed out")])
def test_a_failed_list_is_read_again(tmp_path, monkeypatch, capfd, bad, tries, how, nth, session):
    fake = _lists(monkeypatch, [bad] * (tries - 1), nth)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    rows = [r for r in _rows(out) if r[0] == LIST + session]
    assert [r[1] for r in rows] == list(range(1, tries + 1)) and rows[-1][2] == "ok"
    retries = _jlink(out)["sessionRetries"]
    assert [r["session"] for r in retries] == [LIST + session] * (tries - 1)
    assert repeat_judge.hidden_retries("flash", {"data": out[1]}) == tries - 1
    said = capfd.readouterr().err
    assert said.count("tan looks again.") == tries - 1 and how in said
    assert _codes(out)[0] == "flash.session-retried"
    if how == "timed out":
        assert "tan looked again" in _issue(out, "flash.session-retried").message


@pytest.mark.parametrize("bad, tries, cause, words", [
    (CRASHED, 3, "jlink-crashed", "crashed"),
    (_timed_out(""), 2, "timed-out", "within 75 s on each of 2 tries"),
    (NO_START, 1, None, "error while loading shared libraries"),
    (O(success=False, stderr="Connection to host closed.", returncode=255), 1, None,
     "Connection to host closed."),
])
def test_a_list_that_keeps_failing_names_the_cause(tmp_path, monkeypatch, bad, tries, cause, words):
    fake = _lists(monkeypatch, [bad] * 5)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and fake.kinds == [] and len(fake.lists) == tries
    assert _codes(out)[0] == "flash.probe-verify-failed"
    nothing = flash_listing.NOT_STARTED if cause else "Nothing was written for this entry."
    assert words in _message(out) and _message(out).endswith(nothing)
    if cause:
        assert out[1]["connection"]["cause"] == cause


def test_a_probe_that_leaves_usb_for_a_moment(tmp_path, monkeypatch):
    fake, looks = JLink(monkeypatch), []

    def probes():
        looks.append(1)
        return [] if len(looks) == 2 else [C]

    out = _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": probes})
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    assert _rows(out)[:2] == [(LIST + "flash", 1, "probe-lost"), (LIST + "flash", 2, "ok")]
    assert out[1]["connection"]["attempts"][0]["returncode"] is None  # no J-Link ran for it


@pytest.mark.parametrize("other", [True, False])
def test_another_probe_can_come_during_a_flash(tmp_path, monkeypatch, other):
    JLink(monkeypatch)
    looks = []

    def probes():
        looks.append(1)
        return [C] if len(looks) == 1 else [C, A] if other else [C]

    assert _flash(tmp_path, monkeypatch, probe_kwargs={"enumerate_probes": probes})[0] == 0


@pytest.mark.parametrize("part, said", [
    ("ShowEmuList", "which lists the probes. A try takes at most 75 s."),
    ("mem32 0xE000EDF0", "in the halt check. It takes at most 300 s."),
    ("savebin", "in the read-back. It takes at most 900 s."),
])
def test_a_slow_session_says_what_tan_waits_for(tmp_path, monkeypatch, capfd, part, said):
    monkeypatch.setattr(flash_jlink, "SAYS_AFTER_S", 0.05)
    fake = JLink(monkeypatch)
    spawn = fake._spawn

    def slow(argv, script, *a, **k):
        if part in script:
            threading.Event().wait(0.3)
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, slow)
    assert _flash(tmp_path, monkeypatch, **_seen())[0] == 0
    assert f"tan waits for J-Link, {said}" in capfd.readouterr().err


@pytest.mark.parametrize("bad, lists", [
    # J-Link itself crashed, so it has ended: the list is read again, and then the board.
    (CRASHED, 2),
    # A lost connection to a wrapper, or a J-Link that still runs: nothing may start beside it.
    (O(success=False, stderr="Connection to host closed.", returncode=255), 1),
    (_timed_out(""), 1),
])
def test_after_a_bad_write_a_list_is_read_again_only_after_a_proven_end(
        tmp_path, monkeypatch, bad, lists):
    fake = _lists(monkeypatch, [bad], 4, stop_at=lambda line: line.startswith("verifybin"))
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and len([r for r in _rows(out) if r[0] == LIST + "read-back"]) >= lists
    if lists == 1:
        assert len(fake.lists) == 4 and fake.kinds == ["read", "write"]
        assert out[1]["connection"]["cause"] == "jlink-not-stopped"
    else:
        assert "compare" in fake.kinds or "halted compare" in fake.kinds
    assert fake.kinds.count("write") == 1


def test_only_a_list_after_a_bad_write_is_detached(tmp_path, monkeypatch):
    seen, real = [], flash_listing.flash_jlink._apart
    monkeypatch.setattr(flash_listing.flash_jlink, "_apart", lambda argv, script, *a: (
        seen.append("ShowEmuList" in script), real(argv, script, *a))[1])
    JLink(monkeypatch)
    assert _flash(tmp_path, monkeypatch, **_seen())[0] == 0 and seen == []
    JLink(monkeypatch, stop_at=lambda line: line.startswith("verifybin"))
    (tmp_path / "2").mkdir()
    assert _flash(tmp_path / "2", monkeypatch, **_seen())[0] == 1
    assert seen[:2] == [True, False]  # the list, then the read-back
    assert not flash_stopped.in_doubt() or seen


# ── the chip ID check ───────────────────────────────────────────────────────


@pytest.mark.parametrize("check", [
    O(success=True, stdout=DP.replace("0x4C013477", "0x0BE12477") + "Script processing completed.\n",
      returncode=0),
    O(success=False, stdout="Cannot connect to target.\nScript processing completed.\n", returncode=1),
    _timed_out(DP), O(success=False, stderr="Connection to host closed.\n", returncode=255),
    # A crash after another chip has answered.
    O(success=False, stdout=DP.replace("0x4C013477", "0x0BE12477"), returncode=139),
], ids=["wrong chip", "no ID", "time limit", "no proven end", "crash with another ID"])
def test_the_chip_id_check_is_repeated_only_after_a_crash(tmp_path, monkeypatch, check):
    seen, out = _sessions(
        tmp_path, monkeypatch, id_check=check, flash_args=ARMED, real_preflight=True)
    assert out[0] == 1 and [k for k, _s in seen] == ["id"]
    (row,) = _rows(out)
    assert row[:2] == ("chip ID check", 1) and row[2] != "ok"
