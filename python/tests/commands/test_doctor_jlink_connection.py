# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1694: `tan doctor` tests the connection to the board, read-only: the probe, the
board's power and the chip's SW-DP ID. No hardware: `jlink_runner.spawn` answers from a list;
"recorded" text is from `fixtures/jlink_transcripts`, everything else is synthetic."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.commands import doctor_cmd, flash_cmd, jlink_runner
from tan.commands.doctor_jlink import Commander, connection_verdict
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
        f"The J-Link probe (serial {SERIAL}) and the chip answer: SW-DP ID 0x4C013477 (Alif "
        "Ensemble), target voltage 1.8 V. The core and the console were not tested.")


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


def test_a_chip_that_does_not_answer(bench):
    bench.answers = [Spawned(f"S/N: 000000000\nVTref=1.780V\n{DONE}", returncode=0)]
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail == (
        "The probe works, but the chip does not answer. Check the debug cable and the board's "
        "power, and run the command again.")


@pytest.mark.parametrize("probes", [[], None])
def test_no_probe(bench, probes):
    bench.probes, bench.listing = probes, listed()
    status, detail, _fix = bench.verdict()
    assert status == "warn" and detail.startswith("No J-Link probe was found.")


@pytest.mark.parametrize("visible", [True, False])
def test_several_probes_are_listed_and_none_is_chosen(bench, visible):
    bench.probes = [PROBE, OTHER] if visible else None
    bench.listing = listed(SERIAL, OTHER.serial)
    status, detail, _fix = bench.verdict()
    found = "3-4.1 (serial 999000001), 3-4.2 (serial 0)" if visible else f"{SERIAL}, {OTHER.serial}"
    assert status == "warn" and detail.startswith("Several J-Link probes") and found in detail
    assert set(bench.sent) <= {jlink_runner.LISTING}
    assert "`tan doctor` does not have these options; `tan flash`, `tan probe` and" in detail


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


# ── in the report ───────────────────────────────────────────────────────────


def test_nothing_is_tested_without_a_commander(bench):
    assert bench.verdict(Commander()) == ("unknown", "Not tested: tan has no J-Link program to run.",
                                          None)
    assert bench.sent == []


def test_doctor_reports_the_connection_after_the_program(bench, monkeypatch):
    monkeypatch.setattr(doctor_cmd, "find_commander", lambda _dir: Commander("/x/JLinkExe"))
    bench.answers = [Spawned("SEGGER J-Link Commander V9.50 (Compiled x)\n", returncode=0),
                     recorded("V10.16", "no-power")]
    checks = doctor_cmd._collect(None, workspace_root=str(bench.project))
    names = [c.name for c in checks]
    assert names.index("jlinkConnection") == names.index("jlink") + 1
    check = checks[names.index("jlinkConnection")]
    assert check.status == "warn" and "no power" in check.detail and check.scope == "host"
    [issue] = [i for i in doctor_cmd.checks_to_issues([check])]
    assert issue.code == "doctor.jlink-connection" and issue.severity == "warning"
