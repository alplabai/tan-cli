# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1759: a message says what is wrong, says only what tan knows, and says what to do next.
No hardware: the board and J-Link are simulated, and the programs started here are Python scripts."""
from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tan.commands import (
    flash_cmd, flash_detached, flash_jlink, jlink_choice, jlink_detached, jlink_notes, jlink_runner,
)
from tan.commands import jlink_process as jp
from tan.commands import jlink_proc_tree as pt
from tan.commands.flash_ram_sessions import _own_words
from tan.commands.jlink_process import Spawned
from tan.core import flow_d_messages as messages
from tan.core import jlink_probe
from tan.core import jlink_stop_messages as stops
from tan.core.jlink_ending import refused_start
from tan.core.jlink_output import cannot_write
from tan.core.jlink_probe import JLinkProbe
from tan.core.jlink_session import SENTENCES, Cause, Kind
from tan.core.jlink_stop_messages import Cut
from tan.core.serial_ports import SEGGER_VID, SerialPort, choose_port
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.test_doctor_jlink_connection import Bench as DoctorBench
from tests.commands.test_flash_other_board import _wrapped
from tests.commands.test_flash_ram import FakeJlink, _manifest
from tests.commands.test_flash_ram import _run as ram_run
from tests.commands.test_flash_ram import _setup as ram_setup
from tests.commands.test_flash_ram_session_retry import ScriptedJlink
from tests.commands.test_flash_sector_guard import ARGS, _codes, _flash, _message
from tests.commands.test_flash_sessions import O, _lists, _seen
from tests.commands.test_flash_write_guard import _sessions
from tests.commands.test_jlink_messages import LISTING, RESET_OK, Bench, error, recorded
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
    assert (NO_REASON in said) is not reason and ("`wrap: place is taken`" in said) is bool(reason)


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


@posix
@pytest.mark.skipif(not pt.SEES_ALL, reason="needs /proc")
def test_a_program_left_behind_without_an_output_is_still_stopped(monkeypatch):
    """Both outputs are closed here, so only the look at the programs shows that one still runs."""
    child = ("import subprocess, sys; none = subprocess.DEVNULL; subprocess.Popen([sys.executable, '-c', "
             "'import time; time.sleep(60)'], stdin=none, stdout=none, stderr=none)")
    monkeypatch.setattr(jp, "_SETTLE_S", 0.2)

    def wait(run, *_a):
        while not run._exited(0.1):
            pass
        assert run.output.closed(20)
        raise KeyboardInterrupt

    monkeypatch.setattr(jp._Run, "wait", wait)
    with pytest.raises(KeyboardInterrupt) as caught:
        jp.run_process([sys.executable, "-c", child], sys.executable, 60)
    out = caught.value.jlink_output
    assert out.cut is Cut.SILENT and out.killed and out.stopped


@pytest.mark.parametrize("cut,script,said", [
    (Cut.ENDED, "connect\nexit\n", "tan was interrupted after the J-Link program had ended.\n"),
    (Cut.RUNNING, "connect\nexit\n", "tan was interrupted and stopped J-Link. The board will probably "
                                     "restart in a few seconds, and Linux with it.\n"),
    # The chip ID check reads no data: such stops were not measured.
    (Cut.RUNNING, "exit\n", "tan was interrupted and stopped J-Link. The board may have been reset.\n")])
def test_flash_says_what_ctrl_c_met(monkeypatch, capsys, cut, script, said):
    def spawn(*_a, **_k):
        err = KeyboardInterrupt()
        err.jlink_output = Spawned(GOOD, "tan was interrupted", 0, killed=cut is Cut.RUNNING, cut=cut)
        raise err

    monkeypatch.setattr(jp, "spawn", spawn)
    with pytest.raises(KeyboardInterrupt):
        flash_jlink.run(["JLinkExe"], script, 5, "/x/JLinkExe", _guard_with_env())
    assert capsys.readouterr().err == said
    assert len(_files()) == (cut is Cut.RUNNING)  # nothing to wait for after a normal end


@pytest.mark.parametrize("script,end,reset", [
    ("connect\nexit\n", {"timed_out": True},
     "The board will probably restart in a few seconds, and Linux with it."),
    ("exit\n", {"timed_out": True}, "The board may have been reset."),
    ("connect\nexit\n", {"hung": True, "limit_s": 75.0}, "The board may have been reset."),
    ("connect\nexit\n", {"timed_out": True, "certain": False}, None)])
def test_flash_says_what_a_stop_did_to_the_board(monkeypatch, capsys, script, end, reset):
    monkeypatch.setattr(jp, "spawn", lambda *_a, **_k: Spawned("", **end))
    flash_jlink.run(["JLinkExe"], script, 5, "/x/JLinkExe", _guard_with_env())
    said = capsys.readouterr().err
    if reset is None:
        assert "may still run and hold the probe" in said and "reset" not in said
    else:
        assert said.endswith(f"every program that it had started on this PC. {reset}\n")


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


@pytest.mark.parametrize("programs,who", [
    (["PID 5 (wrap)", "PID 7 (JLinkExe)"], "The J-Link"),
    (["PID 8 (ssh)"], "A program that was started with the J-Link")])
def test_jlink_ended_names_the_same_program(quiet, monkeypatch, programs, who):
    _left_open()
    monkeypatch.setattr(jlink_notes, "_runs", lambda *_a: (jlink_notes.Runs.YES, programs))
    (note,) = jlink_notes._all()
    assert f"{who} of an earlier session still runs" in jlink_notes.set_ended(note, None)


def test_a_program_that_still_runs_has_not_crashed(quiet, monkeypatch, capsys):
    """tan stopped its wrapper, but J-Link itself runs on: nobody knows how that one will end."""
    jlink_notes.left_early(_names(), broken=True)
    monkeypatch.setattr(
        jlink_notes, "_runs", lambda *_a: (jlink_notes.Runs.YES, ["PID 7 (JLinkExe)"]))
    assert jlink_notes.still_run(_guard(), None) is not None
    (note,) = jlink_notes._all()
    assert (note.broken, note.ended) == (False, False)


@pytest.mark.parametrize("reads,broken", [(True, True), (False, False)])
def test_the_exit_status_of_west_is_not_that_of_its_j_link(quiet, reads, broken):
    _left_open(script="connect\nexit\n" if reads else "loadbin x.bin, 0x0\nexit\n")
    (note,) = jlink_notes._all()
    assert note.reads is reads
    jlink_notes.apart_ended(note, SimpleNamespace(
        ended=True, success=False, stdout="", stderr="", returncode=CRASH, started=True, timed_out=False))
    (note,) = jlink_notes._all()
    assert note.ended and note.broken is broken


@pytest.mark.parametrize("code,broken", [(CRASH, True), (1, False), (None, False)])
def test_a_write_session_is_called_crashed_only_after_a_crash(tmp_path, code, broken):
    sectors = SimpleNamespace(
        ctx=SimpleNamespace(capture=True, stopped_by=[], ctrl_c_in=[]), entry_id="e", report={},
        probe=_guard(), forget_session=lambda _folder: None)
    flash_detached._finished(jlink_detached.WriteResult(
        jlink_detached.End.ENDED, tmp_path, stdout="J-Link>connect\n", returncode=code), sectors)
    (note,) = jlink_notes._all()
    assert note.ended and note.broken is broken


@pytest.mark.parametrize("session", ["halt", "write"])
def test_the_reason_of_a_wrapper_is_quoted_without_its_count(tmp_path, monkeypatch, session):
    refused = O(success=False, stderr="wrap: place is taken\n" + NONE, returncode=3)
    _seen_sessions, out = _sessions(tmp_path, monkeypatch, **{session: refused})
    assert out[0] == 1 and _message(out).endswith(
        "(exit 3): `wrap: place is taken`. tan has not checked this cause. Correct what this line names, for "
        "example close another program that uses the probe, then run the command again. "
        f"{messages.FLOW_D.nothing}.")


# ── one exact sentence and code for each case ───────────────────────────────

FAILED = {"reset": "reset.failed", "identify": "probe.failed"}


@posix
@pytest.mark.parametrize("command", FAILED)
def test_another_program_uses_the_probe(tmp_path, monkeypatch, command):
    bench = Bench(tmp_path, monkeypatch)
    bench.answers = [recorded("V10.16", "probe-busy")]
    issue = error(bench.run(command)[2])
    assert (issue.code, issue.message) == (
        FAILED[command], "Another program seems to use the J-Link probe. Close it, for example OpenOCD "
        "or another debugger, and run the command again.")


@posix
@pytest.mark.parametrize("command", FAILED)
def test_a_named_j_link_that_is_not_there(tmp_path, monkeypatch, command):
    bench, gone = Bench(tmp_path, monkeypatch), str(tmp_path / "gone")
    issue = error(bench.run(command, jlink=gone)[2])
    assert (issue.code, issue.message) == (
        FAILED[command], f"--jlink names {gone}, which is no file. Point --jlink at SEGGER's JLinkExe "
        "(JLink.exe on Windows) or at a wrapper for it.")


def test_no_j_link_on_this_pc(monkeypatch):
    monkeypatch.setattr(flash_cmd, "skipped_note", lambda *_a, **_k: "")
    assert flash_cmd._no_jlink_message(None).endswith(
        "Install the SEGGER J-Link software, or name the program with --jlink.")
    assert flash_cmd._no_jlink_message(None).startswith("No J-Link binary was found in a trusted location: ")


def test_a_probe_that_was_lost():
    assert SENTENCES[Cause.PROBE_LOST] == (
        "The J-Link probe is no longer on USB. Check its cable and run the command again.")


@posix
def test_another_board_than_the_expected_one(tmp_path, monkeypatch):
    """`tan flash --ram`: what is wrong, and what to check."""
    ram_setup(tmp_path, monkeypatch, manifest=_manifest(
        "{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}"))
    FakeJlink(monkeypatch, dpidr="0x0BE12477")
    _rc, data, issues, _lines, _s = ram_run(tmp_path)
    said = data["entries"][0]["message"]
    assert [i.code for i in issues] == ["flash.entry-failed"]
    assert said.split(" [preflight: ")[0] == (
        "ram_run[m55_he]: The connected chip reports the ID 0x0BE12477, but this build is for 0x4C013477. "
        "Check that the project is for this board; if several boards are connected, choose the probe with "
        "--probe-serial, or on Linux with --probe-usb-path. Nothing was loaded.")


NO_PORT = "no --port given, and "


@pytest.mark.parametrize("ports,said", [
    ((), NO_PORT + "no serial ports detected on this host.\nConnect the board's USB console cable, switch "
         "the board on, and check that the USB serial driver is installed."),
    ((1, 2), NO_PORT + "tan found 2 USB serial ports and cannot tell which one is the board's console:"
             "{list}\nRun the same command again with `--port` and the name of your board's port."),
    ((SEGGER_VID,), NO_PORT + "every USB serial port found belongs to a SEGGER debug probe, which may not "
                    "be wired to the board's console:{list}\nConnect the board's USB console cable, or, if "
                    "the board's UART is wired to the probe, run the same command again with `--port` and "
                    "the name of the probe's port.")])
def test_monitor_without_a_port(ports, said):
    found = [SerialPort(f"/dev/tty{n}", "UART", vid, 1) for n, vid in enumerate(ports)]
    choice = choose_port(found)
    assert choice.port is None
    assert choice.message == said.format(list="".join(f"\n  {p.label()}" for p in found))


# ── a J-Link that is too old to write ───────────────────────────────────────

E8 = "AE822FA0E5597LS0_M55_HE"
TOO_OLD = ("J-Link {} ({}) is too old to write the MRAM of this chip, so tan started no write. Install "
           "J-Link V9.46 or newer, or name another J-Link with --jlink, then run the same command again.")


@pytest.mark.parametrize("version,device,refused", [
    ((8, 82, ""), E8, True), ((7, 98, "b"), "AE612FA0E5597LS0_M55_HE", True),
    ((8, 84, ""), E8, False), ((9, 40, "a"), E8, False), ((9, 46, ""), E8, False),
    ((10, 16, ""), E8, False), ((99, 0, ""), E8, False), (None, E8, False),
    ((8, 82, ""), "AE722F80F55D5_HE", False), ((8, 82, ""), "AE302F80F5582_HE", False),
    ((8, 82, ""), "Cortex-M55", False), ((8, 82, ""), None, False), ((8, 82, ""), 822, False)])
def test_only_a_version_known_to_be_too_old_is_refused(version, device, refused):
    assert cannot_write(version, device) is refused


def _versions(monkeypatch, *banners):
    """The lists of the probes start with these lines, the last one again and again."""
    fake, left = _lists(monkeypatch, []), list(banners)
    inner = jlink_double.now()

    def start(argv, script, *a, **k):
        out = inner(argv, script, *a, **k)
        if "ShowEmuList" not in script:
            return out
        banner = left.pop(0) if len(left) > 1 else left[0]
        return replace(out, stdout=f"{banner}\n{out.stdout}")

    monkeypatch.setattr(flash_jlink, "start", start)
    return fake


def _banner(version):
    return f"SEGGER J-Link Commander {version} (Compiled x)\nDLL version {version}, compiled x"


def test_flash_starts_no_write_with_a_j_link_that_is_too_old(tmp_path, monkeypatch):
    """One list, which every flash reads anyway, and no other session."""
    fake = _versions(monkeypatch, _banner("V8.82"))
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **_seen())
    assert out[0] == 1 and len(fake.lists) == 1 and fake.scripts == []
    assert _codes(out) == ["flash.probe-verify-failed"] and out[1]["connection"]["cause"] is None
    said = _message(out)
    assert TOO_OLD.format("V8.82", said.partition("V8.82 (")[2].partition(")")[0]) in said


@pytest.mark.parametrize("banner", [
    _banner("V8.84"), _banner("V9.40a"), _banner("V10.16"), _banner("V99.00"), "J-Link version unknown"])
def test_flash_goes_on_with_every_other_version(tmp_path, monkeypatch, banner):
    fake = _versions(monkeypatch, banner)
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **_seen())
    assert out[0] == 0 and "write" in fake.kinds


def test_a_list_after_the_write_never_refuses_the_read_back(tmp_path, monkeypatch):
    """A wrapper that changes to an old J-Link in the middle: the check of the write counts more."""
    fake = _versions(monkeypatch, _banner("V10.16"), _banner("V8.82"))
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **_seen())
    assert out[0] == 0 and "write" in fake.kinds


@posix
@pytest.mark.parametrize("version,writes", [("V8.82", False), ("V8.84", True)])
def test_raw_uses_the_same_loader_and_has_the_same_limit(tmp_path, monkeypatch, version, writes):
    data, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "jlink_flash_device: PART", f"jlink_flash_device: {E8}"), encoding="utf-8")
    fake = raw.FakeJlink(monkeypatch)
    fake.blobs = data
    inner = jlink_double.now()

    def start(argv, script, *a, **k):
        out = inner(argv, script, *a, **k)
        return replace(out, stdout=f"{_banner(version)}\n{out.stdout}") if "ShowEmuList" in script else out

    monkeypatch.setattr(flash_jlink, "start", start)
    out = raw._run(tmp_path, [f"{paths[0]}@0x80010000", f"{paths[1]}@0x8057C000"])
    assert ("write" in fake.kinds()) is writes and (out[0] == 0) is writes
    if not writes:
        assert _codes(out) == ["flash.probe-verify-failed"] and fake.halt_checks == []
        assert "is too old to write the MRAM of this chip" in _message(out)


@posix
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_commands_that_write_no_mram_have_no_such_limit(tmp_path, monkeypatch, command):
    bench = Bench(tmp_path, monkeypatch)
    bench.listings = [replace(LISTING, stdout=f"{_banner('V8.82')}\n{LISTING.stdout}")]
    if command == "reset":
        bench.answers = [RESET_OK]
    assert bench.run(command)[0] == 0


# ── the choice of the probe in `tan flash` ──────────────────────────────────

ONE, TWO = JLinkProbe("1-2", "000999000001"), JLinkProbe("1-3", "000999000002")


@pytest.mark.parametrize("probes,chosen,code,step", [
    ([], {"cli_serial": "7"}, "not-found", "Check the serial and the cable"),
    ([ONE], {"cli_usb_path": "9-9"}, "not-found", "Check the path and the cable"),
    (None, {"cli_usb_path": "1-2"}, "not-found", "Use --probe-serial."),
    ([ONE], {"cli_usb_path": "1-2", "cli_serial": "7"}, "selector-conflict",
     "Give only one of the two options"),
    ([ONE, TWO], {}, "ambiguous", "Choose one with --probe-usb-path or --probe-serial.")])
def test_a_refused_choice_says_what_to_do(probes, chosen, code, step):
    none = dict.fromkeys(("cli_serial", "cli_usb_path", "manifest_serial"))
    got = jlink_probe.resolve_probe_selection(probes, **{**none, **chosen})
    assert got.refusal_code == code
    assert step in jlink_choice.selection_words(got, jlink_probe.probe_set(probes))


@pytest.mark.parametrize("listing,path,step", [
    ("TAN_PROBE_ISOLATED_USB_PATH=1-9\n", "1-2", "Set the wrapper to that path"),
    ("TAN_PROBE_ISOLATED_USB_PATH=1-9\nTAN_PROBE_ISOLATED_USB_PATH=1-2\n", "1-2",
     "The J-Link wrapper names several USB paths (1-2, 1-9). Correct the wrapper so that it names only "
     "one, then run the command again. J-Link program: wrap.")])
def test_a_refused_list_says_what_to_do(listing, path, step):
    text = listing + "J-Link[0]: Connection: USB, Serial number: 000999000001, ProductName: J-Link\n"
    chosen = jlink_probe.resolve_probe_selection(
        [ONE], cli_serial=None, cli_usb_path=path, manifest_serial=None)
    code, _how = jlink_probe.verify_listing(chosen.serial, path, (), text)
    _cause, said = jlink_choice.list_problem(
        code, chosen, text, want=chosen.serial, path=path, seen=False, program="wrap")
    assert step in said


def test_a_j_link_that_is_not_on_path_has_a_next_step(monkeypatch):
    monkeypatch.setattr(flash_cmd, "resolve_program_positions", lambda *_a: ([], "JLinkExe"))
    code, said, _how = flash_cmd._guard_verdict(_guard(), "JLinkExe", None, None)
    assert code == "verify-failed" and said == (
        "the J-Link binary `JLinkExe` could not be resolved to verify the selected probe; refusing to "
        "write. Install SEGGER J-Link or name it with --jlink, then run the same command again.")
