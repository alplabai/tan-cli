# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1642: `tan probe regs` -- halt a core, read its core and fault registers,
resume it. No hardware: `_spawn_jlink` is a stub J-Link answering fake banners."""
from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd
from tan.core import probe_regs as pr
from tan.commands import probe_cmd
from tests.commands.test_probe_command import (
    PROBE, _banner, _manifest, codes, env,  # noqa: F401 -- `env` is a fixture
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

#: DHCSR: C_DEBUGEN + S_REGRDY + S_RETIRE_ST running; + C_HALT + S_HALT (bit 17) halted.
RUNNING, HALTED = 0x01010001, 0x01030003
#: The register dump J-Link Commander prints for `halt` / `regs` on a Cortex-M.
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


def _dump(addr, words):
    return f"{addr:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"


class RegsJlink:
    """Answers the two `regs` sessions: DHCSR samples, then the halt dump and SCB words."""

    def __init__(self, monkeypatch, *, ap="he", dpidr="0x4C013477", before=RUNNING,
                 after_halt=HALTED, after_go=RUNNING, halt_marker=None, dump=REG_DUMP,
                 state_samples=2):
        self.scripts: list[str] = []
        self.ap, self.dpidr, self.before = ap, dpidr, before
        self.after_halt, self.after_go, self.halt_marker = after_halt, after_go, halt_marker
        self.dump, self.state_samples = dump, state_samples
        monkeypatch.setattr(flash_cmd, "_spawn_jlink", self._spawn)

    def _spawn(self, argv, script, *a, **kw):
        if "ShowEmuList" in script:
            out = f"J-Link[0]: Connection: USB, Serial number: {PROBE.serial}\n"
            return flash_cmd._Outcome(success=True, stdout=out, returncode=0)
        self.scripts.append(script)
        out = _banner(self.ap, self.dpidr)
        if "halt" not in script.split("\n"):
            out += _dump(pr.DHCSR, (self.before,)) * self.state_samples
        else:
            # `halt` and `regs` each print the dump; a failed halt prints its warning instead
            out += f"{self.halt_marker}\n" if self.halt_marker else self.dump * 2
            out += _dump(pr.DHCSR, (self.after_halt,))
            out += "".join(_dump(addr, words) for addr, words in SCB.items())
            if "go" in script.split("\n"):
                out += _dump(pr.DHCSR, (self.after_go,))
        return flash_cmd._Outcome(success=True, stdout=out + "Script processing completed.\n",
                                  returncode=0)


def _regs(tmp_path, *, core="m55_he", build_root=None, **kw):
    return probe_cmd._run("regs", None, None, core, build_root or str(tmp_path / "build"), None,
                          "3-4.2", None, str(tmp_path), enumerate_probes=lambda: [PROBE], **kw)


def test_regs_halts_reads_and_resumes_a_running_core(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    rc, data, issues, lines = _regs(env)
    assert rc == 0 and issues == [], issues
    state, halt = jl.scripts
    assert "halt" not in state.split("\n") and state.count("mem32 0xE000EDF0, 0x1") == 2
    assert halt.splitlines()[-3:] == ["go", "mem32 0xE000EDF0, 0x1", "exit"]
    assert halt.splitlines().index("halt") < halt.splitlines().index("regs")
    regs = data["regs"]
    assert regs["core"] == {"PC": "0x8001A60E", "LR": "0xFFFFFFF9", "SP": "0x20004BD0",
                            "MSP": "0x20004BD0", "PSP": "0x00000000", "XPSR": "0x61000003",
                            "CONTROL": "0x00000000"}
    assert regs["ipsr"] == 3 and regs["exception"] == "HardFault"
    assert regs["scb"]["CFSR"] == "0x00008200" and regs["scb"]["HFSR"] == "0x40000000"
    assert regs["scb"]["BFAR"] == "0x2000F000" and regs["scb"]["VTOR"] == "0x80010000"
    assert regs["scb"]["CPACR"] == "0x00F00000" and regs["missing"] == []
    assert {f["name"] for f in regs["fault"]["flags"]} >= {"PRECISERR", "BFARVALID", "FORCED"}
    assert regs["resumed"] is True and regs["dhcsrAfterResume"]["halted"] is False
    assert data["state"]["dhcsr"][0]["halted"] is False and data["state"]["resume"] is True
    assert data["apPin"]["address"] == "0x00300000" and data["writes"] is False
    assert "probe regs: PC = 0x8001A60E" in lines


def test_every_regs_script_stays_inside_its_verb_allowlist_and_off_the_window(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    _regs(env)
    scripts = jl.scripts + [pr.state_script(["connect"]), pr.halt_script(["connect"], False)]
    for script in scripts:
        assert set(pr.script_verbs(script)) <= pr.ALLOWED_VERBS, script
    assert pr.scripts_touch_window(scripts) == []
    assert not {"w1", "w2", "w4", "reset", "r", "loadbin", "erase", "setpc"} & pr.ALLOWED_VERBS


def test_an_already_halted_core_is_left_halted(env, monkeypatch):
    jl = RegsJlink(monkeypatch, before=HALTED)
    rc, data, issues, _ = _regs(env)
    assert rc == 0 and codes(issues) == ["probe.left-halted"] and issues[0].severity == "info"
    assert "go" not in jl.scripts[1].split("\n") and data["regs"]["resumed"] is False


def test_regs_needs_a_core_and_spawns_nothing_without_one(env, monkeypatch):
    jl = RegsJlink(monkeypatch)
    rc, _d, issues, _ = _regs(env, core=None)
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []
    assert "--core" in issues[0].message


def test_a_one_slice_manifest_supplies_the_core(env, monkeypatch):
    RegsJlink(monkeypatch)
    rc, _d, issues, _ = _regs(env, core=None, build_root=_manifest(env))
    assert rc == 0, issues


@pytest.mark.parametrize("ap,dpidr,code", [
    ("hp", "0x4C013477", "probe.core-mismatch"),
    ("unidentified", "0x4C013477", "probe.core-mismatch"),  # stricter than read: must confirm
    ("he", "0x0BE12477", "probe.dpidr-mismatch"),
])
def test_nothing_is_halted_unless_the_banner_confirms_board_and_core(env, monkeypatch, ap, dpidr, code):
    jl = RegsJlink(monkeypatch, ap=ap, dpidr=dpidr)
    rc, data, issues, _ = _regs(env, build_root=_manifest(env))
    assert rc == 1 and codes(issues) == [code] and "regs" not in data
    assert len(jl.scripts) == 1 and "halt" not in jl.scripts[0].split("\n")


def test_regs_on_the_he_pins_the_he_ap_without_a_manifest(env, monkeypatch):
    """tan-cli#1641 applies to regs too: the scan would land on the HP."""
    jl = RegsJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        jl.ap = "he" if "Addr=0x00300000" in script else "hp"
        return real(argv, script, *a, **kw)

    monkeypatch.setattr(flash_cmd, "_spawn_jlink", spawn)
    rc, _d, issues, _ = _regs(env)
    assert rc == 0, issues
    assert all("Addr=0x00300000" in s for s in jl.scripts)


def test_a_halt_that_did_not_land_returns_no_registers(env, monkeypatch):
    RegsJlink(monkeypatch, halt_marker="WARNING: CPU could not be halted", after_halt=RUNNING)
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.halt-failed"]
    assert "core" not in data["regs"] and "CPU could not be halted" in issues[0].message


def test_a_resume_that_did_not_land_is_a_warning(env, monkeypatch):
    RegsJlink(monkeypatch, after_go=HALTED)
    rc, _d, issues, _ = _regs(env)
    assert rc == 0 and codes(issues) == ["probe.resume-unconfirmed"]
    assert issues[0].severity == "warning"


def test_an_unread_dhcsr_halts_nothing(env, monkeypatch):
    jl = RegsJlink(monkeypatch, state_samples=1)
    rc, _d, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and len(jl.scripts) == 1


def test_an_incomplete_dump_is_an_error_with_what_was_read(env, monkeypatch):
    RegsJlink(monkeypatch, dump="PC = 8001A60E, CycleCnt = 00000000\n")
    rc, data, issues, _ = _regs(env)
    assert rc == 1 and codes(issues) == ["probe.regs-incomplete"]
    assert data["regs"]["core"] == {"PC": "0x8001A60E"} and "LR" in data["regs"]["missing"]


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


def test_parse_core_regs_skips_memory_dumps_and_keeps_the_last_value():
    text = REG_DUMP + "E000EDF0 = 01030003\n" + REG_DUMP.replace("8001A60E", "8001A610")
    regs = pr.parse_core_regs(text)
    assert regs["PC"] == 0x8001A610 and regs["LR"] == 0xFFFFFFF9 and regs["CONTROL"] == 0
    assert "E000EDF0" not in regs and "APSR" not in regs


def test_dhcsr_decode_and_the_resume_rule():
    d = pr.decode_dhcsr(HALTED | (1 << 19))
    assert d["halted"] and d["lockup"] and d["debugEnabled"] and not d["sleeping"]
    assert pr.resume_after([RUNNING, RUNNING]) is True
    assert pr.resume_after([RUNNING, HALTED]) is False
    assert pr.resume_after([RUNNING]) is None


def test_exception_names():
    assert pr.exception_name(0) == "Thread" and pr.exception_name(3) == "HardFault"
    assert pr.exception_name(16) == "IRQ0" and pr.exception_name(8) == "reserved(8)"
