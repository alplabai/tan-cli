# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: where `tan flash` waits for the probe and for an earlier J-Link (`jlink_notes`)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_detached, flash_read_session, flash_sector_guard
from tan.commands import jlink_detached as jd
from tan.commands import flash_write_guard as write_guard
from tan.commands import jlink_notes as notes
from tan.commands import jlink_proc_tree as pt
from tan.commands.flash_sessions import Sessions
from tan.core import flow_d_messages as messages
from tan.core.flash_plan import FlashPlan
from tests.commands import jlink_double
from tests.commands.test_flash_read_session import OPENING
from tests.commands.test_flash_sector_guard import JLink, _codes, _flash
from tests.commands.test_flash_write_guard import ARMED, _flow_d_run
from tests.commands.test_flash_write_session import _Guard, _result
from tests.commands.test_jlink_notes import (  # noqa: F401 -- `waits` is a fixture
    CRASH, READS, WRITES_TOO, _files as files, _guard as guard, _session as session, waits,
)


def test_a_repeat_after_a_crash_waits_first(waits, monkeypatch):
    monkeypatch.setattr(flash_cmd, "_save_session_log", lambda *_a: {})
    order, codes = [], [CRASH, 0]

    def run():
        order.append(len(waits))
        code = codes.pop(0)
        return session(guard(), returncode=code, **({"stdout": OPENING} if code else {}))

    ctx, block, probe = SimpleNamespace(sessions=Sessions(), build_root=None), {}, guard()
    probe.tripped = None
    outcome = flash_read_session.repeated(
        run, flash_read_session.BOOT, READS, ctx, "e", block, probe)
    assert outcome.returncode == 0 and order == [0, 1]


def test_a_crashed_write_makes_the_next_session_wait(tmp_path, monkeypatch, waits):
    sectors = _Guard(tmp_path)
    monkeypatch.setattr(flash_cmd, "_probe_guard_refusal", lambda *_a: None)
    _result(monkeypatch)
    plan = FlashPlan(argv=("JLinkExe", "-NoGui", "1", "-CommanderScript"), ok_message="",
                     jlink_script=WRITES_TOO)
    flash_detached.execute(plan, sectors, None)
    assert files() == []
    monkeypatch.setattr(jd, "run_write", lambda ticket, *_a: (
        ticket.close() or jd.WriteResult(jd.End.ENDED, ticket.folder, returncode=CRASH, pid=1)))
    flash_detached.execute(plan, sectors, None)
    assert len(files()) == 1 and waits == []
    waits.stable = False  # and the next write does not start on a probe that is not there
    outcome = flash_detached.execute(plan, sectors, None)
    assert not outcome.started and "did not come back to USB" in outcome.stderr


@pytest.mark.parametrize("stable", [True, False])
def test_a_flash_waits_before_its_first_session(tmp_path, monkeypatch, waits, stable):
    fake, first = JLink(monkeypatch), []
    fake.before = lambda n, _s, _b: first.append(len(waits)) if n == 0 else None
    notes.left_early((None, None))
    waits.stable = stable
    out = _flash(tmp_path, monkeypatch)
    assert len(waits) == 1
    if stable:
        assert out[0] == 0 and fake.kinds[0] == "read"
    else:
        assert out[0] == 1 and fake.kinds == []
        assert "did not come back to USB" in out[1]["entries"][0]["message"]


def test_the_chip_id_check_has_a_marker_and_a_note_too(tmp_path, monkeypatch, waits):  # noqa: F811
    """It is the first session, and does not start where the others do."""
    seen = []

    def spawn(_argv, script, *_a, extra_env, **_k):
        seen.append((script, extra_env))
        raise KeyboardInterrupt

    jlink_double.put(monkeypatch, spawn)
    with pytest.raises(KeyboardInterrupt):
        _flow_d_run(tmp_path, monkeypatch, flash_args=ARMED, real_preflight=True)
    ((script, env),) = seen
    (path,) = files()
    assert "SWDReadDP 0" in script and env == {pt.MARKER: path.stem}


def test_no_entry_starts_after_a_read_back_that_failed_in_the_write_session():
    ctx = SimpleNamespace(stopped_by=[])
    write_guard.doubt("flash.readback-failed", {}, ctx, "m55")
    assert ctx.stopped_by == [("m55", messages.STOP_UNREAD)]


def test_a_flash_does_not_start_while_an_earlier_j_link_runs(tmp_path, monkeypatch):
    fake = JLink(monkeypatch)
    monkeypatch.setattr(flash_sector_guard.jlink_notes, "still_run", lambda *_a: "it runs")
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == [] and _codes(out) == [
        "flash.jlink-still-running"]
