# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1642: `tan probe regs` -- halt a core, read its core and fault registers,
resume it. No hardware: `jlink_runner.spawn` is a stub J-Link that echoes every script line as
`J-Link>...` (as JLinkExe does) and answers it."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import core_sizes, flash_cmd, jlink_runner, probe_cmd
from tan.commands.jlink_runner import Spawned
from tan.core import jlink_output
from tan.core import probe_regs as pr
from tests.commands.test_probe_command import (
    AT_TARGET, LOST_LINE, OPEN_CRASH, PROBE, _banner, _manifest, assert_inhibit_order, codes,
    dp_transcript, start_again,
    env,  # noqa: F401 -- `env` fixture
)
from tests.core.jlink_pin import ACCEPTED

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: DHCSR: C_DEBUGEN + S_REGRDY + S_RETIRE_ST running; + C_HALT + S_HALT (bit 17) halted.
RUNNING, HALTED = 0x01010001, 0x01030003
RESET_ST = RUNNING | (1 << 25)
#: The register dump J-Link Commander prints for `halt` / `regs` on a Cortex-M (written
#: from its documented layout; not a bench capture).
REG_DUMP = (
    "PC = 8001A60E, CycleCnt = 00000000\n"
    "R0 = 00000000, R1 = 20004C00, R2 = 00000000, R3 = 00000000\n"
    "R4 = 00000000, R5 = 00000000, R6 = 00000000, R7 = 00000000\n"
    "R8 = 00000000, R9 = 00000000, R10= 00000000, R11= 00000000\n"
    "R12= 00000000\n"
    "SP(R13)= 20004BD0, MSP= 20004BD0, PSP= 00000000, R14(LR) = FFFFFFF9\n"
    "XPSR = 61000003: APSR = nZCvq, EPSR = 01000000, IPSR = 003 (HardFault)\n"
    "CFBP = 00000000, CONTROL = 00, FAULTMASK = 00, BASEPRI = 00, PRIMASK = 00\n"
)
SCB = {0xE000ED04: (0x00000803, 0x80010000), 0xE000ED14: (0x00000200,),
       0xE000ED24: (0x00000000, 0x00008200, 0x40000000, 0x00000000, 0xE000EDF8, 0x2000F000),
       0xE000ED88: (0x00F00000,)}
UNDER_RESET = "Failed to attach to CPU. Trying connect under reset."
#: The shape of the bench SIGSEGV (JLinkExe V9.74, rc=139): the output stops in the
#: emulator open, right after `S/N:`, before `si SWD`. Synthetic serial, not a real probe.
EARLY_CRASH = ("SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)\n"
               "J-Link Command File read successfully.\nProcessing script file...\n"
               "J-Link>exec DisableAutoUpdateFW\nJ-Link>SelectEmuBySN 000999000001\n"
               "Connecting to J-Link ...O.K.\nFirmware: J-Link V13 compiled Aug 26 2026 13:07:02\n"
               "Hardware version: V13.00\nS/N: 999000001\n")
FIXTURE = (Path(__file__).resolve().parents[1] / "fixtures" / "jlink_halt_m55_he_v974.txt")


def _dump(addr, words):
    return f"{addr:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"


class RegsJlink:
    """Answers the DP-level read, the no-halt state session and the halt session."""

    def __init__(self, monkeypatch, *, ap="he", dpidr="0x4C013477", cpuid="0x411FD220",
                 before=(RUNNING, RUNNING), after_halt=HALTED, after_go=RUNNING, halt_marker=None,
                 dump=REG_DUMP, map_used=True, reset_in=None, crash_halt=False, halt_stdout=None,
                 early_crashes=0):
        self.scripts: list[str] = []
        self.ap, self.dpidr, self.cpuid, self.before = ap, dpidr, cpuid, list(before)
        self.after = [after_halt, after_go]
        self.halt_marker, self.dump, self.map_used = halt_marker, dump, map_used
        self.reset_in, self.crash_halt = reset_in, crash_halt
        #: a whole recorded halt-session stdout; and how many halt spawns crash in the
        #: emulator open, before any target command (the bench SIGSEGV)
        self.halt_stdout, self.early_crashes = halt_stdout, early_crashes
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)

    def _answer(self, line, kind, dhcsr, script):
        if line == "connect":
            out = _banner(self.ap, self.dpidr, script).replace("0x411FD220", self.cpuid)
            out = out if self.map_used else out.replace(ACCEPTED, "")
            return (UNDER_RESET + "\n" if self.reset_in == kind else "") + out
        if line == "halt":
            return f"{self.halt_marker}\n" if self.halt_marker else self.dump
        if line.startswith("mem32"):
            a, _n = (int(x.strip().rstrip(","), 16) for x in line.split()[1:3])
            if a == pr.DHCSR:
                return _dump(a, (dhcsr.pop(0),)) if dhcsr else "Could not read memory.\n"
            words = SCB.get(a)
            return _dump(a, words) if words else ""
        return ""

    def _spawn(self, argv, script, *a, **kw):
        if "ShowEmuList" in script:
            out = f"J-Link[0]: Connection: USB, Serial number: {PROBE.serial}\n"
            return Spawned(stdout=out, returncode=0)
        self.scripts.append(script)
        if "SWDReadDP" in script:
            return Spawned(returncode=0,
                                      stdout=dp_transcript(self.dpidr) + "Script processing completed.\n")
        kind = "halt" if "halt" in script.splitlines() else "state"
        if kind == "halt" and self.early_crashes:
            self.early_crashes -= 1
            return Spawned(stdout=EARLY_CRASH, returncode=139,
                                      stderr="Segmentation fault (core dumped)\n")
        if kind == "halt" and self.halt_stdout is not None:
            return Spawned(stdout=self.halt_stdout, returncode=0)
        dhcsr = list(self.before) if kind == "state" else list(self.after)
        out = ""
        for line in script.splitlines():
            out += f"J-Link>{line}\n" + self._answer(line, kind, dhcsr, script)
            if kind == "halt" and self.crash_halt and line == "halt":
                return Spawned(stdout=out, returncode=1)
        return Spawned(stdout=out + "Script processing completed.\n",
                                  returncode=0)

    def attaching(self):
        return [s for s in self.scripts if "connect" in s.splitlines()]

    def halted(self):
        return [s for s in self.scripts if "halt" in s.splitlines()]


def _regs(tmp_path, *, core="m55_he", build_root=None, **kw):
    return probe_cmd._run("regs", None, None, core, build_root or str(tmp_path / "build"), None,
                          "3-4.2", None, str(tmp_path), enumerate_probes=lambda: [PROBE], **kw)


def test_regs_halts_reads_and_resumes_a_running_core(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    rc, data, issues, lines = _regs(env)
    assert rc == 0 and issues == [], issues
    dp, state, halt = jl.scripts
    assert "SWDReadDP 0" in dp and "connect" not in dp.split()  # DP level, before any attach
    assert "halt" not in state.splitlines() and state.count("mem32 0xE000EDF0, 0x1") == 2
    reads = [ln for ln in state.splitlines() if ln.startswith("mem32")]
    assert reads == ["mem32 0xE000EDF0, 0x1"] * 2
    assert halt.splitlines()[-3:] == ["go", "mem32 0xE000EDF0, 0x1", "exit"]
    assert "halt" in halt.splitlines() and "regs" not in halt.splitlines()  # halt dumps once
    regs = data["regs"]
    assert regs["core"].items() >= {"PC": "0x8001A60E", "LR": "0xFFFFFFF9", "SP": "0x20004BD0",
                                    "MSP": "0x20004BD0", "PSP": "0x00000000",
                                    "XPSR": "0x61000003", "CONTROL": "0x00000000"}.items()
    assert regs["core"]["R1"] == "0x20004C00" and regs["unparsed"] == ["APSR = nZCvq"]
    assert regs["ipsr"] == 3 and regs["exception"] == "HardFault"
    assert regs["scb"]["CFSR"] == "0x00008200" and regs["scb"]["HFSR"] == "0x40000000"
    assert regs["scb"]["BFAR"] == "0x2000F000" and regs["scb"]["VTOR"] == "0x80010000"
    assert regs["scb"]["CPACR"] == "0x00F00000" and regs["missing"] == []
    assert regs["optionalMissing"] == [] and regs["trusted"] is True
    assert {f["name"] for f in regs["fault"]["flags"]} >= {"PRECISERR", "BFARVALID", "FORCED"}
    assert regs["resumed"] is True and regs["dhcsrAfterResume"]["halted"] is False
    assert data["state"]["dhcsr"][0]["halted"] is False and data["state"]["resume"] is True
    assert data["dpGate"] == {"dpidr": "0x4C013477", "required": "0x4C013477", "match": True}
    assert data["attached"]["state"]["itcmVerdict"] == "not-checked"
    assert set(data["attached"]) == {"state", "regs"}
    assert data["apPin"]["address"] == "0x00300000" and data["writes"] is False
    assert "probe regs: PC = 0x8001A60E" in lines


def test_every_regs_script_stays_inside_its_verb_allowlist_and_off_the_hp_window(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    _regs(env)
    scripts = jl.scripts[1:] + [pr.state_script(["connect"]),
                                pr.halt_script(["connect"], False)]
    for script in scripts:
        assert set(pr.script_verbs(script)) <= pr.ALLOWED_VERBS, script
    assert pr.scripts_touch_window(scripts) == []
    assert not {"w1", "w2", "w4", "reset", "r", "loadbin", "erase", "setpc"} & pr.ALLOWED_VERBS


def test_both_attaching_regs_sessions_inhibit_connect_retries(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    _regs(env)
    assert len(jl.attaching()) == 2 and all("CORESIGHT" in s for s in jl.attaching())
    for script in jl.attaching():
        assert_inhibit_order(script)
    assert "Inhibit" not in jl.scripts[0]  # the DP-level gate attaches nothing


def test_an_already_halted_core_gets_no_go(env, monkeypatch):
    jl = RegsJlink(monkeypatch, before=(HALTED, HALTED))
    rc, data, issues, _ = _regs(env)
    assert rc == 0 and codes(issues) == ["probe.left-halted"] and issues[0].severity == "info"
    assert "go" not in jl.halted()[0].splitlines() and data["regs"]["resumed"] is False


def test_without_a_build_regs_takes_no_core(env, monkeypatch):
    """tan does not know which board to expect then, so it attaches to none (tan-cli#1693)."""
    RegsJlink(monkeypatch)
    monkeypatch.setattr(jlink_runner, "spawn", lambda *_a, **_k: pytest.fail("a J-Link started"))
    rc, _d, issues, _ = _regs(env, core=None)
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and issues[0].message == (
        "`tan probe regs` halts a core, and without a build tan does not know which one. Give the build "
        "folder with --build-root, or choose --core m55_he (--core m55_hp needs the build).")


@pytest.mark.parametrize("kw", [{"ap": "hp"}, {"ap": "unidentified"}, {"map_used": False}])
@pytest.mark.parametrize("core", [None, "m55_he"])
def test_a_core_that_tan_took_itself_is_not_halted_unless_j_link_is_on_it(env, monkeypatch, kw, core):
    _e8(env, monkeypatch)
    jl = RegsJlink(monkeypatch, **kw)
    rc, _d, issues, _ = _regs(env, core=core, build_root=_apps(env, m55_he="."))
    assert rc == 1 and codes(issues) == ["probe.core-mismatch"] and jl.halted() == []
    assert issues[0].message.startswith((
        "--core m55_he" if core else "tan took m55_he from the build") + ", but the attach was not confirmed")


@pytest.mark.parametrize("core,check", [(None, "the project is"), ("m55_he", "--core and the project are")])
def test_registers_of_another_core_are_not_returned(env, monkeypatch, core, check):
    _e8(env, monkeypatch)
    RegsJlink(monkeypatch)
    monkeypatch.setattr(core_sizes.core_proof, "other_core", lambda *_a: "J-Link halted another core")
    rc, _d, issues, _ = _regs(env, core=core, build_root=_apps(env, m55_he="."))
    assert rc == 1 and issues[0].message == (
        f"J-Link halted another core, so tan returns no registers. Check that {check} for the connected "
        "module")


def _e8(env, monkeypatch):
    from tan.commands import build_output

    (env / "metadata").mkdir()
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc",
                        lambda *a, **k: ("alif:ensemble:e8", "V", [], 0, []))


def _apps(env, **apps):
    """A build with these programs: `core=app`; `off` is a core without one, `None` a build that does not
    name the app."""
    root = _manifest(env, slices=[(core, "{}") for core in apps])
    path = Path(root) / "system-manifest.yaml"
    text = path.read_text(encoding="utf-8")
    for core, app in apps.items():
        old = f"core_id: {core}, os: zephyr"
        text = text.replace(old, f"core_id: {core}, os: 'off'" if app == "off" else
                            old if app is None else f"{old}, app: {app}")
    path.write_text(text, encoding="utf-8")
    return root


ONLY, OWN = "the only M55 core in this build", "the only M55 core with a program of yours"
STOCK = "alp-stock-shim"


@pytest.mark.parametrize("apps,core,why", [
    ({"m55_he": None}, "m55_he", ONLY), ({"m55_hp": None}, "m55_hp", ONLY),
    ({"a32": "alp-image-edge", "m55_hp": "."}, "m55_hp", ONLY),
    ({"m55_he": "off", "m55_hp": "."}, "m55_hp", ONLY),
    ({"m55_he": STOCK, "m55_hp": "."}, "m55_hp", OWN),
    ({"m55_he": ".", "m55_hp": STOCK}, "m55_he", OWN)])
def test_the_build_decides_the_core(env, monkeypatch, capsys, apps, core, why):
    """tan says so before the first J-Link start, also before its list of the probes."""
    _e8(env, monkeypatch)
    jl, before = RegsJlink(monkeypatch, ap=core[-2:]), []

    def spawn(*a, **k):
        before.append(capsys.readouterr().err)
        return jl._spawn(*a, **k)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, lines = _regs(env, core=None, build_root=_apps(env, **apps))
    assert rc == 0 and data["core"] == core and len(jl.halted()) == 1, issues
    line = f"probe regs: --core was not given, so tan takes {core}, {why}."
    assert before[0] == f"{line}\n" and not any(before[1:]) and line not in lines


@pytest.mark.parametrize("apps,why", [
    ({"m55_he": ".", "m55_hp": "."},
     "`tan probe regs` halts one core, and this build has programs for several: m55_he, m55_hp."),
    ({"m55_he": None, "m55_hp": None},
     "`tan probe regs` halts one core, and this build has programs for several: m55_he, m55_hp."),
    ({"m55_he": STOCK, "m55_hp": STOCK},
     "`tan probe regs` halts one core, and this build has programs for several: m55_he, m55_hp."),
    ({"a32": "alp-image-edge"}, "This build has no program for an M55 core (it has: a32).")])
def test_an_open_choice_lists_the_cores_and_starts_nothing(env, monkeypatch, apps, why):
    _e8(env, monkeypatch)
    jl = RegsJlink(monkeypatch)
    rc, _d, issues, _ = _regs(env, core=None, build_root=_apps(env, **apps))
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []
    assert issues[0].message == f"{why} Choose the core with --core m55_he or --core m55_hp."


def test_a_build_that_tan_cannot_read_decides_nothing(env, monkeypatch):
    root = _manifest(env)
    (Path(root) / "system-manifest.yaml").write_text("schema_version: 9\n", encoding="utf-8")
    jl = RegsJlink(monkeypatch)
    rc, _d, issues, _ = _regs(env, core=None, build_root=root)
    assert rc == 2 and codes(issues) == ["probe.manifest-unusable", "probe.bad-argument"]
    assert jl.scripts == [] and issues[1].message == (
        "tan cannot read the cores in the system manifest of the build. Choose the core with --core "
        "m55_he or --core m55_hp.")


# ── review item 1: an identity check independent of tan's own AP pin ───────


@pytest.mark.parametrize("kw,code", [
    ({"ap": "hp"}, "probe.core-mismatch"),
    ({"ap": "unidentified"}, "probe.core-mismatch"),  # stricter than read: must confirm
    ({"cpuid": "0x410FD210"}, "probe.core-mismatch"),  # not a Cortex-M55
    ({"map_used": False}, "probe.core-mismatch"),  # J-Link did not say that it used the port
])
def test_nothing_is_halted_unless_session_one_confirms_the_core(env, monkeypatch, kw, code):
    jl = RegsJlink(monkeypatch, **kw)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == [code] and "regs" not in data
    assert jl.halted() == [] and len(jl.attaching()) == 1


@pytest.mark.parametrize("dpidr,code", [("0x0BE12477", "probe.dpidr-mismatch"),
                                        ("0xFFFFFFFF", "probe.dpidr-unread")])
def test_without_a_manifest_a_wrong_sw_dp_stops_regs_before_any_connect(env, monkeypatch, dpidr,
                                                                         code):
    jl = RegsJlink(monkeypatch, dpidr=dpidr)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == [code]
    assert code == "probe.dpidr-unread" or issues[0].message == (
        "The connected chip reports the ID 0x0BE12477, but tan expects 0x4C013477 (the Alif Ensemble SW-DP, "
        "required at DP level before a core-name or HP access-port pin attaches and before `regs` halts "
        "anything). Check that an E1M AEN board is connected; if several boards are connected, choose the "
        "probe with --probe-serial, or on Linux with --probe-usb-path.")
    assert jl.attaching() == [] and len(jl.scripts) == 1 and "regs" not in data


# ── review item 2: a reset is never reported as the state "as found" ────────

NEXT_STEP = ("Run `tan probe regs` again first: one earlier reset or power-on can be the whole cause. Only "
             "if this message comes again, flash the board again or, on an Ensemble E8, run a program that is "
             "known to be good with `tan flash --ram`. Both destroy the state that you want to see.")

@pytest.mark.parametrize("kw", [{"reset_in": "state"}, {"before": (RUNNING, RESET_ST)},
                                {"before": (HALTED, RESET_ST)}])
def test_a_reset_in_session_one_halts_nothing(env, monkeypatch, kw):
    jl = RegsJlink(monkeypatch, **kw)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and "probe.regs-reset-detected" in codes(issues) and "regs" not in data
    assert "probe.left-halted" not in codes(issues) and jl.halted() == []
    said = next(i.message for i in issues if i.code == "probe.regs-reset-detected")
    assert said.endswith("so nothing was halted. " + NEXT_STEP)


def test_a_reset_between_the_sessions_marks_the_registers_untrusted(env, monkeypatch):
    """re-review item 2: S_RESET_ST in the first DHCSR after the halt -- the core was reset
    after session 1 (watchdog, Secure Enclave, another tool)."""
    RegsJlink(monkeypatch, after_halt=HALTED | (1 << 25))
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues)[0] == "probe.regs-reset-detected", issues
    assert "S_RESET_ST" in issues[0].message and data["regs"]["trusted"] is False
    assert issues[0].message.endswith(NEXT_STEP)


def test_regs_on_the_hp_needs_an_e8_manifest(env, monkeypatch):
    """re-review item 3: both M55s report CPUID 0x411FD220 and the HP has no safe
    corroboration read, so a pin assumed from the core name alone halts nothing."""
    jl = RegsJlink(monkeypatch, ap="hp")
    rc, _d, issues, _ = _regs(env, core="m55_hp")
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []
    assert "--build-root" in issues[0].message and "m55_hp" in issues[0].message
    from tan.commands import build_output

    (env / "metadata").mkdir()
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc",
                        lambda *a, **k: ("alif:ensemble:e8", "V", [], 0, []))
    rc, data, issues, _ = _regs(env, core="m55_hp",
                                build_root=_manifest(env, slices=[("m55_hp", "{}")]))
    assert rc == 0 and data["apPin"]["source"] == "silicon", issues
    assert not any("0x58000000" in s or "0x50000000" in s for s in jl.scripts)


def test_a_reset_in_the_halt_session_marks_the_registers_untrusted(env, monkeypatch):
    RegsJlink(monkeypatch, reset_in="halt")
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.connect-under-reset", "probe.regs-reset-detected"]
    assert issues[1].severity == "error" and data["regs"]["trusted"] is False
    assert issues[1].message.endswith(NEXT_STEP)


# ── review item 3: a halt session that fails says the core may stay halted ──


def test_the_bench_halt_session_through_the_command(env, monkeypatch):
    RegsJlink(monkeypatch, halt_stdout=FIXTURE.read_text())
    rc, data, issues, _ = _regs(env)
    assert rc == 0 and issues == [], issues
    assert data["regs"]["fault"]["fault_detected"] is False and data["regs"]["trusted"] is True
    assert data["attached"]["regs"]["dpidr"] == "0x4C013477"


def test_an_emulator_open_crash_is_retried(env, monkeypatch):
    """Bench re-check item 4: JLinkExe SIGSEGV (rc=139) in the emulator open, before `si
    SWD`. No target output was seen, and a retry re-sends the same script, so it is safe."""
    jl = RegsJlink(monkeypatch, early_crashes=1)
    rc, data, issues, _ = _regs(env)
    assert rc == 0 and codes(issues) == ["probe.jlink-retried"], issues
    assert issues[0].severity == "info" and "crashed (exit 139)" in issues[0].message
    assert "unless its output was lost" in issues[0].message
    assert len(jl.halted()) == 2 and data["regs"]["core"]["PC"] == "0x8001A60E"
    rows = [a for a in data["connection"]["attempts"] if a["session"] == "regs"]
    assert [a["outcome"] for a in rows] == ["crashed-before-target", "ok"]
    assert data["connection"]["cause"] is None  # it worked in the end


def test_three_emulator_open_crashes_hedge_the_resume(env, monkeypatch):
    """Review of c6342e75 item 1: "no target output" is decided from MISSING output, so a
    halt session meant to resume still says how to check and resume the core."""
    jl = RegsJlink(monkeypatch, early_crashes=9)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == [
        "probe.jlink-retried", "probe.jlink-crashed", "probe.resume-unconfirmed"], issues
    assert "unless its output was lost" in issues[0].message and "regs" not in data
    assert "not touched" not in issues[1].message
    assert "0xE000EDF0" in issues[2].message and "tan reset" in issues[2].message
    assert len(jl.halted()) == 3 and data["connection"]["cause"] == "jlink-crashed"


def test_a_halt_session_that_may_have_reached_the_core_is_not_repeated(env, monkeypatch):
    """A crash or a time limit after the attach: the halt may have run (tan-cli#1693)."""
    for ending in ({"returncode": 139}, {"timed_out": True}):
        jl = RegsJlink(monkeypatch)
        real = jl._spawn

        def spawn(argv, script, *a, _real=real, _end=ending, **kw):
            out = _real(argv, script, *a, **kw)
            if "halt" not in script.splitlines():
                return out
            return Spawned(stdout="Processing script file...\n" + _banner("he"), **_end)

        monkeypatch.setattr(jlink_runner, "spawn", spawn)
        rc, _d, issues, _ = _regs(env)
        assert rc == 1 and "probe.jlink-retried" not in codes(issues), issues
        assert "probe.resume-unconfirmed" in codes(issues) and len(jl.halted()) == 1


def test_crashes_on_an_already_halted_core_add_no_resume_warning(env, monkeypatch):
    RegsJlink(monkeypatch, early_crashes=9, before=(HALTED, HALTED))
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.jlink-retried", "probe.jlink-crashed"], issues


def test_a_spawn_failure_is_not_retried(env, monkeypatch):
    """Review of c6342e75 item 2: JLinkExe never started -- nothing to retry."""
    jl = RegsJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        if "halt" in script.splitlines():
            jl.scripts.append(script)
            return Spawned(stderr="could not spawn: [Errno 2] x", started=False)
        return real(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.read-failed"], issues
    assert len(jl.halted()) == 1


def test_a_refusal_before_any_spawn_claims_no_guard_and_no_transcript(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    rc, data, issues, _ = _regs(env, core="m55_hp")
    assert rc == 2 and jl.scripts == [] and codes(issues) == ["probe.bad-argument"]
    assert "guard" not in data and "transcriptPath" not in data


def test_a_crashed_halt_session_reports_the_core_may_be_left_halted(env, monkeypatch):
    RegsJlink(monkeypatch, crash_halt=True)
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.read-failed", "probe.resume-unconfirmed"]
    assert "go" in issues[1].message and "tan reset" in issues[1].message


def test_a_retried_connect_that_then_halts_still_reports_the_resume(env, monkeypatch):
    """re-review item 1: a transient connect-failure line before a successful attach and
    halt is no proof that nothing was halted."""
    jl = RegsJlink(monkeypatch, crash_halt=True)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        if "halt" not in script.splitlines():
            return out
        return Spawned(returncode=out.returncode,
                       stdout="Cannot connect to target.\n" + out.stdout)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and "probe.resume-unconfirmed" in codes(issues), issues


def test_a_session_two_gate_refusal_still_checks_the_resume(env, monkeypatch):
    jl = RegsJlink(monkeypatch, after_go=HALTED)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):  # the halt session's banner lands on the HP
        jl.ap = "hp" if "halt" in script.splitlines() else "he"
        return real(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.core-mismatch", "probe.resume-unconfirmed"]
    assert "regs" not in data


def test_a_resume_that_did_not_land_is_a_warning(env, monkeypatch):
    RegsJlink(monkeypatch, after_go=HALTED)
    rc, _d, issues, _ = _regs(env)
    assert rc == 0 and codes(issues) == ["probe.resume-unconfirmed"]
    assert issues[0].severity == "warning" and "tan reset" in issues[0].message


# ── review item 5: no E8 is assumed for a manifest part tan cannot name ─────


def test_regs_refuses_an_unresolved_manifest_part_and_spawns_nothing(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    rc, data, issues, _ = _regs(env, build_root=_manifest(env))  # SKU "S", no SDK
    assert rc == 2 and codes(issues) == ["probe.part-unresolved"] and jl.scripts == []
    assert "--sdk-root" in issues[0].message and data["apPin"]["address"] is None


# ── review item 6 / 7 ───────────────────────────────────────────────────────


def test_a_halt_that_did_not_land_returns_no_registers_but_checks_the_resume(env, monkeypatch):
    RegsJlink(monkeypatch, halt_marker="WARNING: CPU could not be halted", after_halt=RUNNING,
              after_go=HALTED)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.halt-failed", "probe.resume-unconfirmed"]
    assert "core" not in data["regs"] and "CPU could not be halted" in issues[0].message
    assert data["regs"]["dhcsrAfterResume"]["halted"] is True


def test_a_failure_marker_outside_the_halt_output_is_not_a_failed_halt():
    text = ("J-Link>halt\n" + REG_DUMP + "J-Link>regs\n" + REG_DUMP
            + "J-Link>go\nCPU is not halted\n" + _dump(pr.DHCSR, (HALTED,)))
    assert jlink_output.halt_output(text).splitlines()[0] == "J-Link>halt"
    assert "CPU is not halted" not in jlink_output.halt_output(text)
    assert pr.regs_result(text, False).halt_problem is None


def test_an_unread_dhcsr_halts_nothing(env, monkeypatch):
    jl = RegsJlink(monkeypatch, before=(RUNNING,))
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and jl.halted() == []


def test_an_incomplete_dump_is_an_error_with_what_was_read(env, monkeypatch):
    RegsJlink(monkeypatch, dump="PC = 8001A60E, CycleCnt = 00000000\n")
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.regs-incomplete"]
    assert data["regs"]["core"] == {"PC": "0x8001A60E", "CYCLECNT": "0x00000000"}
    assert "LR" in data["regs"]["missing"]
    assert data["regs"]["optionalMissing"] == ["MSP", "PSP"]


def test_banked_armv8m_names_are_accepted_without_asserting_a_layout():
    text = REG_DUMP.replace("MSP= 20004BD0, PSP= 00000000, ", "").replace(
        "CONTROL = 00,", "CONTROL_S = 02,") + "MSP_S = 20004BD0, PSP_NS = 00000000\n"
    res = pr.RegsResult({})
    pr._registers(res, text + "".join(_dump(a, w) for a, w in SCB.items()))
    assert res.report["missing"] == [] and res.report["optionalMissing"] == []
    assert res.report["core"]["CONTROL_S"] == "0x00000002"


@pytest.mark.parametrize("address,attach", [("0x0", False), (None, True)])
def test_regs_takes_no_address_and_no_attach(env, monkeypatch, address, attach):
    jl = RegsJlink(monkeypatch)
    rc, _d, issues, _ = probe_cmd._run("regs", address, None, "m55_he", str(env / "build"), None,
                                       "3-4.2", None, str(env), lambda: [PROBE], attach=attach)
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []


def test_the_cli_emits_the_regs_envelope(env, monkeypatch):
    RegsJlink(monkeypatch)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [PROBE])
    result = CliRunner().invoke(app, ["probe", "regs", "--core", "m55_he", "--project", str(env),
                                      "--format", "json"])
    doc = json.loads(result.stdout)
    assert result.exit_code == 0 and doc["ok"] is True and doc["data"]["verb"] == "regs"
    assert doc["data"]["regs"]["core"]["PC"] == "0x8001A60E"


# ── the pure half (tan.core.probe_regs) ─────────────────────────────────────


def test_parse_dump_reads_only_the_halt_output_and_skips_memory_dumps():
    text = ("J-Link>connect\nTAN_X=3-4.1\nJ-Link>halt\n" + REG_DUMP + "J-Link>mem32 0xE000EDF0, 0x1\n"
            "E000EDF0 = 01030003\n")
    dump = jlink_output.parse_dump(text)
    assert dump.core["PC"] == 0x8001A60E and dump.core["LR"] == 0xFFFFFFF9
    assert dump.core["CONTROL"] == 0 and dump.core["R12"] == 0 and dump.core["CFBP"] == 0
    assert "E000EDF0" not in dump.core and "TAN_X" not in dump.core
    assert dump.unparsed == ["APSR = nZCvq"] and dump.fp == {}


def test_the_bench_captured_halt_session_parses_completely():
    """The JLinkExe V9.74 halt session of an E1M-AEN803 M55-HE (see the PROVENANCE file):
    every register it printed lands in core / fp / unparsed, and DFSR.HALTED -- set by
    tan's own halt -- is not reported as a fault."""
    text = FIXTURE.read_text()
    res = pr.regs_result(text, True)
    r = res.report
    assert res.halt_problem is None and res.incomplete is None and res.resume_problem is None
    assert r["core"]["PC"] == "0x00005EC8" and r["core"]["LR"] == "0x00005E77"
    assert r["core"]["SP"] == "0x2002A470" and r["core"]["XPSR"] == "0x49000000"
    assert r["core"]["R12"] == "0xE000E010" and r["core"]["R11"] == "0xFFFFFFFA"
    assert r["core"]["CYCLECNT"] == "0x59013762" and r["core"]["CFBP"] == "0x0E000100"
    for name, value in {"FAULTMASK": 0, "BASEPRI": 1, "PRIMASK": 0, "MSPLIM": 0x20028D30,
                        "PSPLIM": 0x20029530, "MSPLIM_S": 0x20028D30, "MSPLIM_NS": 0,
                        "PSPLIM_S": 0x20029530, "PSPLIM_NS": 0, "CONTROL_S": 0x0E,
                        "CONTROL_NS": 0x04, "FAULTMASK_S": 0, "BASEPRI_S": 1, "PRIMASK_NS": 0,
                        "MSP_NS": 0xFFFFFFFC, "FPSCR": 0x60040000, "EPSR": 0x01000000}.items():
        assert r["core"][name] == f"0x{value:08X}", name
    assert len(r["fp"]) == 32 and r["fp"]["FPS13"] == "0xBFA00000"
    assert r["unparsed"] == ["APSR = nZcvQ"]
    assert r["missing"] == [] and r["optionalMissing"] == []
    assert r["ipsr"] == 0 and r["exception"] == "Thread"
    assert r["scb"]["DFSR"] == "0x00000001"  # raw, HALTED from tan's own halt
    assert r["fault"]["fault_detected"] is False and r["fault"]["dfsrMasked"] == ["HALTED"]
    assert r["dhcsrAfterHalt"]["halted"] is True and r["dhcsrAfterResume"]["halted"] is False


def test_a_real_dfsr_bit_beside_halted_is_still_a_fault():
    scb = {"CFSR": 0, "HFSR": 0, "DFSR": 0x00000003}  # HALTED + BKPT
    fault = pr.fault_report(scb)
    assert fault["fault_detected"] is True and fault["dfsrMasked"] == ["HALTED"]
    assert [f["name"] for f in fault["flags"]] == ["BKPT"]
    assert pr.fault_report({"CFSR": 0, "HFSR": 0, "DFSR": 0})["dfsrMasked"] == []


def test_dhcsr_decode_and_the_resume_and_reset_rules():
    d = pr.decode_dhcsr(HALTED | (1 << 19))
    assert d["halted"] and d["lockup"] and d["debugEnabled"] and not d["sleeping"]
    assert pr.resume_after([RUNNING, RUNNING]) is True
    assert pr.resume_after([RUNNING, HALTED]) is False
    assert pr.resume_after([RUNNING]) is None
    assert pr.reset_seen([RUNNING, RESET_ST]) and not pr.reset_seen([RUNNING, HALTED])


def test_resume_problem_rule():
    halted, running = _dump(pr.DHCSR, (HALTED,)), _dump(pr.DHCSR, (RUNNING,))
    assert pr.resume_problem(halted + running, True) is None
    assert "left halted" in pr.resume_problem(halted + halted, True)
    assert "left halted" in pr.resume_problem(_banner("he") + "J-Link>halt\n", True)  # crashed
    # died after echoing `halt`: its output may be lost, so the core may be halted
    assert "left halted" in pr.resume_problem("J-Link>halt\n", True)
    assert pr.resume_problem("J-Link>connect\nScript processing completed.\n", True) is None
    assert pr.resume_problem("Cannot connect to target.\n", True) is None  # never attached
    assert pr.resume_problem(halted, False) is None
    # re-review item 1: J-Link retried the connect -- a transient failure line, then a real
    # attach and halt, and the session died before the post-`go` DHCSR read
    retried = ("Cannot connect to target.\n" + _banner("he") + "J-Link>halt\n" + REG_DUMP
               + "J-Link>regs\n")
    assert "left halted" in pr.resume_problem(retried, True)
    assert "left halted" in pr.resume_problem("Could not connect\nJ-Link>halt\nPC = 0\n", True)
    assert pr.attach_evidence(retried) and not pr.attach_evidence("Cannot connect\nJ-Link>halt\n")


def test_exception_names():
    assert pr.exception_name(0) == "Thread" and pr.exception_name(3) == "HardFault"
    assert pr.exception_name(16) == "IRQ0" and pr.exception_name(8) == "reserved(8)"


def test_regs_after_a_start_that_never_reached_the_target(env, monkeypatch):
    """A wrapper started J-Link again (tan-cli#1749)."""
    jl = RegsJlink(monkeypatch)
    start_again(monkeypatch, jl, OPEN_CRASH)
    rc, data, issues, _ = _regs(env)
    assert rc == 0 and set(codes(issues)) == {"probe.jlink-retried"}, issues
    assert len(jl.halted()) == 1 and data["regs"]["core"]["PC"] == "0x8001A60E"


@pytest.mark.parametrize("first", [AT_TARGET, LOST_LINE])
def test_regs_after_a_start_that_reached_the_target_halts_nothing(env, monkeypatch, first):
    jl = RegsJlink(monkeypatch)
    start_again(monkeypatch, jl, first)
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and jl.halted() == []
    [error] = [i for i in issues if i.code == "probe.core-mismatch"]
    assert "J-Link was started 2 times" in error.message
