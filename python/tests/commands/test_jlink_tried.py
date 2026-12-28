# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `jlink_runner.tried` repeats a session that only reads or halts, and nothing else: with a
script or a job that changes the board, no J-Link starts, not even once. No hardware and no J-Link."""
from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_halted_read, flash_jlink, flash_listing, flash_write_guard
from tan.commands import jlink_detached, jlink_process
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Judged
from tan.core import jlink_session as js
from tan.core.jlink_probe import JLinkProbe, ProbeSelection, probe_set
from tan.core.jlink_read_script import Only
from tan.core.jlink_stop_messages import TAN_ERROR
from tests.commands.test_jlink_runner import _runner

READ, HALT = "connect\nmem32 0xE000EDF0, 0x1\nexit\n", "connect\nhalt\nexec SetRestartOnClose = 0\nexit\n"
LOAD = "connect\nloadbin a.bin 0x80010000, noreset\nexit\n"
ARGV = ["JLinkExe", "-NoGui", "1", "-CommandFile"]


@pytest.fixture
def waits(monkeypatch):
    found: list[float] = []
    monkeypatch.setattr(jr, "_sleep", found.append)
    return found


@pytest.fixture
def started(monkeypatch):
    """The scripts of the programs that `jlink_process` starts. None of them runs."""
    found: list[str] = []

    def popen(argv, **_how):
        with open(argv[-1], encoding="utf-8") as fh:
            found.append(fh.read())
        raise OSError("no program in this test")

    monkeypatch.setattr(subprocess, "Popen", popen)
    return found


def _spawn(script):
    return jlink_process.spawn(ARGV, script, 5.0, "/x/JLinkExe")


# ── the loop ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("case, tries, waited", [
    (js.Again.CRASHED_OR_HUNG, 3, 2), (js.Again.NO_HALT, 3, 0), (js.Again.READ_BACK_CRASHED, 2, 0),
    (js.Again.NO_STATE, 3, 0), (js.Again.LIST_UNREAD, 2, 0)])
def test_the_number_of_tries_and_the_waits(waits, case, tries, waited):
    seen, more = [], []
    assert jr.tried(Only.READS, lambda n: seen.append(n) or n, lambda _r: case, more.append) == tries
    assert seen == list(range(1, tries + 1)) and more == seen[:-1]
    assert waits == [js.RETRY_DELAY_S] * waited


@pytest.mark.parametrize("last", [1, 2, 3])
def test_it_stops_when_there_is_no_reason(waits, last):
    seen = []
    assert jr.tried(Only.HALTS, lambda n: seen.append(n) or n,
                    lambda n: None if n == last else js.Again.NO_HALT) == last
    assert len(seen) == last


@pytest.mark.parametrize("only", ["only reads", "writes", None, js.Kind.READ, js.Kind.MRAM_WRITE])
def test_only_the_two_words_are_accepted(only):
    with pytest.raises(ValueError, match="tan repeats only a session that reads or halts"):
        jr.tried(only, lambda _n: pytest.fail("it ran"), lambda _r: None)
    assert {o.name for o in Only} == {"READS", "HALTS"}


# ── nothing that changes the board ──────────────────────────────────────────


@pytest.mark.parametrize("only", list(Only))
@pytest.mark.parametrize("line", [
    "loadbin a.bin 0x80010000, noreset", "w4 0xE000ED0C 0x05FA0004", "r", "erase", "setpc 0x0",
    "exec SetSkipProgOnCRCMatch = 0", "exec SetRestartOnClose = 0; r"])
def test_a_script_that_changes_the_board_never_starts(started, only, line):
    out = jr.tried(only, lambda _n: _spawn(f"connect\n{line}\nexit\n"), lambda _r: None)
    assert started == [] and not out.started and not out.success
    assert out.stderr == f"{TAN_ERROR}: the session {only}, so tan does not send J-Link the line {line!r}"


def test_what_each_word_allows(started):
    for only, script in ((Only.READS, READ), (Only.HALTS, READ), (Only.HALTS, HALT)):
        jr.tried(only, lambda _n: _spawn(script), lambda _r: None)
        assert started.pop() == js.full_script(script)
    assert not jr.tried(Only.READS, lambda _n: _spawn(HALT), lambda _r: None).started and started == []


@pytest.mark.parametrize("option", [
    "-CommandFile", "-CommanderScript", "-commandfile", "-JLinkScriptFile", "-CommandFile=b.jlink"])
def test_a_second_script_never_starts(started, option):
    argv = [*ARGV[:-1], option, "b.jlink", ARGV[-1]]
    out = jr.tried(Only.READS, lambda _n: jlink_process.spawn(argv, READ, 5.0, "/x/J"), lambda _r: None)
    assert started == [] and not out.started and f"second script ({option})" in out.stderr
    jlink_process.spawn(argv, READ, 5.0, "/x/JLinkExe")
    assert len(started) == 1  # outside of `tried` nothing changes


@pytest.mark.parametrize("options", [(), ("-device", "Cortex-M55", "-if", "SWD", "-speed", "4000")])
def test_the_command_lines_of_tan_are_allowed(started, options):
    jr.tried(Only.READS, lambda _n: jlink_process.spawn(js.session_argv(options), READ, 5.0, "/x/J"),
             lambda _r: None)
    assert len(started) == 1


def test_the_folder_of_the_program_is_no_script(started):
    """The list of the probes has the path of J-Link itself as its first argument."""
    argv = ["/scripts/JLinkExe", *ARGV[1:]]
    jr.tried(Only.READS, lambda _n: jlink_process.spawn(argv, READ, 5.0, argv[0]), lambda _r: None)
    assert len(started) == 1


@pytest.mark.parametrize("kind", sorted(js.NEVER_CUT))
def test_a_job_that_changes_the_board_never_starts(tmp_path, monkeypatch, kind):
    """The kind of the job counts here, and not its script: not even the list of the probes runs."""
    monkeypatch.setattr(jr, "spawn", lambda *_a, **_k: pytest.fail("J-Link was started"))
    runner = _runner(tmp_path)
    job = jr.Job(kind, "x", READ, check=lambda _f: None, expected_dpidr="0x4C013477",
                 identify=lambda: pytest.fail("identified"))
    res = jr.tried(Only.HALTS, lambda _n: runner.run(job), lambda _r: None)
    assert res.refused and res.outcome is js.Outcome.JLINK_NOT_STARTED and TAN_ERROR in res.message()
    assert res.write_state is js.write_state(kind, [])
    assert [a.outcome for a in runner.attempts] == [js.Outcome.JLINK_NOT_STARTED]


@pytest.mark.parametrize("run, script", [
    (jlink_detached.run_write, READ),
    (lambda t, exe: jlink_detached.run_read(t, exe, 5.0), LOAD)])
def test_a_detached_write_never_starts(tmp_path, started, run, script):
    ticket = jlink_detached.open_session(tmp_path, script)
    result = jr.tried(Only.READS, lambda _n: run(ticket, "/x/JLinkExe"), lambda _r: None)
    assert result.end is jlink_detached.End.NOT_STARTED and TAN_ERROR in result.error and started == []


# ── the mark ────────────────────────────────────────────────────────────────


def _writes(started) -> bool:
    """Whether a write can start now."""
    before = len(started)
    _spawn(LOAD)
    return len(started) == before + 1


@pytest.mark.parametrize("error", [None, RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("where", ["once", "again", "more"])
def test_a_write_after_it_works(started, waits, error, where):
    def step(name, answer=None):
        def run(_value):
            if name == where and error is not None:
                raise error
            return answer
        return run

    def go():
        jr.tried(Only.READS, step("once"), step("again", js.Again.CRASHED_OR_HUNG), step("more"))

    if error is None:
        go()
    else:
        with pytest.raises(error):
            go()
    assert _writes(started)


def test_the_judgement_between_two_tries_is_not_marked(started, waits):
    """Only `once` runs a session. The mark ends with it, so nothing else depends on it."""
    seen = []
    jr.tried(Only.READS, lambda _n: None, lambda _r: seen.append(_writes(started)))
    assert seen == [True]


def test_one_inside_of_another_one(started):
    """The inner one allows no more than the outer one, and leaves its mark as it was."""
    def outer(_n):
        inner = jr.tried(Only.HALTS, lambda _m: _spawn(HALT), lambda _r: None)
        assert not inner.started and started == []
        with pytest.raises(KeyboardInterrupt):
            jr.tried(Only.HALTS, _interrupted, lambda _r: None)
        assert not _writes(started)

    def _interrupted(_n):
        raise KeyboardInterrupt

    jr.tried(Only.READS, outer, lambda _r: None)
    assert _writes(started)


def test_another_thread_is_not_marked(started):
    seen = []

    def once(_n):
        thread = threading.Thread(target=lambda: seen.append(_writes(started)))
        thread.start()
        thread.join(10)
        seen.append(_writes(started))

    jr.tried(Only.READS, once, lambda _r: None)
    assert seen == [True, False]


# ── the two repeats around a write of `tan flash` ───────────────────────────


@pytest.mark.parametrize("script, starts", [(READ, 1), (LOAD, 0)])
def test_the_read_after_a_write_can_start_no_write(waits, started, script, starts):
    """Whatever its caller does in one try. Each read tells how its session ended."""
    ctx = SimpleNamespace(stopped_by=[], sessions=SimpleNamespace(failed=lambda: None))
    done = flash_halted_read._read_halted(lambda _halted, _out: _spawn(script), ctx, {})
    assert len(started) == starts and len(done) == 1
    assert (TAN_ERROR in done[0][0].stderr) is (script == LOAD)


@pytest.mark.parametrize("script, starts", [(HALT, 2), (LOAD, 0)])
def test_the_halt_check_can_start_no_write(monkeypatch, waits, started, script, starts):
    """In both of its rounds, the one with the boot list and the one without."""
    guard, answers = flash_write_guard, []

    def one_round(*_a):
        answers.append(_spawn(script))
        return guard._HaltTry(answers[-1], 1, {}, False, only_extra=len(answers) == 1)

    monkeypatch.setattr(guard, "_try_to_halt", one_round)
    monkeypatch.setattr(guard, "halted_script", lambda *_a, **_k: script)
    monkeypatch.setattr(guard, "_halt_result", lambda outcome, *_a: outcome.stderr)
    ctx = SimpleNamespace(sessions=SimpleNamespace(failed=lambda: None))
    said = guard.check_halt(SimpleNamespace(jlink_script="", argv=["x"], jlink_flash_device=None), ctx, None,
                            "x", "e", {}, None, (), [(0, "/none/x")])
    assert len(answers) == 2 and len(started) == starts and waits == []
    assert (TAN_ERROR in said) is (script == LOAD)


# ── the list of the probes ──────────────────────────────────────────────────


def _probe_guard():
    probe = JLinkProbe("1-1", "999000001")
    return flash_cmd._ProbeGuard(ProbeSelection(probe.serial, probe.usb_path, "cli-serial", 1),
                                 probe_set([probe]), lambda: [probe], None)


@pytest.mark.parametrize("in_doubt", [False, True])
def test_the_list_of_the_probes_may_start(tmp_path, monkeypatch, waits, started, in_doubt):
    """The real command line and script, also of the list that tan never stops."""
    monkeypatch.setattr(flash_jlink.flash_stopped, "in_doubt", lambda: in_doubt)
    monkeypatch.setattr(flash_jlink.jlink_notes, "reads_folder", lambda: tmp_path)
    monkeypatch.setattr(flash_jlink.jlink_notes, "apart", lambda *_a: None)
    monkeypatch.setattr(flash_jlink.jlink_notes, "apart_ended", lambda *_a: None)
    code, said, _how = flash_listing.check(_probe_guard(), "/x/JLinkExe", "/x/JLinkExe", None)
    assert started == [js.full_script(jr.LISTING)] and waits == []
    assert code is not None and TAN_ERROR not in said  # "no program in this test"


def test_the_list_of_the_probes_can_start_no_write(monkeypatch, waits, started):
    """In no try, whatever one try does. The write session that needs the list starts after it."""
    tries = []

    def once(*_a):
        tries.append(_spawn(LOAD))
        return ("code", "text", None), Judged(js.Outcome.CRASHED_BEFORE_TARGET, None, None, True), None

    monkeypatch.setattr(flash_listing, "_once", once)
    monkeypatch.setattr(flash_listing, "_note_retry", lambda *_a: None)
    assert flash_listing.check(_probe_guard(), "", "", None) == ("code", "text", None)
    assert len(tries) == 3 and all(TAN_ERROR in out.stderr for out in tries) and started == []
    assert _writes(started)
