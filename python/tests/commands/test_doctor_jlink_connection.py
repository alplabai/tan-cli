# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1694: `tan doctor` tests the connection to the board, read-only: the probe, the
board's power and the chip's SW-DP ID. No hardware: `jlink_runner.spawn` answers from a list;
"recorded" text is from `fixtures/jlink_transcripts`, everything else is synthetic."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from tan.commands import doctor_cmd, flash_cmd, jlink_runner
from tan.commands.doctor_jlink import Commander, banner_version, connection_verdict, jlink_banner
from tan.commands.jlink_process import Spawned
from tan.core.jlink_probe import JLinkProbe, ProbeEnumerationError

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
VERSIONS = pytest.mark.parametrize("version", ["V9.74", "V10.16"])
SERIAL = "000000000000"  # as in the recordings
PROBE, OTHER = JLinkProbe("3-4.2", SERIAL), JLinkProbe("3-4.1", "000999000001")
DONE = "Script processing completed.\n"
DP_OK = Spawned(f"S/N: 000000000\nVTref=1.780V\nRead DP register 0 = 0x4C013477\n{DONE}",
                returncode=0)
CRASH = Spawned("J-Link>exec DisableAutoUpdateFW\nConnecting to J-Link ...O.K.\nS/N: 000000000\n",
                returncode=139)
#: Commands that attach to, halt, reset or change something on the board.
TOUCHING = {"connect", "h", "halt", "r", "r0", "r1", "rx", "go", "g", "loadbin", "loadfile", "w1",
            "w2", "w4", "wreg", "setpc", "erase"}


def listed(*serials):
    return Spawned("".join(
        f"J-Link[{n}]: Connection: USB, Serial number: {s}, ProductName: J-Link\n"
        for n, s in enumerate(serials)), returncode=0)


def recorded(version, name):
    return Spawned((RECORDED / version / f"{name}.txt").read_text(encoding="utf-8"), returncode=0)


class Bench:
    def __init__(self, tmp_path, monkeypatch):
        self.project = tmp_path / "app"
        self.project.mkdir()
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)
        monkeypatch.setattr(flash_cmd, "enumerate_jlinks", self._enumerate)
        self.probes, self.listing, self.answers = [PROBE], listed(SERIAL), [DP_OK]
        self.sent: list[str] = []

    def _spawn(self, argv, script, timeout, exe, **_kw):
        self.sent.append(script)
        if script == jlink_runner.LISTING:
            return self.listing
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def _enumerate(self):
        if isinstance(self.probes, Exception):
            raise self.probes
        return self.probes

    def manifest(self, **flash_args):
        (self.project / "build").mkdir()
        lines = "".join(f"      {k}: '{v}'\n" for k, v in flash_args.items())
        (self.project / "build" / "system-manifest.yaml").write_text(
            "schema_version: 1\nsku: X\nslices:\n  - core_id: a\n    os: zephyr\n"
            f"    flash_method: zephyr_west_flash\n    flash_args:\n{lines}", encoding="utf-8")

    def manifest_text(self, line):
        """`flash_args` with one line exactly as written."""
        self.manifest()
        manifest = self.project / "build" / "system-manifest.yaml"
        manifest.write_text(f"{manifest.read_text(encoding='utf-8')}      {line}\n", encoding="utf-8")

    def verdict(self, commander=Commander("/x/JLinkExe")):
        return connection_verdict(commander, str(self.project))


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


# ── it works ────────────────────────────────────────────────────────────────


@VERSIONS
def test_a_board_that_answers_passes(bench, version):
    """The recording has the same DP-level read in front of a `connect`."""
    bench.answers = [recorded(version, "connect")]
    status, detail, fix = bench.verdict()
    assert (status, fix) == ("pass", None)
    assert detail == (
        f"The J-Link probe (serial {SERIAL}) and the chip answer: SW-DP ID 0x4C013477 (the ID "
        "that an Alif Ensemble E8 has), target voltage 1.8 V. The core and the console were not "
        "tested.")


def test_it_changes_nothing_on_the_board(bench):
    bench.verdict()
    assert bench.sent == [
        jlink_runner.LISTING, f"SelectEmuBySN {SERIAL}\nsi SWD\nspeed 4000\nSWDSelect\n"
        "SWDReadDP 0\nexit\n"]
    verbs = {ln.split()[0].lower() for s in bench.sent for ln in s.splitlines()}
    assert not verbs & TOUCHING


def test_a_host_that_cannot_list_usb_devices_uses_the_only_probe(bench):
    bench.probes = None
    assert bench.verdict()[0] == "pass" and bench.sent[1].startswith(f"SelectEmuBySN {SERIAL}\n")


def test_a_hidden_repeat_is_reported(bench):
    bench.answers = [CRASH, DP_OK]
    status, detail, _fix = bench.verdict()
    assert status == "pass" and "2 tries in all" in detail


# ── what the project's build expects ────────────────────────────────────────


@pytest.mark.parametrize("expected,status", [("0x4C013477", "pass"), ("0x6BA02477", "warn")])
def test_the_chip_is_compared_with_the_projects_build(bench, expected, status):
    bench.manifest(expect_dpidr=expected)
    got, detail, _fix = bench.verdict()
    assert got == status
    assert ("as the project's build expects" in detail) == (status == "pass")
    if status == "warn":
        assert detail == (
            "The chip that answered has the SW-DP ID 0x4C013477, but the project's build expects "
            "0x6BA02477. Connect the board that the project is for, or build for this one.")


def test_the_projects_probe_is_the_one_tested(bench):
    bench.probes = [PROBE, OTHER]
    bench.listing = listed(SERIAL, OTHER.serial)
    bench.manifest(jlink_serial=OTHER.serial)
    bench.answers = [Spawned(DP_OK.stdout.replace("S/N: 000000000", "S/N: 999000001"),
                             returncode=0)]
    status, detail, _fix = bench.verdict()
    assert status == "pass" and OTHER.serial in detail


# ── it does not work: always a warning ──────────────────────────────────────


@VERSIONS
def test_a_board_without_power(bench, version):
    bench.answers = [recorded(version, "no-power")]
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail == (
        "The probe works, but the board has no power (target voltage 0.0 V). Switch the board on, "
        "check the debug cable and run the command again.")


@VERSIONS
def test_a_busy_probe(bench, version):
    bench.answers = [recorded(version, "probe-busy")]
    status, detail, fix = bench.verdict()
    assert status == "warn" and detail.startswith("Another program seems to use the J-Link probe.")
    assert fix.startswith("Correct this, then test the connection alone with `tan probe identify`. "
                          "The J-Link transcript is ") and Path(fix.split(" is ")[1][:-1]).is_file()


@pytest.mark.parametrize("volts,measured", [
    ("VTref=1.780V\n", " J-Link measured a target voltage of 1.8 V, but that does not prove that a "
     "board is connected or switched on."), ("", "")])
def test_a_chip_that_does_not_answer(bench, volts, measured):
    """`Read DP register 0 = ERROR` is recorded (V10.16) on a probe without a board, where J-Link
    still measured 1.780 V."""
    bench.answers = [Spawned(f"S/N: 000000000\n{volts}Read DP register 0 = ERROR\n{DONE}",
                             returncode=0)]
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail == (
        "The probe works, but the chip does not answer. Check that a board is connected and "
        f"switched on, and check the debug cable, then run the command again.{measured}")


@pytest.mark.parametrize("probes", [[], None])
def test_no_probe(bench, probes):
    """No wrapper: with a USB list tan sees it itself, else J-Link's empty list says so."""
    bench.probes, bench.listing = probes, listed()
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail == (
        "No J-Link probe was found. Connect the probe over USB and run the command again.")
    assert bench.sent == ([] if probes == [] else [jlink_runner.LISTING])


#: SYNTHETIC: a wrapper that guesses a cause and never starts J-Link.
WRAPPER_STOP = Spawned(stderr="wrap: could not read the firmware of the probe.\n"
                       "  The usual cause is that the board is POWERED OFF.\n", returncode=5)


@pytest.mark.parametrize("probes,on_usb", [([PROBE], " The probe is on USB."), (None, "")])
def test_a_wrapper_that_stops_is_quoted_with_its_first_line_only(bench, probes, on_usb):
    bench.probes, bench.listing = probes, WRAPPER_STOP
    status, detail, fix = bench.verdict()
    assert status == "warn" and "POWERED OFF" not in detail + fix
    assert detail == (
        "The J-Link program or its wrapper (/x/JLinkExe) stopped before J-Link started (exit 5): "
        "`wrap: could not read the firmware of the probe.`. tan has not checked this cause."
        f"{on_usb} Correct what this line names, for example close another program that uses the probe, "
        "then run the command again.")


def test_an_id_tan_cannot_find_says_nothing_about_the_board(bench):
    """SYNTHETIC: a newer J-Link words the answer differently."""
    bench.answers = [Spawned(f"S/N: 000000000\nDP[0]: 4C013477\n{DONE}", returncode=0)]
    status, detail, fix = bench.verdict()
    assert status == "warn" and fix.startswith(
        "Test the connection alone with `tan probe identify`. The J-Link transcript is ")
    assert detail == (
        "tan could not find the chip's ID in the output of J-Link. Run the command again. If the "
        "result is the same, use another J-Link version and report the transcript to Alp Lab.")


def test_a_wrapper_that_stops_without_a_probe_on_usb(bench):
    bench.probes, bench.listing = [], WRAPPER_STOP
    assert bench.verdict()[1].startswith("No J-Link probe was found.")


def test_a_version_the_wrapper_kept_back_is_no_version_problem(bench, monkeypatch):
    monkeypatch.setattr(doctor_cmd, "find_commander", lambda _dir: Commander("/x/JLinkExe"))
    bench.answers = [WRAPPER_STOP]
    checks = doctor_cmd._collect(None, workspace_root=str(bench.project))
    [check] = [c for c in checks if c.name == "jlink"]
    assert check.status == "warn" and check.detail == (
        "J-Link tools found at /x/JLinkExe, but the program there stopped before J-Link started, so "
        "tan could not read the version: `wrap: could not read the firmware of the probe.`.")
    assert "V9.46" not in check.fix and "tan doctor" in check.fix


@pytest.mark.parametrize("visible", [True, False])
def test_several_probes_are_listed_and_none_is_chosen(bench, visible):
    bench.probes = [PROBE, OTHER] if visible else None
    bench.listing = listed(SERIAL, OTHER.serial)
    status, detail, _fix = bench.verdict()
    found = "3-4.1 (serial 999000001), 3-4.2 (serial 0)" if visible else f"{SERIAL}, {OTHER.serial}"
    assert status == "warn" and detail.startswith("Several J-Link probes") and found in detail
    assert set(bench.sent) <= {jlink_runner.LISTING}
    options = "--probe-usb-path or --probe-serial" if visible else "--probe-serial"
    assert f"Choose one with {options}." in detail


@pytest.mark.parametrize("option", [
    {"probe_serial": OTHER.serial}, {"probe_usb_path": "3-4.1"}])
def test_one_of_several_probes_can_be_chosen(bench, option):
    """It wins over the probe of the project's build."""
    bench.manifest(jlink_serial=SERIAL)
    bench.probes, bench.listing = [PROBE, OTHER], listed(SERIAL, OTHER.serial)
    bench.answers = [Spawned(DP_OK.stdout.replace("S/N: 000000000", "S/N: 999000001"),
                             returncode=0)]
    status, detail, _fix = connection_verdict(
        Commander("/x/JLinkExe"), str(bench.project), **option)
    assert status == "pass" and OTHER.serial in detail
    assert f"SelectEmuBySN {OTHER.serial}\n" in bench.sent[-1]


def test_a_chosen_probe_that_is_not_there(bench):
    status, detail, _fix = connection_verdict(
        Commander("/x/JLinkExe"), str(bench.project), probe_usb_path="3-9")
    assert status == "warn" and detail.startswith("There is no J-Link probe at USB path 3-9.")
    assert bench.sent == []


def test_a_program_that_cannot_start_names_the_setting_doctor_has(bench):
    bench.listing = Spawned(started=False, error="Permission denied")
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail.endswith("or name another program with TAN_JLINK.")


def test_usb_devices_that_cannot_be_read(bench):
    bench.probes = ProbeEnumerationError("x: Permission denied")
    status, detail, _fix = bench.verdict()
    assert status == "warn" and "does not know which probe is connected" in detail
    assert bench.sent == []


@pytest.mark.parametrize("bad", [{"jlink_serial": "1\nr"}, {"jlink_speed": "fast"}])
def test_a_malformed_value_in_the_manifest_is_no_traceback(bench, bad):
    bench.manifest(**{k: v.replace("\n", " ") for k, v in bad.items()})
    status, detail, _fix = bench.verdict()
    assert status == "warn" and next(iter(bad)) in detail and bench.sent == []


@pytest.mark.parametrize("flash_args", ["[1]", "text", "7", "[{jlink_serial: '1'}]"])
def test_flash_args_that_are_no_mapping_are_ignored(bench, flash_args):
    bench.manifest()
    manifest = bench.project / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "flash_args:\n", f"flash_args: {flash_args}\n"), encoding="utf-8")
    assert bench.verdict()[0] == "pass"


@pytest.mark.parametrize("value", ["TBD", "tbd", "''", "[1]", "0x", "true"])
def test_an_expected_id_that_is_no_number_compares_nothing(bench, value):
    bench.manifest_text(f"expect_dpidr: {value}")
    status, detail, _fix = bench.verdict()
    assert status == "pass" and "expects" not in detail


@pytest.mark.parametrize("value,status", [("0x4C013477", "pass"), ("0x6BA02477", "warn")])
def test_an_expected_id_without_quotes_is_compared(bench, value, status):
    """YAML reads it as a number."""
    bench.manifest_text(f"expect_dpidr: {value}")
    got, detail, _fix = bench.verdict()
    assert got == status and "expects" in detail


def test_an_unexpected_error_is_unknown_and_no_traceback(bench, monkeypatch):
    def broken(*_a, **_k):
        raise KeyError("surprise")

    monkeypatch.setattr(flash_cmd, "_flow_d_probe_selection", broken)
    status, detail, fix = bench.verdict()
    assert status == "unknown" and fix is None
    assert detail == ("Not tested: an unexpected error in tan stopped the test "
                      "(KeyError: 'surprise').")


# ── when it runs ────────────────────────────────────────────────────────────

NOT_TESTED = ("Not tested. Run `tan doctor --connection` when no other program uses the probe.")


def _doctor(bench, monkeypatch, *argv):
    """`tan doctor` with a Commander that answers; what it sent and its exit code."""
    app = typer.Typer()
    app.command()(doctor_cmd.doctor)
    monkeypatch.setattr(doctor_cmd, "find_commander", lambda _dir: Commander("/x/JLinkExe"))
    bench.answers = [Spawned("SEGGER J-Link Commander V9.74 (Compiled x)\n", returncode=0), DP_OK]
    result = CliRunner().invoke(app, ["--project", str(bench.project), *argv])
    assert result.exit_code != 5, result.output
    return result


@pytest.mark.parametrize("argv,tested", [
    ((), True), (("--connection",), True), (("--no-connection",), False),
    (("--format", "json"), False), (("--format", "json", "--no-connection"), False),
    (("--format", "json", "--connection"), True),
    # nobody watches such a run, so it does not take the probe unasked
    (("--ci",), False), (("--non-interactive",), False), (("--ci", "--connection"), True),
    (("--ci", "--probe-serial", SERIAL), True),
    # naming a probe asks for the test
    (("--format", "json", "--probe-usb-path", "3-4.2"), True),
    (("--format", "json", "--probe-serial", SERIAL), True),
    (("--no-connection", "--probe-serial", SERIAL), False)])
def test_only_text_output_or_the_option_opens_the_probe(bench, monkeypatch, argv, tested):
    """An editor runs `tan doctor --format json` by itself, also during a debug session."""
    _doctor(bench, monkeypatch, *argv)
    assert bench.sent[0] == "exit\n"  # the version: opens no probe
    assert len(bench.sent) == (3 if tested else 1)


@pytest.mark.parametrize("probes", [[], None])
def test_tan_doctor_says_that_no_probe_was_found(bench, monkeypatch, probes):
    """The whole command, with J-Link itself and no wrapper."""
    bench.probes, bench.listing = probes, listed()
    result = _doctor(bench, monkeypatch, "--format", "json", "--connection")
    checks = {c["name"]: c for c in json.loads(result.stdout)["data"]["checks"]}
    assert checks["jlinkConnection"]["status"] == "warn"
    assert checks["jlinkConnection"]["detail"].startswith("No J-Link probe was found.")
    assert "V9.74" in checks["jlink"]["detail"]


def test_a_malformed_usb_path_is_a_usage_error_as_in_tan_probe():
    app = typer.Typer()
    app.command()(doctor_cmd.doctor)
    result = CliRunner().invoke(app, ["--probe-usb-path", "nonsense"])
    assert result.exit_code == 2 and "is not a USB port path like 3-4.2" in " ".join(
        result.output.replace("│", " ").split())


def test_the_json_report_says_that_the_connection_was_not_tested(bench, monkeypatch):
    envelope = json.loads(_doctor(bench, monkeypatch, "--format", "json").stdout)
    [check] = [c for c in envelope["data"]["checks"] if c["name"] == "jlinkConnection"]
    assert (check["status"], check["detail"]) == ("unknown", NOT_TESTED)
    assert "doctor.jlink-connection" not in [i["code"] for i in envelope["issues"]]


@pytest.mark.parametrize("answer", [Spawned(timed_out=True, returncode=-1), CRASH])
def test_the_version_is_read_once(bench, monkeypatch, answer):
    """An editor stops `tan doctor` after 60 s, so a J-Link that hangs may cost 15 s once."""
    limits = []
    monkeypatch.setattr(jlink_runner, "spawn",
                        lambda _argv, _script, limit_s, *_a, **_k: limits.append(limit_s) or answer)
    assert banner_version(jlink_banner("/x/JLinkExe")) is None
    assert limits == [15]


# ── in the report ───────────────────────────────────────────────────────────


def test_nothing_is_tested_without_a_commander(bench):
    assert bench.verdict(Commander()) == ("unknown", "Not tested: tan has no J-Link program to run.",
                                          None)
    assert bench.sent == []


def test_doctor_reports_the_connection_after_the_program(bench, monkeypatch):
    monkeypatch.setattr(doctor_cmd, "find_commander", lambda _dir: Commander("/x/JLinkExe"))
    bench.answers = [Spawned("SEGGER J-Link Commander V9.50 (Compiled x)\n", returncode=0),
                     recorded("V10.16", "no-power")]
    checks = doctor_cmd._collect(None, workspace_root=str(bench.project), test_connection=True)
    names = [c.name for c in checks]
    assert names.index("jlinkConnection") == names.index("jlink") + 1
    check = checks[names.index("jlinkConnection")]
    assert check.status == "warn" and "no power" in check.detail and check.scope == "host"
    [issue] = [i for i in doctor_cmd.checks_to_issues([check])]
    assert issue.code == "doctor.jlink-connection" and issue.severity == "warning"
