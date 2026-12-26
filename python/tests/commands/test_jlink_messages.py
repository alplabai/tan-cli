# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: what `tan probe` and `tan reset` say, and report, when J-Link fails. The
whole message is compared: one sentence with what is wrong, one with what to do next. No
hardware: `jlink_runner.spawn` answers from a list; "recorded" text is from
`fixtures/jlink_transcripts`, everything else is synthetic."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tan.commands import jlink_runner, probe_cmd, reset_cmd
from tan.commands.jlink_process import Spawned
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables")

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
SERIAL = "000000000000"  # as in the recordings
PROBE, OTHER = JLinkProbe("3-4.2", SERIAL), JLinkProbe("3-4.1", "000999000001")
LISTING = Spawned(f"J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link\n",
                  returncode=0)
DONE = "Script processing completed.\n"
RESET_OK = Spawned(f"S/N: 000000000\nVTref=1.780V\nJ-Link>r0\nJ-Link>r1\n{DONE}", returncode=0)
DP_OK = Spawned(f"S/N: 000000000\nVTref=1.780V\nRead DP register 0 = 0x4C013477\n{DONE}",
                returncode=0)


def recorded(version, name, returncode=0):
    return Spawned((RECORDED / version / f"{name}.txt").read_text(encoding="utf-8"),
                   returncode=returncode)


class Bench:
    def __init__(self, tmp_path, monkeypatch):
        tools = tmp_path / "tools"
        tools.mkdir()
        self.program, self.tmp_path = str(tools / "JLinkExe"), tmp_path
        Path(self.program).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        os.chmod(self.program, 0o755)
        monkeypatch.setenv("PATH", str(tools))
        for name in ("TAN_JLINK", reset_cmd.PLACE_ENV):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)
        self.probes, self.listings, self.answers = [PROBE], [LISTING], [DP_OK]
        self.sent: list[str] = []
        self.limits: list[float] = []

    def _spawn(self, argv, script, timeout, exe, **_kw):
        self.sent.append(script)
        self.limits.append(timeout)
        queue = self.listings if script == jlink_runner.LISTING else self.answers
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def _enumerate(self):
        if isinstance(self.probes, Exception):
            raise self.probes
        return self.probes

    def run(self, command, serial=None, usb=None, jlink=None):
        """`(exit code, data, issues)` of `reset` or `probe <command>`."""
        if command == "reset":
            result = reset_cmd._run(100, serial, usb, jlink, str(self.tmp_path),
                                    enumerate_probes=self._enumerate)
        else:
            verb, *args = command.split()
            address = args[0] if args and args[0] != "--attach" else None
            result = probe_cmd._run(
                verb, address, "1" if address else None, None, str(self.tmp_path / "build"), serial,
                usb, jlink, str(self.tmp_path), enumerate_probes=self._enumerate,
                attach="--attach" in args)
        return result[:3]

    def sessions(self):
        return [s for s in self.sent if s != jlink_runner.LISTING]


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


def error(issues):
    return next(i for i in issues if i.severity == "error")


# ── J-Link did not run ──────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_program_that_cannot_start_is_not_called_missing(bench, command):
    bench.listings = [Spawned(started=False, stderr="could not spawn: Permission denied",
                              error="Permission denied")]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "jlink-not-started"
    assert error(issues).message == (
        f"The J-Link program {bench.program} could not be started (Permission denied). Correct "
        "that, or name another program with --jlink.")
    assert len(bench.sent) == 1


@pytest.mark.parametrize("by_env", [False, True])
@pytest.mark.parametrize("name,what", [
    ("empty", "is a folder, not a program file"), ("gone/JLinkExe", "is no file")])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_named_program_that_is_none_is_named(bench, monkeypatch, command, name, what, by_env):
    (bench.tmp_path / "empty").mkdir()
    named, option = str(bench.tmp_path / name), "TAN_JLINK" if by_env else "--jlink"
    if by_env:
        monkeypatch.setenv("TAN_JLINK", named)
    rc, data, issues = bench.run(command, jlink=None if by_env else named)
    assert rc == 1 and data["connection"]["cause"] == "jlink-missing" and bench.sent == []
    assert error(issues).message == (
        f"{option} names {named}, which {what}. Point {option} at SEGGER's JLinkExe (JLink.exe on "
        "Windows) or at a wrapper for it.")


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_recorded_busy_probe(bench, command, version):
    """OpenOCD held the USB interface; J-Link ended with exit code 0."""
    bench.answers = [recorded(version, "probe-busy")]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "probe-busy" and len(bench.sessions()) == 1
    assert error(issues).message == (
        "Another program seems to use the J-Link probe. Close it, for example OpenOCD or another "
        "debugger, and run the command again.")
    assert error(issues).code != "probe.jlink-crashed"


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_recorded_probe_that_does_not_open_is_not_a_missing_chip(bench, command, version):
    """`Connecting to J-Link ...FAILED` without a reason: the script named a wrong serial."""
    bench.answers = [recorded(version, "wrong-serial")]
    rc, data, _i = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "probe-not-opened"


@pytest.mark.parametrize("answer", ["ERROR: Command not found.", "FAILED (returned: -1)"])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_refused_firmware_block_stops_before_the_session(bench, command, answer):
    bench.listings = [Spawned(f"J-Link>exec DisableAutoUpdateFW\n{answer}\n"
                              + LISTING.stdout, returncode=0)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "firmware-block-failed"
    assert bench.sessions() == [] and error(issues).message == (
        f"J-Link refused `exec DisableAutoUpdateFW` ({answer}), so it could change the "
        "firmware of the probe. Install another J-Link version, or name one with --jlink.")


def test_a_crash_of_v974_says_to_install_a_newer_one(bench):
    bench.answers = [recorded("V9.74", "crash-flash-ram", 139)]
    rc, data, issues = bench.run("identify")
    assert rc == 1 and data["connection"]["cause"] == "jlink-crashed" and len(bench.sessions()) == 3
    assert error(issues).message == (
        "The J-Link program crashed (exit 139) on each of 3 tries. J-Link V9.74 crashes now and "
        "then when it opens the probe, so install a newer one.")


def test_a_crashed_reset_without_a_reset_command_says_so(bench):
    bench.answers = [recorded("V9.74", "crash-flash-ram", 139)]
    rc, _d, issues = bench.run("reset")
    assert rc == 1 and len(bench.sessions()) == 1 and error(issues).message == (
        "The J-Link program crashed (exit 139). No reset command was seen in the output of "
        "J-Link, so run the command again.")


# ── which probe ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["reset", "identify", "read 0x80010000"])
def test_no_probe_starts_no_session(bench, command):
    bench.probes, bench.listings = [], [Spawned(DONE, returncode=0)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "no-probe" and bench.sessions() == []
    assert error(issues).message == (
        "No J-Link probe was found. Connect the probe over USB and run the command again.")


def test_a_failed_listing_before_a_read_does_not_talk_about_writing(bench):
    bench.listings = [Spawned(LISTING.stdout, returncode=3)]
    rc, _d, issues = bench.run("read 0x80010000")
    assert rc == 1 and bench.sessions() == []
    assert error(issues).code == "flash.probe-verify-failed"
    assert "writ" not in error(issues).message.lower()


@pytest.mark.parametrize("command", ["reset", "read 0x80010000"])
def test_several_probes(bench, command):
    bench.probes = [OTHER, PROBE]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "several-probes" and bench.sent == []
    assert error(issues).message == (
        "Several J-Link probes are connected and tan cannot tell which one to use. Choose one with "
        "--probe-usb-path or --probe-serial. Found: 3-4.1 (serial 999000001), 3-4.2 (serial 0).")


@pytest.mark.parametrize("command", ["reset", "read 0x80010000"])
def test_a_shared_serial_is_no_way_to_choose(bench, command):
    bench.probes = [JLinkProbe("3-4.1", "0"), PROBE]  # one serial, written in two ways
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "several-probes" and bench.sent == []
    assert error(issues).message == (
        "Several J-Link probes with the same serial are connected and tan cannot tell which one to "
        "use. Unplug the others, or choose one with --probe-usb-path and a J-Link wrapper that shows only "
        "that probe. Found: 3-4.1 (serial 0), 3-4.2 (serial 0).")


@pytest.mark.parametrize("command", ["reset", "read 0x80010000"])
@pytest.mark.parametrize("other,advice", [
    (SERIAL, "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Unplug "
             "the others, or use a J-Link wrapper that shows only the wanted probe."),
    ("000999000001", "Several J-Link probes are connected and tan cannot tell which one to use. "
                     "Choose one with --probe-serial.")])
def test_several_probes_that_only_j_link_can_list(bench, command, other, advice):
    """tan cannot list the USB devices of this computer, so a USB path does not help either."""
    second = f"J-Link[1]: Connection: USB, Serial number: {other}, ProductName: J-Link\n"
    bench.probes, bench.listings = None, [Spawned(LISTING.stdout + second, returncode=0)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "several-probes" and bench.sessions() == []
    assert error(issues).message == f"{advice} Found: {SERIAL}, {other}."


@pytest.mark.parametrize("command", ["reset", "read 0x80010000"])
def test_probes_that_share_a_serial(bench, command):
    bench.probes = [PROBE, JLinkProbe("3-9", SERIAL)]
    rc, data, issues = bench.run(command, usb="3-4.2")
    assert rc == 1 and data["connection"]["cause"] == "several-probes" and bench.sessions() == []
    assert error(issues).code == "flash.probe-ambiguous" and error(issues).message == (
        "Several J-Link probes have the same serial, and J-Link cannot tell them apart. Use a "
        "J-Link wrapper that shows only the wanted probe and prints "
        f"TAN_PROBE_ISOLATED_USB_PATH=3-4.2. Found: 3-4.2, 3-9. J-Link program: {bench.program}.")


@pytest.mark.parametrize("command", ["reset", "read 0x80010000"])
def test_a_wrong_serial_is_not_a_lost_probe(bench, command):
    rc, data, issues = bench.run(command, serial="123")
    assert rc == 1 and data["connection"]["cause"] == "no-probe" and bench.sent == []
    assert error(issues).code == "flash.probe-not-found" and error(issues).message == (
        "There is no J-Link probe with serial 123. Check the serial and the cable, then run the "
        "command again. Found: 3-4.2 (serial 0).")
    bench.probes = None  # a host that cannot list USB devices: J-Link's own list decides
    rc, data, issues = bench.run(command, serial="123")
    assert rc == 1 and data["connection"]["cause"] == "no-probe" and len(bench.sent) == 1
    assert error(issues).message == (
        "J-Link does not find the probe with serial 123. Check --probe-serial and the cable, then "
        f"run the command again. Found: {SERIAL}.")


def test_an_unknown_reason_has_no_cause(bench):
    bench.probes = ProbeEnumerationError("3-4.2: idVendor is unreadable")
    rc, data, issues = bench.run("reset")
    assert rc == 1 and data["connection"]["cause"] is None and "idVendor" in error(issues).message


@pytest.mark.parametrize("answer", [
    "Read DP register 0 = ERROR\n",  # recorded with V10.16 on a probe without a board
    "Read DP register 0 = 0x00000000\n", "Read DP register 0 = 0xFFFFFFFF\n"])
@pytest.mark.parametrize("command", ["identify", "identify --attach"])
def test_a_chip_that_does_not_answer(bench, command, answer):
    bench.answers = [Spawned(f"S/N: 000000000\nVTref=1.780V\n{answer}{DONE}", returncode=0)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and error(issues).code == "probe.dpidr-unread" and len(bench.sessions()) == 1
    assert data["connection"]["cause"] == "chip-not-answering"
    assert error(issues).message == (
        "The probe works, but the chip does not answer. Check that a board is connected and "
        "switched on, and check the debug cable, then run the command again. J-Link measured a "
        "target voltage of 1.8 V, but that does not prove that a board is connected or switched on.")


@pytest.mark.parametrize("answer", ["", "Unknown command.\n", "DP[0]: 4C013477\n"])
def test_an_id_tan_cannot_find_says_nothing_about_the_board(bench, answer):
    """SYNTHETIC: no failed read is shown, so a newer J-Link may only word its answer
    differently."""
    bench.answers = [Spawned(f"S/N: 000000000\nVTref=1.780V\n{answer}{DONE}", returncode=0)]
    rc, data, issues = bench.run("identify")
    assert rc == 1 and error(issues).code == "probe.dpidr-unread"
    assert data["connection"]["cause"] is None and error(issues).message == (
        "tan could not find the chip's ID in the output of J-Link. Run the command again. If the "
        "result is the same, use another J-Link version and report the transcript to Alp Lab. The "
        f"J-Link transcript is {data['transcriptPath']}.")


@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_j_link_program_that_cannot_run_is_quoted(bench, command):
    line = "JLinkExe: error while loading shared libraries: libudev.so.1: cannot open"
    bench.listings = [Spawned(stderr=f"{line}\n", returncode=127)]
    rc, _data, issues = bench.run(command)
    assert rc == 1 and error(issues).message == (
        f"The J-Link program or its wrapper ({bench.program}) stopped before J-Link started (exit "
        f"127): `{line}`. tan has not checked this cause. Correct what this line names, then run the "
        "command again.")


@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_wrapper_that_stops_before_j_link_starts(bench, command):
    """SYNTHETIC. Its guess at the cause is not repeated, because tan did not check it."""
    bench.listings = [Spawned(stderr="wrap: no answer\n  The board is POWERED OFF.\n", returncode=5)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] is None and bench.sessions() == []
    assert error(issues).code == "flash.probe-verify-failed" and error(issues).message == (
        f"The J-Link program or its wrapper ({bench.program}) stopped before J-Link started (exit "
        "5): `wrap: no answer`. tan has not checked this cause. The probe is on USB. Correct what this "
        "line names, for example close another program that uses the probe, then run the command again.")


@pytest.mark.parametrize("command,harm", [
    ("reset", " The wrong board may have been changed."), ("identify", "")])
def test_a_session_that_opened_another_probe(bench, command, harm):
    bench.answers = [Spawned(a.stdout.replace("S/N: 000000000", "S/N: 999000001"), returncode=0)
                     for a in ((RESET_OK if command == "reset" else DP_OK),)]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "probe-changed" and len(bench.sessions()) == 1
    assert error(issues).code == "flash.probe-verify-failed" and error(issues).message == (
        f"J-Link opened another probe (serial 999000001) than the one tan checked (serial {SERIAL}, "
        f"USB path 3-4.2).{harm} Check which board is connected before you run the command again.")


# ── the board ───────────────────────────────────────────────────────────────


def test_a_reset_of_a_board_without_power_fails(bench):
    bench.answers = [Spawned(RESET_OK.stdout.replace("1.780V", "0.000V"), returncode=0)]
    rc, data, issues = bench.run("reset")
    assert rc == 1 and data["connection"]["cause"] == "no-target-power"
    assert error(issues).message == (
        "The probe works, but the board has no power (target voltage 0.0 V). Switch the board on, "
        "check the debug cable and run the command again.")


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("command", ["identify", "identify --attach", "reset"])
def test_a_recorded_board_without_power(bench, command, version):
    """J-Link ends well (exit 0). The measured voltage decides, not the words beside it."""
    bench.answers = [recorded(version, "no-power")]
    rc, data, issues = bench.run(command)
    assert rc == 1 and data["connection"]["cause"] == "no-target-power"
    assert len(bench.sessions()) == 1 and error(issues).message == (
        "The probe works, but the board has no power (target voltage 0.0 V). Switch the board on, "
        "check the debug cable and run the command again.")


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
@pytest.mark.parametrize("command", ["identify --attach", "read 0x80010000"])
def test_a_recorded_failed_connect_runs_once(bench, command, version):
    """The recordings select no probe. The connect under reset in them reset the board."""
    bench.answers = [recorded(version, "connect-wrong-ap")]
    if "--attach" in command:
        bench.answers.insert(0, DP_OK)
    rc, data, issues = bench.run(command)
    assert rc == 1 and sum("connect" in s.split() for s in bench.sessions()) == 1
    assert data["connection"]["cause"] == "core-unreachable"
    [note] = [i for i in issues if i.code == "probe.connect-under-reset"]
    assert "resets the board" in note.message and error(issues).message == (
        "J-Link reset the board while it connected, and could not connect to the core. The board "
        "was reset, so Linux, if it was running, restarted too. "
        "The board needs no power cycle. Run the "
        "command again. If the result is the same, check the selected core.")


@pytest.mark.parametrize("ending", [{"returncode": 139}, {"timed_out": True}])
@pytest.mark.parametrize("command", ["identify --attach", "read 0x80010000"])
def test_a_connect_that_may_have_run_is_not_repeated(bench, command, ending):
    cut = recorded("V9.74", "connect").stdout.split("CPUID register")[0]
    bench.answers = [Spawned(cut, **ending)]
    if "--attach" in command:
        bench.answers.insert(0, DP_OK)
    rc, _d, _i = bench.run(command)
    assert rc == 1 and sum("connect" in s.split() for s in bench.sessions()) == 1


# ── what is reported beside the error ───────────────────────────────────────


@pytest.mark.parametrize("command", ["reset", "identify"])
@pytest.mark.parametrize("first,text", [
    ([Spawned(timed_out=True), LISTING], "timed out in the probe check before the "),
    ([Spawned(("SEGGER J-Link Commander V10.16 (Compiled x)\n") * 2 + LISTING.stdout,
              returncode=0)], "wrapper started J-Link 2 times in the probe check"),
])
def test_a_hidden_retry_is_reported(bench, command, first, text):
    bench.listings, bench.answers = list(first), [RESET_OK if command == "reset" else DP_OK]
    rc, _d, issues = bench.run(command)
    [note] = [i for i in issues if i.code == "probe.jlink-retried"]
    assert rc == 0 and note.severity == "info" and text in note.message


@pytest.mark.parametrize("command", ["reset", "identify"])
def test_the_wrappers_own_retries_are_reported(bench, command):
    bench.answers = [Spawned(returncode=7)]
    rc, _d, issues = bench.run(command)
    assert rc == 1 and "every try crashed (exit 7)" in next(
        i.message for i in issues if i.code == "probe.jlink-retried")


def test_reset_reports_a_transcript_it_could_not_write(bench, monkeypatch):
    (bench.tmp_path / "file").write_text("not a directory")
    monkeypatch.setenv("XDG_CACHE_HOME", str(bench.tmp_path / "file"))
    bench.answers = [RESET_OK]
    rc, data, _i = bench.run("reset")
    assert rc == 0 and data["transcriptError"] and data["connection"]["transcriptPath"] is None


def test_reset_pins_the_probe_it_checked(bench):
    """Without a USB list and a serial, the pulse goes to the probe of the check."""
    bench.probes, bench.answers = None, [RESET_OK]
    rc, data, _i = bench.run("reset")
    [script] = bench.sessions()
    assert rc == 0 and script.startswith(f"SelectEmuBySN {SERIAL}\nr0\n")
    assert data["script"] == ["exec DisableAutoUpdateFW", *script.splitlines()]


@pytest.mark.parametrize("probes", [None, []])
@pytest.mark.parametrize("command", ["reset", "identify"])
def test_the_serial_that_was_used_is_reported(bench, command, probes):
    """No serial was given, and tan does not see the probe on USB: J-Link's list has it."""
    bench.probes, bench.answers = probes, [RESET_OK if command == "reset" else DP_OK]
    rc, data, _i = bench.run(command)
    assert rc == 0 and data["probe"]["serial"] == SERIAL


# ── the output does not prove it ────────────────────────────────────────────


@pytest.mark.parametrize("line", [
    "Error occurred: Could not connect to the device.\n", "Some new wording.\n", ""])
def test_an_attach_without_a_core_fails(bench, line):
    """SYNTHETIC: it exits 0 and runs to its end; `--core` is not given."""
    bench.answers = [DP_OK, Spawned(DP_OK.stdout.replace(DONE, line + DONE), returncode=0)]
    rc, data, issues = bench.run("identify --attach")
    assert rc == 1 and data["connection"]["cause"] == "core-unreachable"
    assert error(issues).code == "probe.failed" and error(issues).message == (
        "The probe works, but it cannot connect to the core. Check the debug cable, reset the "
        "board and run the command again.")


def test_a_probe_that_does_not_open_is_not_a_crash(bench):
    bench.answers = [Spawned("Cannot connect to J-Link.\n", returncode=1)]
    rc, data, issues = bench.run("identify")
    assert rc == 1 and data["connection"]["cause"] == "probe-not-opened"
    assert error(issues).code == "probe.failed" and error(issues).message == (
        "J-Link found the probe but could not open it. Close other programs that use it, or unplug "
        "it and plug it in, then run the command again.")


def test_a_reset_without_a_serial_line_succeeds_with_a_note(bench):
    bench.answers = [Spawned(RESET_OK.stdout.replace("S/N: 000000000\n", ""), returncode=0)]
    rc, _d, issues = bench.run("reset")
    [note] = [i for i in issues if i.code == "reset.probe-not-confirmed"]
    assert rc == 0 and note.severity == "info" and note.message == (
        "The pulse was sent, but the output of J-Link has no `S/N:` line, so tan could not confirm "
        "which probe sent it. Check that the right board was reset.")
    bench.answers = [RESET_OK]
    assert "reset.probe-not-confirmed" not in [i.code for i in bench.run("reset")[2]]


@pytest.mark.parametrize("command", ["reset", "identify"])
def test_a_j_link_that_may_still_run_is_reported_beside_success(bench, command):
    done = RESET_OK if command == "reset" else DP_OK
    bench.answers = [Spawned(done.stdout, returncode=0, stopped=False)]
    rc, _d, issues = bench.run(command)
    [note] = [i for i in issues if i.code == "probe.jlink-not-stopped"]
    assert rc == 0 and note.severity == "warning" and note.message == (
        "A J-Link program of this command could not be stopped, so it may still hold the probe. "
        "End the J-Link process before you use the probe again.")


@pytest.mark.parametrize("where", ["listing", "session"])
@pytest.mark.parametrize("answer", ["OK (returned: 1)", "OK (returned: 7)", "ERROR (returned: 1)"])
@pytest.mark.parametrize("command", ["reset", "identify", "identify --attach"])
def test_an_unknown_answer_to_the_firmware_block_is_reported_once(bench, command, answer, where):
    """SYNTHETIC. The command still succeeds."""
    echo = f"J-Link>exec DisableAutoUpdateFW\n{answer}\n"
    done = {"reset": RESET_OK, "identify": DP_OK}.get(command) or recorded("V9.74", "connect")
    bench.answers = [Spawned(echo * (where == "session") + done.stdout, returncode=0)]
    bench.listings = [Spawned(echo * (where == "listing") + LISTING.stdout, returncode=0)]
    rc, _d, issues = bench.run(command)
    [note] = [i for i in issues if i.code == "probe.firmware-block-unconfirmed"]
    assert rc == 0 and note.severity == "warning" and note.message == (
        f"J-Link answered `exec DisableAutoUpdateFW` with `{answer}`, which tan does not know, so "
        "it cannot confirm that the probe's firmware is protected.")


def test_the_time_limit_of_a_pulse_includes_its_length(bench):
    bench.answers = [RESET_OK]
    reset_cmd._run(10000, None, None, None, str(bench.tmp_path), enumerate_probes=bench._enumerate)
    assert bench.limits[-1] == 190.0


def test_a_timed_out_pulse_may_hold_the_board_in_reset(bench):
    bench.answers = [Spawned("J-Link>r0\n", timed_out=True)]
    rc, _d, issues = bench.run("reset")
    assert rc == 1 and len(bench.sessions()) == 1 and error(issues).message == (
        "The J-Link program did not finish within 180 s and tan stopped it. The board may still be "
        "held in reset, so run `tan reset` again, which ends with the release, or switch the board "
        "off and on.")


# ── the selection refused ───────────────────────────────────────────────────


def test_a_serial_from_the_manifest_is_not_blamed_on_the_option(bench, monkeypatch):
    monkeypatch.setattr(probe_cmd, "_load_slices", lambda _root: (
        [("m55_he", {"jlink_serial": "123"})], True, None, ("", None)))
    bench.probes = None
    rc, _d, issues = bench.run("identify")
    assert rc == 1 and error(issues).message == (
        "J-Link does not find the probe with serial 123. Check `jlink_serial` in the build's system "
        f"manifest and the cable, then run the command again. Found: {SERIAL}.")


@pytest.mark.parametrize("serial,usb,probes,message", [
    ("123", "3-4.2", None, (
        "The probe at USB path 3-4.2 has the serial 000000000000, but --probe-serial names another "
        "one. Give only one of the two options, or matching ones. Found: 3-4.2 (serial 0).")),
    ("1;2", None, None, (
        "The value of --probe-serial is not a J-Link serial number. Give the number that is printed "
        "on the probe.")),
    (None, None, ProbeEnumerationError("3-4.2: idVendor is unreadable"), (
        "tan cannot read the USB device tree reliably (3-4.2: idVendor is unreadable), so it does "
        "not know which probe is connected. Correct that and run the command again.")),
])
def test_no_message_talks_about_writing(bench, serial, usb, probes, message):
    bench.probes = probes or bench.probes
    rc, _d, issues = bench.run("reset", serial=serial, usb=usb)
    assert rc == 1 and bench.sent == [] and error(issues).message == message
