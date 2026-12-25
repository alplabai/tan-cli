# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1759: a message says what is wrong, says only what tan knows, and says what to do next.
No hardware: the board and J-Link are simulated, and the programs started here are Python scripts."""
from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, flash_jlink, jlink_notes, jlink_runner
from tan.commands import jlink_process as jp
from tan.commands import jlink_proc_tree as pt
from tan.commands.flash_ram_sessions import _own_words
from tan.commands.jlink_process import Spawned
from tan.core import flow_d_messages as messages
from tan.core import jlink_probe
from tan.core import jlink_stop_messages as stops
from tan.core.jlink_ending import refused_start
from tan.core.jlink_probe import JLinkProbe
from tan.core.jlink_session import Kind
from tan.core.jlink_stop_messages import Cut
from tests.commands.test_doctor_jlink_connection import Bench as DoctorBench
from tests.commands.test_flash_other_board import _wrapped
from tests.commands.test_flash_ram import _run as ram_run
from tests.commands.test_flash_ram import _setup as ram_setup
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_sector_guard import _flash, _message
from tests.commands.test_flash_sessions import O, _lists, _seen
from tests.commands.test_jlink_messages import Bench, error
from tests.commands.test_jlink_notes import CRASH, GOOD, _files, _guard, _left_open, _names, _session

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and executables")
NONE = "TAN_JLINK_STARTS=0\n"
NO_REASON = (" refused to start J-Link and gave no reason (exit 3). Check the wrapper's own log or its "
             "reservation, then run the command again.")


# ── a wrapper that starts no J-Link ─────────────────────────────────────────


@posix
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("command", ["reset", "identify", "read 0x80010000"])
def test_a_wrapper_that_refuses_without_a_reason(tmp_path, monkeypatch, command, stream):
    bench = Bench(tmp_path, monkeypatch)
    bench.listings = [Spawned(**{stream: NONE}, returncode=3)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and bench.sessions() == [] and data["connection"]["cause"] is None
    assert error(issues).code == "flash.probe-verify-failed"
    assert error(issues).message == f"The J-Link wrapper ({bench.program}){NO_REASON}"


@posix
@pytest.mark.parametrize("command,code", [
    ("reset", "reset.failed"), ("read 0x80010000", "probe.jlink-crashed")])
def test_a_wrapper_that_refuses_the_session_itself(tmp_path, monkeypatch, command, code):
    """Also for the pulse of `tan reset`: J-Link never ran, so the board is as before."""
    bench = Bench(tmp_path, monkeypatch)
    bench.answers = [Spawned(stderr=NONE, returncode=3)]
    _rc, _data, issues = bench.run(command)
    assert (error(issues).code, error(issues).message) == (
        code, f"The J-Link wrapper ({bench.program}){NO_REASON}")


@posix
@pytest.mark.parametrize("text", ["wrap: place is taken\n" + NONE, NONE + "wrap: place is taken\n"])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_wrapper_that_gives_a_reason_is_quoted(tmp_path, monkeypatch, command, text):
    """The count never takes the place of the reason, wherever it stands."""
    bench = Bench(tmp_path, monkeypatch)
    bench.listings = [Spawned(stderr=text, returncode=3)]
    said = error(bench.run(command)[2]).message
    assert "(exit 3): `wrap: place is taken`." in said and "STARTS" not in said


def test_doctor_says_the_same(tmp_path, monkeypatch):
    bench = DoctorBench(tmp_path, monkeypatch)
    bench.listing = Spawned(stderr=NONE, returncode=3)
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail == f"The J-Link wrapper (/x/JLinkExe){NO_REASON}"


@pytest.mark.parametrize("reason", ["", "wrap: place is taken\n"])
def test_flash_says_the_same_about_its_list(tmp_path, monkeypatch, reason):
    _wrapped(monkeypatch)
    fake = _lists(monkeypatch, [O(success=False, stderr=reason + NONE, returncode=3)])
    out = _flash(tmp_path, monkeypatch, **_seen())
    said = _message(out)
    assert out[0] == 1 and len(fake.lists) == 1 and "write" not in fake.kinds and "STARTS" not in said
    assert (NO_REASON in said) is not reason and ("(wrap: place is taken)" in said) is bool(reason)


def test_a_check_or_a_write_that_did_not_start():
    nothing = messages.FLOW_D.wrote_nothing
    assert stops.not_started(nothing, "no such file", False) == (
        f"J-Link did not start (no such file), so {nothing}. Correct that and run the same command again.")
    assert stops.not_started(nothing, None, True) == (
        f"The J-Link wrapper refused to start J-Link and gave no reason, so {nothing}. Check the "
        "wrapper's own log or its reservation, then run the same command again.")
    silent = stops.not_started(nothing, None, False)
    assert "gave no reason" in silent and "wrapper" not in silent and "Correct that" not in silent


@posix
@pytest.mark.parametrize("step", ["check", "load"])
def test_ram_says_the_same(tmp_path, monkeypatch, step):
    ram_setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch, **{step: [("", 3, NONE)]})
    rc, data, _issues, _lines, _s = ram_run(tmp_path)
    said = data["entries"][0]["message"]
    assert rc == 1 and "refused to start J-Link and gave no reason" in said and "STARTS" not in said, said
    assert "Check the wrapper's own log or its reservation" in said


def test_the_words_of_a_core_check_leave_the_count_out():
    out = Spawned(stderr="wrap: no answer\nTAN_JLINK_STARTS=1\n", returncode=5)
    assert _own_words(out) == "wrap: no answer"


@pytest.mark.parametrize("stdout,stderr,refused", [
    ("", NONE, True), (NONE, "", True), ("", "", False), ("", "TAN_JLINK_STARTS=1\n", False),
    ("J-Link>connect\n", NONE, False), (GOOD, NONE, False), (NONE, NONE, False)])
def test_only_one_count_of_zero_without_a_j_link_is_a_refusal(stdout, stderr, refused):
    assert refused_start(stdout, stderr) is refused


# ── Ctrl-C ──────────────────────────────────────────────────────────────────

SAYS = "import sys, time\nprint({text!r}, end='', flush=True)\ntime.sleep({sleep})\n"


def _cut(monkeypatch, text, sleep, ended):
    """The outcome of a program that prints `text`, when Ctrl-C comes: after its end, or before."""
    real = jp._Run.wait

    def wait(run, timeout, watch=None):
        end = time.monotonic() + 20
        while time.monotonic() < end and not (
                run._exited(0.0) if ended else run.output.texts()[0] == text):
            time.sleep(0.02)
        raise KeyboardInterrupt

    monkeypatch.setattr(jp._Run, "wait", wait)
    argv = [sys.executable, "-c", SAYS.format(text=text, sleep=sleep)]
    try:
        with pytest.raises(KeyboardInterrupt) as caught:
            jp.run_process(argv, sys.executable, 60)
    finally:
        monkeypatch.setattr(jp._Run, "wait", real)
    return caught.value.jlink_output


@pytest.mark.parametrize("text,sleep,ended,cut", [
    (GOOD, 0, True, Cut.ENDED), ("J-Link>connect\n", 0, True, Cut.ENDED),
    (GOOD, 60, False, Cut.DONE), ("J-Link>connect\n", 60, False, Cut.RUNNING),
    ("", 60, False, Cut.SILENT)])
def test_tan_knows_what_ctrl_c_met(monkeypatch, text, sleep, ended, cut):
    out = _cut(monkeypatch, text, sleep, ended)
    if ended and not pt.SEES_ALL and os.name != "nt":
        assert out.cut in (cut, Cut.DONE, Cut.RUNNING)  # macOS: the ended program can still answer
        return
    assert out.cut is cut and out.killed is not ended and out.stopped
    assert out.stdout == text and out.stderr.strip() == "tan was interrupted"


@posix
@pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")
def test_a_program_that_the_ended_one_left_behind_is_still_stopped(monkeypatch):
    child = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"
    monkeypatch.setattr(jp, "_SETTLE_S", 0.2)

    def wait(run, *_a):
        while not run._exited(0.1):
            pass
        raise KeyboardInterrupt

    monkeypatch.setattr(jp._Run, "wait", wait)
    with pytest.raises(KeyboardInterrupt) as caught:
        jp.run_process([sys.executable, "-c", child], sys.executable, 60)
    out = caught.value.jlink_output
    assert out.cut is Cut.SILENT and out.killed and out.stopped


@pytest.mark.parametrize("cut,said", [
    (Cut.ENDED, "tan was interrupted after the J-Link program had ended.\n"),
    (Cut.RUNNING, "tan was interrupted and stopped J-Link. The board may have been reset.\n")])
def test_flash_says_what_ctrl_c_met(monkeypatch, capsys, cut, said):
    def spawn(*_a, **_k):
        err = KeyboardInterrupt()
        err.jlink_output = Spawned(GOOD, "tan was interrupted", 0, killed=cut is Cut.RUNNING, cut=cut)
        raise err

    monkeypatch.setattr(jp, "spawn", spawn)
    with pytest.raises(KeyboardInterrupt):
        flash_jlink.run(["JLinkExe"], "exit\n", 5, "/x/JLinkExe", _guard_with_env())
    assert capsys.readouterr().err == said
    assert len(_files()) == (cut is Cut.RUNNING)  # nothing to wait for after a normal end


def _guard_with_env():
    guard = _guard()
    guard.env = lambda: {}
    return guard


@pytest.mark.parametrize("begun", [True, False])
def test_the_other_commands_know_whether_j_link_was_started(tmp_path, monkeypatch, capsys, begun):
    def spawn(*_a, listener, **_k):
        if begun:
            listener.started(os.getpid())
        raise KeyboardInterrupt

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    runner = jlink_runner.JlinkRunner(
        SimpleNamespace(path="/x/JLinkExe"), "tan test", str(tmp_path / "t-20260101T000000Z.log"))
    with pytest.raises(KeyboardInterrupt):
        runner.run(jlink_runner.Job(Kind.IDENTIFY, "x", "exit\n"))
    said = capsys.readouterr().err
    assert ("tan was interrupted before it started J-Link." in said) is not begun
    assert ("End the J-Link process" in said) is begun and runner.survivor is begun


# ── what an earlier J-Link left ─────────────────────────────────────────────


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(jlink_runner, "wait_until_stable", lambda *_a: True)
    monkeypatch.setattr(jlink_notes, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_notes.jlink_running, "running", lambda _exe=None: False)


KNOWN = ({"returncode": CRASH}, {"timed_out": True, "returncode": -1},
         {"killed": True, "stdout": "J-Link>connect\n", "returncode": 1})
UNKNOWN = {"stdout": "J-Link>connect\n"}, {"stdout": "", "returncode": 255}


@pytest.mark.parametrize("ending,known", [*((k, True) for k in KNOWN), *((u, False) for u in UNKNOWN)])
@pytest.mark.parametrize("command", ["flash", "other"])
def test_only_a_known_stop_or_crash_is_called_one(quiet, monkeypatch, capsys, ending, known, command):
    if command == "flash":
        monkeypatch.setattr(flash_cmd, "_Outcome", flash_jlink.ReadOutcome)
        _session(_guard(), **{"success": False, **ending})
    else:
        note = jlink_notes.Session(_names(), "connect\nexit\n", "/x/JLinkExe")
        note.ended(Spawned(**{"stdout": GOOD, **ending}))
    assert jlink_notes.rest(_guard()) and capsys.readouterr().err == (
        messages.WAITS_FOR_PROBE if known else messages.WAITS_AFTER_UNSEEN) + "\n"


def test_a_killed_tan_leaves_no_claim_about_its_j_link(quiet, capsys):
    """That J-Link went on and ended by itself. The wait stays, because nobody saw it."""
    _left_open()
    assert jlink_notes.rest(_guard())
    said = capsys.readouterr().err
    assert said.startswith("tan did not see how an earlier J-Link ended") and "tan waits" in said


def test_a_probe_that_did_not_come_back_is_no_proof_of_a_crash():
    said = messages.probe_not_stable()
    assert "After an earlier J-Link session" in said and "crashed" not in said
    assert "Check the USB cable of the probe" in said


@pytest.mark.parametrize("programs,who,step", [
    (["PID 5 (wrap)", "PID 7 (JLinkExe)"], "The J-Link", "end it yourself, then"),
    (["PID 5 (wrap)", "PID 7 (JLinkExe)", "PID 8 (ssh)"], "The J-Link", "only if no other work needs it"),
    (["PID 5 (wrap)", "PID 8 (ssh)"], "A program that was started with the J-Link", "you may end it"),
    (["PID 8 (ssh)"], "A program that was started with the J-Link", "If no other work needs it")])
def test_a_j_link_among_the_programs_is_called_one(quiet, monkeypatch, programs, who, step):
    """The advice to end all of them stays for programs that are all J-Link or tan's own."""
    _left_open(pid=5, start="monday")
    monkeypatch.setattr(jlink_notes, "_runs", lambda *_a: (jlink_notes.Runs.YES, programs))
    text = jlink_notes.still_run(_guard(), None)
    assert f"{who} of an earlier session still runs: {', '.join(programs)}" in text and step in text
    assert ("end it yourself, then" in text) is ("ssh" not in str(programs))


def test_a_j_link_that_may_write_is_never_to_be_ended(quiet, monkeypatch):
    _left_open(script="loadbin x.bin, 0x0\nexit\n")
    monkeypatch.setattr(
        jlink_notes, "_runs", lambda *_a: (jlink_notes.Runs.YES, ["PID 7 (JLinkExe)", "PID 8 (ssh)"]))
    text = jlink_notes.still_run(_guard(), None)
    assert "The J-Link of an earlier session" in text and "do not end it" in text
    assert "yourself" not in text


# ── the choice of the probe in `tan flash` ──────────────────────────────────

ONE, TWO = JLinkProbe("1-2", "000999000001"), JLinkProbe("1-3", "000999000002")


@pytest.mark.parametrize("probes,chosen,code,step", [
    ([], {"cli_serial": "7"}, "not-found", "Check the USB cable of the probe and its serial number"),
    ([ONE], {"cli_usb_path": "9-9"}, "not-found", "Check the path and the USB cable of the probe"),
    (None, {"cli_usb_path": "1-2"}, "not-found", "Use --probe-serial instead."),
    ([ONE], {"cli_usb_path": "1-2", "cli_serial": "7"}, "selector-conflict",
     "Give only one of the two options"),
    ([ONE, TWO], {}, "ambiguous", "Pass --probe-usb-path")])
def test_a_refused_choice_says_what_to_do(probes, chosen, code, step):
    none = dict.fromkeys(("cli_serial", "cli_usb_path", "manifest_serial"))
    got = jlink_probe.resolve_probe_selection(probes, **{**none, **chosen})
    assert got.refusal_code == code and step in got.refusal


@pytest.mark.parametrize("listing,path,step", [
    ("", None, "run the same command again."),
    ("TAN_PROBE_ISOLATED_USB_PATH=1-9\n", "1-2", "Set the wrapper to that path"),
    ("TAN_PROBE_ISOLATED_USB_PATH=1-9\nTAN_PROBE_ISOLATED_USB_PATH=1-2\n", "1-2",
     "Correct the J-Link wrapper")])
def test_a_refused_list_says_what_to_do(listing, path, step):
    one = "" if path is None else (
        "J-Link[0]: Connection: USB, Serial number: 000999000001, ProductName: J-Link\n")
    code, said, _how = jlink_probe.verify_listing("000999000001", path, (), listing + one)
    assert code is not None and step in said
