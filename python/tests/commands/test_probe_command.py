# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1406: `tan probe identify|read` -- READ-ONLY J-Link probes.

No hardware: `jlink_runner.spawn` is a stub J-Link answering fake banners."""
from __future__ import annotations

import json
import os
import sys

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, jlink_process, jlink_runner, probe_cmd
from tan.commands.jlink_runner import Spawned
from tan.core import jlink_output
from tan.core import probe_plan as pp
from tan.core.jlink_probe import JLinkProbe
from tan.core import ram_run
from tan.core.ram_run import preamble
from tests.core.jlink_pin import ACCEPTED, honour_pin

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

SERIAL = "000999000001"
PROBE = JLinkProbe("3-4.2", SERIAL)
ITCM = (0x20003000, 0x00000101, 0x00000105, 0x00000109)


AP_ADDR = {"he": "0x00300000", "hp": "0x00200000"}


def _banner(ap="he", dpidr="0x4C013477", script=""):
    out = f"Found SW-DP with ID {dpidr}\nDPv3 detected\n"
    if ap == "multiple":
        out += ("AP[2] (APAddr 0x00200000): AHB-AP (IDR: 0x34770008)\nAP[2]: Core found\n"
                "AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n")
    elif ap in AP_ADDR:
        out += (f"AP[3] (APAddr {AP_ADDR[ap]}): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n")
    out += "CPUID register: 0x411FD220\nFound Cortex-M55 r1p0, Little endian.\n"
    return honour_pin(script, out)


#: tan-cli#1606: the DP-level identify session as JLinkExe V9.74 printed it, bench-captured
#: on 2026-12-18 (e1m-aen-evk-01, J-Link V13): verbatim, only the DPIDR is substituted.
BENCH_DP_TRANSCRIPT = (
    "J-Link>SWDSelect\n"
    "Select SWD by sending SWD switching sequence.\n"
    "J-Link>SWDReadDP 0\n"
    "Read DP register 0 = 0x4C013477\n"
)


def dp_transcript(dpidr="0x4C013477"):
    return BENCH_DP_TRANSCRIPT.replace("0x4C013477", dpidr)


def _dump(addr, words):
    return f"{addr:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"


#: DHCSR (tan-cli#1755): a core that runs; in lockup; one that restarted since the last read.
DHCSR, HEALTHY, LOCKUP, RESTARTED = 0xE000EDF0, 0x01010001, 0x02190001, 0x03110001


class FakeJlink:
    """`dhcsr`: the answers to its reads in one session; `None`, and no more answers, print none."""

    def __init__(self, monkeypatch, *, dpidr="0x4C013477", ap="he", mem=None, dhcsr=(HEALTHY, HEALTHY)):
        self.dhcsr = dhcsr
        self.scripts: list[str] = []
        self.argvs: list[list[str]] = []
        self.dpidr, self.ap, self.mem = dpidr, ap, mem or {}
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)

    def _spawn(self, argv, script, timeout, exe, **kw):
        self.scripts.append(script)
        self.argvs.append(list(argv))
        out = _banner(self.ap, self.dpidr, script)
        if "SWDReadDP" in script:  # the DP-level read prints no attach banner
            out = dp_transcript(self.dpidr)
        elif "ShowEmuList" in script:
            out = f"J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link\n"
        elif "mem32" in script:
            states = list(self.dhcsr)
            for line in script.splitlines():
                if line.startswith("mem32"):
                    a, n = (int(x.strip().rstrip(","), 16) for x in line.split()[1:])
                    if a == DHCSR and a not in self.mem:
                        state = states.pop(0) if states else None
                        out += "" if state is None else _dump(a, (state,))
                        continue
                    out += _dump(a, self.mem.get(a, tuple(range(n))))
        return Spawned(stdout=out + "Script processing completed.\n", returncode=0)

    def probe_scripts(self):
        return [s for s in self.scripts if "ShowEmuList" not in s]


@pytest.fixture
def env(tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    tools.mkdir()
    stub = tools / "JLinkExe"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    os.chmod(stub, 0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.delenv("TAN_JLINK", raising=False)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [PROBE])
    monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    return tmp_path


def _manifest(tmp_path, expect="0x4C013477", slices=None):
    """`slices`: [(core_id, flash_args-yaml)]; default one armed HE slice."""
    build = tmp_path / "build"
    build.mkdir(exist_ok=True)
    slices = slices or [("m55_he", f"{{jlink_device: Cortex-M55, expect_dpidr: '{expect}'}}")]
    body = "".join(
        f"- {{core_id: {c}, os: zephyr, output_artefact: z.elf, status: ok,\n"
        f"   flash_method: alif_mram_jlink, flash_args: {a}}}\n" for c, a in slices
    )
    (build / "system-manifest.yaml").write_text(
        f"schema_version: 1\nhw_info: {{sku: S}}\nslices:\n{body}helper_mcus: []\nboot_order: []\n",
        encoding="utf-8",
    )
    return str(build)


def _run(tmp_path, verb, address=None, count=None, *, core=None, build_root=None, **kw):
    return probe_cmd._run(
        verb, address, count, core, build_root or str(tmp_path / "build"), None, "3-4.2", None,
        str(tmp_path), enumerate_probes=lambda: [PROBE], **kw,
    )


def codes(issues):
    return [i.code for i in issues]


# ── identify ────────────────────────────────────────────────────────────────


def test_identify_happy_path_matches_the_manifest(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env), core="m55_he",
                               attach=True)
    assert rc == 0 and codes(issues) == ["probe.itcm-not-checked"]
    assert issues[0].severity == "info" and issues[0].message == (
        "The core was identified as the M55-HE by its access port. tan does not read the ITCM: "
        "such a read can leave the debug port stuck.")
    ident = data["identity"]
    assert ident["dpidr"] == "0x4C013477" and ident["expectedDpidr"] == "0x4C013477"
    assert ident["dpidrMatch"] is True
    assert ident["apAddr"] == "0x00300000" and ident["cpuid"] == "0x411FD220"
    assert ident["core"] == "he" and ident["itcmVerdict"] == "not-checked"
    assert ident["attached"]["apAddrSource"] == "scanned"  # the manifest names no part
    assert "isolation" in ident and data["writes"] is False
    assert ident["mode"] == "attach" and ident["mayReset"] is True
    # tan-cli#1606: the DP-level read, then the attach, which happens once (tan-cli#1749)
    assert [("connect" in s.splitlines()) for s in jl.probe_scripts()] == [False, True]


# ── identify: the default DP-level read (tan-cli#1606) ──────────────────────


def test_identify_default_reads_the_dpidr_at_dp_level_with_no_attach_or_reset(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env), core="m55_he")
    assert rc == 0 and codes(issues) == ["probe.core-not-checked"]
    assert issues[0].severity == "info" and "--attach" in issues[0].message
    ident = data["identity"]
    assert ident["dpidr"] == "0x4C013477" and ident["dpidrMatch"] is True
    assert ident["mode"] == "dp-only" and ident["mayReset"] is False
    # every field the attach path emits is still present, unfilled
    assert ident["core"] == ident["apVerdict"] == ident["itcmVerdict"] == "not-checked"
    assert ident["apAddr"] is None and ident["cpuid"] is None and ident["attached"] is None
    assert "isolation" in ident and "expectedDpidr" in ident
    [script] = jl.probe_scripts()
    # the --probe-usb-path selection's serial still pins the probe
    assert script == f"SelectEmuBySN {SERIAL}\nsi SWD\nspeed 4000\nSWDSelect\nSWDReadDP 0\nexit\n"
    verbs = pp.script_verbs(script)
    assert not set(verbs) & set(pp.ATTACH_VERBS) and not set(verbs) & set(pp.FORBIDDEN_VERBS)
    assert data["scripts"]["dpidr"][0] == "exec DisableAutoUpdateFW"


def test_identify_default_argv_carries_no_device_interface_or_speed(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    _run(env, "identify", build_root=_manifest(env))
    [argv] = [a for a, s in zip(jl.argvs, jl.scripts) if "SWDReadDP" in s]
    assert not {"-device", "-if", "-speed", "-AutoConnect"} & set(argv)


def test_identify_default_keeps_the_probe_serial_and_speed(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    slices = [("m55_he", f"{{jlink_serial: '{SERIAL}', jlink_speed: 1000}}")]
    _run(env, "identify", build_root=_manifest(env, slices=slices))
    assert jl.probe_scripts() == [
        f"SelectEmuBySN {SERIAL}\nsi SWD\nspeed 1000\nSWDSelect\nSWDReadDP 0\nexit\n"
    ]


def test_identify_default_on_an_e8_he_sends_no_ap_pin(env, monkeypatch):
    from tan.commands import build_output

    (env / "metadata").mkdir()
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(
        build_output, "read_sdk_som_and_soc", lambda *a, **k: ("alif:ensemble:e8", "V", [], 0, [])
    )
    jl = FakeJlink(monkeypatch)
    _run(env, "identify", build_root=_manifest(env), core="m55_he")
    assert not any("CORESIGHT" in s or "connect" in s.split() for s in jl.probe_scripts())


@pytest.mark.parametrize("value", ["0xFFFFFFFF", "0x00000000", "garbage"])
def test_identify_default_refuses_a_dp_that_did_not_answer(env, monkeypatch, value):
    jl = FakeJlink(monkeypatch, dpidr=value)
    rc, data, issues, _ = _run(env, "identify")
    assert rc == 1 and codes(issues) == ["probe.dpidr-unread"]
    assert data["identity"]["dpidr"] is None and len(jl.probe_scripts()) == 1


def test_identify_attach_with_a_wrong_board_never_attaches(env, monkeypatch):
    jl = FakeJlink(monkeypatch, dpidr="0x0BE12477")
    rc, _d, issues, _ = _run(env, "identify", build_root=_manifest(env), attach=True)
    assert rc == 1 and codes(issues) == ["probe.dpidr-mismatch"]
    assert [s for s in jl.probe_scripts() if "connect" in s.split()] == []


@pytest.mark.parametrize("attempts", [1, 2])
def test_a_connect_under_reset_fallback_is_reported_not_passed_over(env, monkeypatch, attempts):
    """One attempt with `InhibitConnectRetries`, two without it (tan-cli#1661): one warning."""
    jl = FakeJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        if "connect" in script.split():
            out = Spawned(returncode=0, stdout=(
                "Attach to CPU failed. Executing connect under reset.\n" * attempts + out.stdout))
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _ = _run(env, "identify", core="m55_hp", attach=True)
    reset = [i for i in issues if i.code == "probe.connect-under-reset"]
    assert len(reset) == 1 and reset[0].severity == "warning" and "nRESET" in reset[0].message
    assert data["identity"]["mayReset"] is True


def test_attach_is_an_identify_option_only(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "1", attach=True)
    assert rc != 0 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []


@pytest.mark.parametrize("attach,sessions", [(False, ["dpidr"]), (True, ["dpidr", "attach"])])
def test_the_saved_transcript_records_each_guard_listing(env, monkeypatch, attach, sessions):
    """tan-cli#1606 bench finding: the log held only the probe sessions, not the
    `ShowEmuList` probe-pin verification that ran before each of them."""
    FakeJlink(monkeypatch)
    _rc, data, _i, _l = _run(env, "identify", build_root=_manifest(env), core="m55_he",
                             attach=attach)
    assert data["guard"]["runsBeforeEachSession"] is True
    log = open(data["transcriptPath"], encoding="utf-8").read()
    for label in sessions:
        head = f"## guard before {label}: ShowEmuList script (exactly as sent)\n"
        assert head + "exec DisableAutoUpdateFW\nShowEmuList\nexit\n" in log
        assert log.index(head) < log.index(f"## {label} script (exactly as sent)")
    assert log.count(f"Serial number: {SERIAL}") == len(sessions)


def test_parse_dp_read():
    assert jlink_output.parse_dp_read(BENCH_DP_TRANSCRIPT) == "0x4C013477"  # the real JLinkExe V9.74 output
    assert jlink_output.parse_dp_read("Read DP register 0 = 0x4C013477\n") == "0x4C013477"
    assert jlink_output.parse_dp_read("Found SW-DP with ID 0x4C013477\n") == "0x4C013477"
    assert jlink_output.parse_dp_read("Read DP register 0 = 0xFFFFFFFF\n") is None
    assert jlink_output.parse_dp_read("Could not read DP register\n") is None


def test_the_schema_version_is_the_string_every_other_command_uses(env, monkeypatch):
    FakeJlink(monkeypatch)
    _rc, data, _i, _l = _run(env, "identify", build_root=_manifest(env))
    assert data["schemaVersion"] == "1" == flash_cmd._data(".")["schemaVersion"]


def test_identify_runs_these_two_scripts_exactly(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    _run(env, "identify", build_root=_manifest(env), attach=True)
    from tan.core.flash_plan import FlashInputs, flow_d_preflight_script

    flash_args = {"jlink_device": "Cortex-M55", "expect_dpidr": "0x4C013477", "jlink_serial": SERIAL}
    shared, _expected = flow_d_preflight_script(
        FlashInputs(artefact="x.elf", flash_args=flash_args, core_id="m55_he", sku="S",
                    dry_run=False, force_confirm=False),
    )
    # The DP-level read is the chip ID check of `tan flash` (tan-cli#1693).
    first, second = jl.probe_scripts()[:2]
    assert first == shared
    # The --attach session after it inhibits the connect retries (tan-cli#1661). No access-port pin:
    # tan cannot resolve the manifest's SKU (tan-cli#1641).
    assert second.splitlines() == [
        f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000", "device Cortex-M55",
        ram_run.INHIBIT_CONNECT_RETRIES, "connect", "exit"]


@pytest.mark.parametrize("attach", [False, True])
def test_identify_flags_a_mismatch_and_runs_no_second_session(env, monkeypatch, attach):
    jl = FakeJlink(monkeypatch, dpidr="0x0BE12477")
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env), core="m55_he",
                               attach=attach)
    assert rc == 1 and codes(issues) == ["probe.dpidr-mismatch"]
    assert data["identity"]["dpidr"] == "0x0BE12477" and data["identity"]["dpidrMatch"] is False
    assert len(jl.probe_scripts()) == 1  # C: no core-check against the wrong board


@pytest.mark.parametrize("attach", [False, True])
def test_identify_unread_dpidr_stops_after_session_one(env, monkeypatch, attach):
    jl = FakeJlink(monkeypatch)
    monkeypatch.setattr(jl, "dpidr", "garbage")
    rc, _d, issues, _ = _run(env, "identify", build_root=_manifest(env), core="m55_he",
                             attach=attach)
    assert rc == 1 and codes(issues) == ["probe.dpidr-unread"] and len(jl.probe_scripts()) == 1


def test_identify_without_a_manifest_says_the_match_was_skipped(env, monkeypatch):
    FakeJlink(monkeypatch)
    rc, data, issues, _ = _run(env, "identify", attach=True)
    assert rc == 0 and codes(issues) == ["probe.itcm-not-checked", "probe.no-manifest"]
    assert all(i.severity == "info" for i in issues)
    assert data["identity"]["expectedDpidr"] is None and data["identity"]["dpidrMatch"] is None
    rc, data, issues, _ = _run(env, "identify")  # tan-cli#1606: the default DP-level read
    assert rc == 0 and codes(issues) == ["probe.core-not-checked", "probe.no-manifest"]
    assert all(i.severity == "info" for i in issues)
    assert data["identity"]["expectedDpidr"] is None and data["identity"]["dpidrMatch"] is None


@pytest.mark.parametrize("core", [None, "m55_hp"])
def test_identify_of_the_hp(env, monkeypatch, core):
    jl = FakeJlink(monkeypatch, ap="hp")
    slices = [("m55_hp", "{expect_dpidr: '0x4C013477'}")]
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env, slices=slices), core=core,
                               attach=True)
    assert rc == 0, issues
    assert data["identity"]["itcmVerdict"] == "not-checked" and data["identity"]["core"] == "hp"
    assert not any("mem32" in sc for sc in jl.probe_scripts())


@pytest.mark.parametrize("ap,expect_codes,rc", [
    ("hp", ["probe.itcm-not-checked", "probe.core-mismatch"], 1),
    ("multiple", ["probe.itcm-not-checked", "probe.core-mismatch"], 1),  # includes the HP AP
    ("unidentified", ["probe.itcm-not-checked"], 0),
])
@pytest.mark.parametrize("claim", ["core", "slice"])
def test_the_core_is_the_attached_one_and_not_the_claimed_one(
        env, monkeypatch, ap, expect_codes, rc, claim):
    jl = FakeJlink(monkeypatch, ap=ap)
    root = _manifest(env)  # one armed HE slice
    got_rc, data, issues, _ = _run(env, "identify", build_root=root,
                                   core="m55_he" if claim == "core" else None, attach=True)
    assert not any("mem32" in sc for sc in jl.scripts), jl.scripts
    assert data["identity"]["itcmVerdict"] == "not-checked"
    assert got_rc == rc and codes(issues) == expect_codes


def test_the_window_message_is_core_neutral(env, monkeypatch):
    FakeJlink(monkeypatch)
    _rc, _d, issues, _ = _run(env, "read", "0x50000000", "1", core="m55_hp")
    assert "every core" in issues[0].message and "unhaltable" in issues[0].message
    assert "HE session must not" not in issues[0].message


@pytest.mark.parametrize("core,ap", [("m55_he", "hp"), ("m55_hp", "he")])
def test_identify_with_a_contradicted_core_is_an_error(env, monkeypatch, core, ap):
    FakeJlink(monkeypatch, ap=ap)
    rc, _d, issues, _ = _run(env, "identify", core=core, attach=True)
    assert rc == 1 and "probe.core-mismatch" in codes(issues)


# ── read ────────────────────────────────────────────────────────────────────


def test_read_happy_path_returns_hex_words_and_the_attach(env, monkeypatch):
    jl = FakeJlink(monkeypatch, mem={0x80010000: (0xAABBCCDD, 1, 2, 3)})
    rc, data, issues, _ = _run(env, "read", "0x80010000", "4")
    assert rc == 0 and issues == []
    assert data["read"]["data"] == ["0xAABBCCDD", "0x00000001", "0x00000002", "0x00000003"]
    assert data["read"]["address"] == "0x80010000" and data["read"]["words"] == 4
    assert data["read"]["attached"]["apAddr"] == "0x00300000"
    assert [l for l in jl.probe_scripts()[0].splitlines() if l.startswith("mem32")] == [
        "mem32 0xE000EDF0, 0x1", "mem32 0x80010000, 0x4", "mem32 0xE000EDF0, 0x1"
    ]
    assert len(jl.probe_scripts()) == 1  # never a core-check session
    assert data["coreState"] == {"read": {"dhcsr": ["0x01010001"] * 2, "reliable": True}}


@pytest.mark.parametrize("states,cause", [
    ((LOCKUP, HEALTHY), "in lockup (DHCSR 0x02190001)"),
    ((HEALTHY, LOCKUP), "in lockup (DHCSR 0x02190001)"),
    ((HEALTHY, RESTARTED), "the core restarted during the read (DHCSR 0x03110001)"),
])
def test_a_read_that_can_have_wrong_words_warns(env, monkeypatch, states, cause):
    """tan-cli#1755: the words and the exit code stay."""
    FakeJlink(monkeypatch, mem={0x80010000: (0, 7)}, dhcsr=states)
    rc, data, issues, lines = _run(env, "read", "0x80010000", "2")
    assert rc == 0 and data["read"]["data"] == ["0x00000000", "0x00000007"]
    assert codes(issues) == ["probe.read-unreliable"] and issues[0].severity == "warning"
    assert cause in issues[0].message and data["coreState"]["read"]["reliable"] is False
    assert ("`tan probe dump 0x80010000 0x8 --out FILE --halt --core m55_he` reads"
            in issues[0].message)
    assert lines[-1] == f"probe read: {issues[0].message}" and len(lines) == 3


@pytest.mark.parametrize("states", [(HEALTHY,), (), (HEALTHY, 0xFFFFFFFF), (0, HEALTHY)])
def test_a_read_without_a_known_state_of_the_core_warns(env, monkeypatch, states):
    FakeJlink(monkeypatch, dhcsr=states)
    rc, data, issues, _ = _run(env, "read", "0x80010000", "2")
    assert rc == 0 and codes(issues) == ["probe.read-unreliable"] and "read" in data
    assert "Check the debug cable" in issues[0].message and "--halt" not in issues[0].message


def test_a_read_through_another_core_gets_no_advice_to_halt_it(env, monkeypatch):
    FakeJlink(monkeypatch, dhcsr=(LOCKUP, LOCKUP), ap="unidentified")
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "2")
    assert rc == 0 and codes(issues) == ["probe.read-unreliable"]
    assert "--halt" not in issues[0].message and "cannot make a safe dump" in issues[0].message


def test_an_old_reset_is_no_warning(env, monkeypatch):
    """S_RESET_ST stays set until it is read."""
    FakeJlink(monkeypatch, dhcsr=(RESTARTED, HEALTHY))
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "2")
    assert rc == 0 and issues == []


@pytest.mark.parametrize("address,words", [("0xE000EDF0", "1"), ("0xE000EDE0", "8")])
def test_a_read_of_dhcsr_itself_has_no_read_in_front_of_it(env, monkeypatch, address, words):
    """A read clears S_RESET_ST, so tan would hide the bit from the user."""
    jl = FakeJlink(monkeypatch, mem={int(address, 16): (LOCKUP,) * int(words)})
    rc, data, issues, _ = _run(env, "read", address, words)
    assert rc == 0 and issues == [] and data["read"]["data"][-1] == "0x02190001"
    assert jl.probe_scripts()[-1].count("mem32") == 1 and "coreState" not in data


def test_read_defaults_to_four_words_and_accepts_decimal(env, monkeypatch):
    FakeJlink(monkeypatch)
    rc, data, _i, _l = _run(env, "read", "2147549184")
    assert rc == 0 and data["read"]["address"] == "0x80010000" and data["read"]["words"] == 4


def test_read_too_large_is_refused_before_any_spawn(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "257")
    assert rc != 0 and codes(issues) == ["probe.read-too-large"] and jl.scripts == []
    rc, data, _i, _l = _run(env, "read", "0x80010000", "256")
    assert rc == 0 and data["read"]["words"] == 256


# The `ap` dimension adds no branch coverage (the refusal precedes any spawn); it is here to
# pin that no attach, however it looks, can unlock the window or reach the J-Link.
@pytest.mark.parametrize("ap", ["hp", "multiple", "unidentified", "he", "conflict-hp"])
@pytest.mark.parametrize("core", [None, "m55_he", "m55_hp"])
@pytest.mark.parametrize("addr,words", [("0x50000000", "4"), ("0x58000000", "1"),
                                         ("0x5FFFFFFC", "1"), ("0x4FFFFFFC", "2")])
def test_the_window_is_refused_on_every_attach_and_never_spawns(env, monkeypatch, ap, core, addr, words):
    jl = FakeJlink(monkeypatch, ap=ap.replace("conflict-", ""))
    rc, data, issues, _ = _run(env, "read", addr, words, core=core, build_root=_manifest(env))
    assert rc != 0 and codes(issues) == ["probe.read-unsafe-region"]
    assert jl.scripts == [] and "read" not in data


@pytest.mark.parametrize("addr,words", [("0x4FFFFFFC", "1"), ("0x60000000", "1")])
def test_the_window_edges_are_exact(env, monkeypatch, addr, words):
    FakeJlink(monkeypatch)
    rc, data, issues, _ = _run(env, "read", addr, words)
    assert rc == 0, issues
    assert data["read"]["address"] == f"0x{int(addr, 16):08X}"


@pytest.mark.parametrize("addr,words", [("0xFFFFFFFC", "2"), ("4294967296", "1"), ("0x80010000", "0"),
                                         ("0x80010000", "abc"), ("0x80010000", "-1"),
                                         ("0x80010000;erase", "4"), ("-4", "4"), ("1e3", "4"),
                                         ("0x8001000G", "4"), ("", "4"), ("0x1_0000", "4"),
                                         ("0x80010002", "4")])
def test_read_refuses_bad_ranges_and_numbers(env, monkeypatch, addr, words):
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "read", addr, words)
    assert rc != 0 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []


def test_read_checks_its_own_banner_dpidr_against_the_manifest(env, monkeypatch):
    jl = FakeJlink(monkeypatch, dpidr="0x0BE12477")
    rc, data, issues, _ = _run(env, "read", "0x80010000", "4", build_root=_manifest(env))
    assert rc == 1 and codes(issues) == ["probe.dpidr-mismatch"] and "read" not in data
    assert len(jl.probe_scripts()) == 1


def test_read_with_a_contradicted_core_returns_an_error_and_no_words(env, monkeypatch):
    FakeJlink(monkeypatch, ap="hp")
    rc, data, issues, _ = _run(env, "read", "0x80010000", "4", core="m55_he")
    assert rc == 1 and codes(issues) == ["probe.core-mismatch"] and "read" not in data


# ── manifest handling ───────────────────────────────────────────────────────


def test_flash_args_apply_even_without_expect_dpidr(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    slices = [("m55_he", f"{{jlink_serial: '{SERIAL}', jlink_speed: 1000}}")]
    _run(env, "read", "0x80010000", "1", build_root=_manifest(env, slices=slices))
    assert "speed 1000" in jl.probe_scripts()[0] and f"SelectEmuBySN {SERIAL}" in jl.probe_scripts()[0]


def test_slices_with_different_serials_are_ambiguous_without_core(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    slices = [("m55_he", "{jlink_serial: '111'}"), ("m55_hp", "{jlink_serial: '222'}")]
    root = _manifest(env, slices=slices)
    rc, _d, issues, _ = _run(env, "identify", build_root=root)
    assert rc == 1 and codes(issues) == ["probe.failed"] and "--core" in issues[0].message
    assert jl.scripts == []
    FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "1", core="m55_hp", build_root=root)
    assert "probe.failed" not in codes(issues)


def test_an_unusable_manifest_is_a_warning_not_a_silent_note(env, monkeypatch):
    FakeJlink(monkeypatch)
    build = env / "build"
    build.mkdir()
    (build / "system-manifest.yaml").write_text("schema_version: [", encoding="utf-8")
    rc, data, issues, _ = _run(env, "read", "0x80010000", "1")
    assert rc == 0 and codes(issues) == ["probe.manifest-unusable"]
    assert issues[0].severity == "warning" and data["manifestPresent"] is True


def test_a_part_number_jlink_device_is_substituted_and_reported(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    slices = [("m55_he", "{jlink_device: AE822FA0E5597LS0_M55_HE}")]
    _rc, data, _i, _l = _run(env, "read", "0x80010000", "1", build_root=_manifest(env, slices=slices))
    assert data["jlink"]["device"] == "Cortex-M55"
    assert data["jlink"]["deviceSubstitutedFrom"] == "AE822FA0E5597LS0_M55_HE"
    assert "device Cortex-M55" in jl.probe_scripts()[0]


# ── scripts, transcript, envelope ───────────────────────────────────────────

#: tan-cli#1606 added the two DP-level verbs (`swdselect`, `swdreaddp`) the default
#: identify sends; both are reads, neither attaches a CPU.
ALLOWED = {"selectemubysn", "si", "speed", "device", "connect", "mem32", "exit", "exec", "showemulist",
           "swdselect", "swdreaddp"}


def assert_inhibit_order(script):
    """tan-cli#1661: once, after the probe is selected (it has no effect ahead of
    `SelectEmuBySN`), before the access-port pin and `connect`."""
    lines = script.splitlines()
    assert lines.count("exec InhibitConnectRetries = 1") == 1, script
    at = lines.index("exec InhibitConnectRetries = 1")
    [select] = [i for i, ln in enumerate(lines) if ln.startswith("SelectEmuBySN ")]
    pins = [i for i, ln in enumerate(lines) if "CORESIGHT" in ln]
    assert select < at < min([*pins, lines.index("connect")]), script


def test_every_attaching_probe_session_inhibits_connect_retries(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    _run(env, "identify", core="m55_he", build_root=_manifest(env), attach=True)
    _run(env, "read", "0x80010000", "4", core="m55_he", build_root=str(env / "none"))  # AP pin
    attaching = [s for s in jl.scripts if "connect" in s.split()]
    assert len(attaching) == 2 and "CORESIGHT" in attaching[1]
    for script in attaching:
        assert_inhibit_order(script)
    # The DP-level read attaches nothing, so there is no connect to limit.
    assert not any("Inhibit" in s for s in jl.scripts if s not in attaching)
    assert pp.make_preamble("123", 4000, "Cortex-M55", 0x00300000) == [
        "SelectEmuBySN 123", "si SWD", "speed 4000", "device Cortex-M55",
        "exec InhibitConnectRetries = 1",
        "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000",
        "exec CORESIGHT_SetIndexAHBAPToUse = 0", "connect",
    ]


def test_no_probe_script_contains_a_mutating_verb(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    _run(env, "identify", build_root=_manifest(env))
    _run(env, "identify", build_root=_manifest(env), attach=True)
    _run(env, "read", "0x80010000", "4")
    scripts = jl.scripts[:]
    pre = preamble("123", 4000, "Cortex-M55")
    scripts += [pp.identity_script(pre), pp.read_script(pre, 0x80010000, 256),
                pp.dp_script(pre),
                pp.dp_script(preamble("123", 4000, "Cortex-M55", ap_addr=0x00300000))]
    assert len(scripts) >= 5
    for script in scripts:
        verbs = pp.script_verbs(script)
        assert not set(verbs) & set(pp.FORBIDDEN_VERBS), script
        assert set(verbs) <= ALLOWED, script


def test_real_spawn_path_prefix_name_and_a_failing_session(env, monkeypatch):
    """Through the REAL `jlink_runner.spawn`: the first line of every script on disk is exactly
    `exec DisableAutoUpdateFW`, the temp files are `tan-probe-*.jlink`, and a FAILING
    session still only ever sent allowlisted verbs."""
    seen = []

    def fake_spawn(argv, exe, timeout, extra_env=None, watch=None, listener=None):
        path = argv[-1]
        seen.append((os.path.basename(path), open(path, encoding="utf-8").read()))
        return Spawned(stderr="Cannot connect to target.", returncode=1)

    monkeypatch.setattr(jlink_process, "run_process", fake_spawn)
    rc, _d, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert rc == 1 and issues
    assert seen, "nothing was spawned"
    for name, text in seen:
        assert name.startswith("tan-probe-") and name.endswith(".jlink")
        assert text.splitlines()[0] == "exec DisableAutoUpdateFW"
        assert set(pp.script_verbs(text)) <= ALLOWED
        assert not set(pp.script_verbs(text)) & set(pp.FORBIDDEN_VERBS)


#: A program that plays JLinkExe: it lists the probe, dies of SIGSEGV in its first session, and
#: then answers. `tan reset` uses it too.
FAKE_PROGRAM = f"""#!{sys.executable}
import os, signal, sys
script = open(sys.argv[-1]).read()
assert sys.argv[1:3] == ["-NoGui", "1"] and script.startswith("exec DisableAutoUpdateFW\\n")
if "ShowEmuList" in script:
    print("J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link")
    sys.exit(0)
print("Processing script file...\\nJ-Link>exec DisableAutoUpdateFW\\nOK (returned: 0)", flush=True)
marker = os.path.join(os.path.dirname(sys.argv[0]), "crashed")
if not os.path.exists(marker):
    open(marker, "w").close()
    os.kill(os.getpid(), signal.SIGSEGV)
print("VTref=1.780V\\nRead DP register 0 = 0x4C013477\\nScript processing completed.")
"""


def test_a_real_program_that_crashes_once(env, monkeypatch):
    program = env / "tools" / "JLinkExe"
    program.write_text(FAKE_PROGRAM.replace("sys.argv[0]", repr(str(program))), encoding="utf-8")
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert rc == 0 and data["identity"]["dpidr"] == "0x4C013477", issues
    assert codes(issues) == ["probe.jlink-retried", "probe.core-not-checked"]
    link = data["connection"]
    assert [a["returncode"] for a in link["attempts"]] == [0, -11, 0, 0]
    assert link["cause"] is None and link["transcriptPath"] == data["transcriptPath"]


def test_a_board_without_power_is_named(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        return out if "ShowEmuList" in script else Spawned(
            "VTref=0.000V\nRead DP register 0 = 0x00000000\nScript processing completed.\n",
            returncode=0)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert rc == 1 and codes(issues) == ["probe.dpidr-unread"]
    assert issues[0].message == ("The probe works, but the board has no power (target voltage "
                                 "0.0 V). Switch the board on, check the debug cable and run the "
                                 "command again.")
    assert data["connection"]["cause"] == "no-target-power"


def test_the_wrong_chip_and_a_missing_jlink_are_named(env, monkeypatch):
    FakeJlink(monkeypatch, dpidr="0x0BE12477")
    _rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert codes(issues) == ["probe.dpidr-mismatch"] and data["connection"]["cause"] == "wrong-chip"
    assert issues[0].message == (
        "The connected chip reports the ID 0x0BE12477, but this build is for 0x4C013477. Check that the "
        "project is for this board; if several boards are connected, choose the probe with --probe-serial, "
        "or on Linux with --probe-usb-path.")
    monkeypatch.setattr(probe_cmd, "find_jlink", lambda *_a: None)
    _rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert codes(issues) == ["probe.failed"] and "--jlink" in issues[0].message
    assert data["connection"] == {"cause": "jlink-missing", "attempts": [], "transcriptPath": None}


def test_a_jdk_jlink_is_refused_by_name_and_has_the_same_cause(env, tmp_path):
    """tan-cli#1694 and #1693 together: the message of the one, `data.connection` of the other."""
    jdk = tmp_path / "jdk"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "release").write_text('JAVA_VERSION="21"\n', encoding="utf-8")
    jlink = jdk / "bin" / "jlink"
    jlink.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    _rc, data, issues, _ = probe_cmd._run(
        "identify", None, None, None, _manifest(env), None, "3-4.2", str(jlink), str(env),
        enumerate_probes=lambda: [PROBE])
    assert codes(issues) == ["probe.failed"]
    assert issues[0].message.startswith(f"--jlink names {jlink}, which is the `jlink` linker")
    assert data["connection"] == {"cause": "jlink-missing", "attempts": [], "transcriptPath": None}


def test_the_envelope_records_the_exact_text_sent_and_a_transcript(env, monkeypatch):
    FakeJlink(monkeypatch)
    root = _manifest(env)
    _rc, data, _i, _l = _run(env, "read", "0x80010000", "2", build_root=root)
    sent = data["scripts"]["read"]
    assert sent[0] == "exec DisableAutoUpdateFW" and "mem32 0x80010000, 0x2" in sent
    assert data["guard"]["script"] == ["exec DisableAutoUpdateFW", "ShowEmuList", "exit"]
    log = data["transcriptPath"]
    assert log.startswith(os.path.join(root, "flash-logs", "probe-read-"))
    assert "exec DisableAutoUpdateFW" in open(log, encoding="utf-8").read()


def test_without_a_build_root_the_transcript_goes_to_the_stable_cache_dir(env, monkeypatch):
    FakeJlink(monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(env / "xdg"))
    _rc, data, _i, _l = _run(env, "read", "0x80010000", "1", build_root=str(env / "nope"))
    assert os.path.isfile(data["transcriptPath"])
    assert data["transcriptPath"].startswith(str(env / "xdg" / "tan" / "probe-logs"))


def test_the_cli_emits_the_envelope_shape(env, monkeypatch):
    FakeJlink(monkeypatch, mem={0x80010000: ITCM})
    result = CliRunner().invoke(
        app, ["probe", "read", "0x80010000", "4", "--build-root", str(env / "build"),
              "--project", str(env), "--format", "json"],
    )
    doc = json.loads(result.stdout)
    assert result.exit_code == 0 and doc["command"] == "probe" and doc["ok"] is True
    assert doc["exitCode"] == 0 and doc["issues"] == []
    assert doc["data"]["schemaVersion"] == "1"
    assert doc["data"]["verb"] == "read" and doc["data"]["read"]["data"][0] == "0x20003000"
    bad = CliRunner().invoke(app, ["probe", "read", "0x80010000", "999", "--format", "json"])
    doc = json.loads(bad.stdout)
    assert bad.exit_code != 0 and doc["ok"] is False and doc["issues"][0]["code"] == "probe.read-too-large"
    unk = CliRunner().invoke(app, ["probe", "bogus", "--format", "json"])
    assert json.loads(unk.stdout)["issues"][0]["code"] == "probe.unknown-verb"


# ── the pure decisions (tan.core.probe_plan) ────────────────────────────────


@pytest.mark.parametrize("addr,words,refused", [
    (0x4FFFFFFC, 1, False), (0x4FFFFFFC, 2, True), (0x50000000, 1, True), (0x5FFFFFFC, 1, True),
    (0x60000000, 1, False), (0x58000000, 256, True),
])
def test_window_rule(addr, words, refused):
    assert (pp.window_refusal(addr, words) is not None) is refused


def test_select_slice():
    he, hp = ("m55_he", {"jlink_serial": "1", "expect_dpidr": "0xA"}), ("m55_hp", {"jlink_serial": "2"})
    assert pp.select_slice([he], None) == (
        {"jlink_serial": "1", "expect_dpidr": "0xA"}, "m55_he", None, None)
    assert pp.select_slice([he, hp], "m55_hp")[1:] == ("m55_hp", None, None)
    assert pp.select_slice([he, hp], None)[2].endswith("pass --core m55_he or --core m55_hp to pick one")
    same = [("m55_he", {"jlink_serial": "1"}), ("m55_hp", {"jlink_serial": "1", "expect_dpidr": "0xA"})]
    args, selected, problem, _note = pp.select_slice(same, None)
    assert args["expect_dpidr"] == "0xA" and selected is None and problem is None
    assert pp.select_slice([("m55_he", None)], None) == ({}, None, None, None)
    # a serial pinned by exactly one slice is carried onto the chosen (armed) args
    pinned = [("m55_he", {"expect_dpidr": "0xA"}), ("m55_hp", {"jlink_serial": "7"})]
    assert pp.select_slice(pinned, None)[0] == {"expect_dpidr": "0xA", "jlink_serial": "7"}
    # --core naming a core with no slice is reported, not silently {}
    args, selected, problem, note = pp.select_slice([he], "m55_hp")
    assert args == {} and selected is None and problem is None and "m55_hp" in note
    assert pp.select_slice([], "m55_hp") == ({}, None, None, None)


def test_claimed_core_and_contradiction_and_dpidr_rules():
    assert pp.claimed_core("m55_hp", "m55_he") == "m55_hp"
    assert pp.claimed_core(None, "m55_he") == "m55_he" and pp.claimed_core(None, "weird") is None
    assert pp.core_contradiction("m55_he", "hp") and pp.core_contradiction("m55_hp", "he")
    assert pp.core_contradiction("m55_he", "conflict")  # tan-cli#1488
    assert pp.core_contradiction("m55_he", "unidentified") is None
    assert pp.core_contradiction(None, "hp") is None
    assert pp.dpidr_state(None, "0x1") is None and pp.dpidr_state("0x4C013477", None) == "unread"
    assert pp.dpidr_state("0x4c013477", "0x4C013477") is None
    assert pp.dpidr_state("0x4C013477", "0x0BE12477") == "mismatch"


def test_a_core_with_no_slice_is_reported_in_the_envelope(env, monkeypatch):
    FakeJlink(monkeypatch, ap="hp")
    rc, _d, issues, _ = _run(env, "read", "0x80010000", "1", core="m55_hp", build_root=_manifest(env))
    assert rc == 0 and codes(issues) == ["probe.no-manifest"] and "no slice" in issues[0].message


# tan-cli#1566: the same E8 HE pin as `tan flash --ram`; tan-cli#1641: the HP's too.
@pytest.mark.parametrize(
    "silicon, core, ap",
    [
        ("alif:ensemble:e8", "m55_he", ram_run.HE_AP_ADDR),
        ("alif:ensemble:e4", "m55_he", None),
        ("alif:ensemble:e8", "m55_hp", ram_run.HP_AP_ADDR),
        ("alif:ensemble:e4", "m55_hp", None),
    ],
)
def test_the_ap_pin_reaches_probe_only_for_an_e8_attach(env, monkeypatch, silicon, core, ap):
    from tan.commands import build_output

    (env / "metadata").mkdir()
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(
        build_output, "read_sdk_som_and_soc", lambda *a, **k: (silicon, "V", [], 0, [])
    )
    jl = FakeJlink(monkeypatch, ap=core.removeprefix("m55_"))
    slices = [(core, "{jlink_device: Cortex-M55}")]
    _rc, data, _i, _l = _run(env, "identify", build_root=_manifest(env, slices=slices), core=core,
                             attach=True)
    # tan-cli#1606: the pin belongs to the attaching sessions; the DP-level read has no AP
    dp = [s for s in jl.probe_scripts() if "SWDReadDP" in s]
    assert len(dp) == 1 and "CORESIGHT" not in dp[0]
    scripts = [s for s in jl.probe_scripts() if "SWDReadDP" not in s]
    assert scripts and all(("CORESIGHT" in s) is (ap is not None) for s in scripts)
    if ap is not None:  # the pin sits right before `connect`, as in the --ram attach
        assert all(
            s.splitlines()[s.splitlines().index("connect") - 2 : s.splitlines().index("connect")]
            == ram_run.ap_pin_lines(ap)
            for s in scripts
        )
        assert data["apPin"] == {"address": f"0x{ap:08X}", "source": "silicon", "silicon": silicon}
    else:
        assert data["apPin"] == {"address": None, "source": "scan", "silicon": silicon}


def test_build_root_is_the_dir_above_build_as_for_flash(env, monkeypatch):
    """tan-cli#1589: the `--build-root` value `tan build`/`tan flash` take
    (manifest at <root>/build/) also finds the manifest here."""
    _manifest(env)
    _rc, data, issues, _ = _run(env, "identify", build_root=str(env), core="m55_he")
    assert data["manifestPresent"] is True
    assert data["buildRoot"] == str(env / "build")  # where the manifest was found, as flash
    assert "probe.no-manifest" not in codes(issues)


# ── tan-cli#1749: a failed read can leave the debug port stuck ──────────────


@pytest.mark.parametrize("rc", [0, 1])
@pytest.mark.parametrize("ap", ["he", "none"])
def test_a_failed_read_names_the_possible_reset(env, monkeypatch, rc, ap):
    jl = FakeJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        if "mem32" in script:
            head = _banner("he", "0x4C013477", script) if ap == "he" else ""
            return Spawned(f"{head}Could not read memory.\nScript processing completed.\n",
                           returncode=rc)
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    got, _d, issues, _ = _run(env, "read", "0x02000000", "4", core="m55_he")
    [error] = [i for i in issues if i.severity == "error"]
    assert got == 1
    assert error.message.endswith(
        "The debug port may now be stuck. The next connection may reset the board, also Linux. If "
        "it cannot connect, run `tan reset`; it restarts Linux too.") == (ap == "he")


@pytest.mark.parametrize("change,core,code", [
    (("0x411FD220", "0x410FD210"), "conflict", "probe.core-mismatch"),
    ((ACCEPTED, ""), "unidentified", None)])
def test_identify_attach_needs_the_whole_banner_of_the_e8(env, monkeypatch, change, core, code):
    """No manifest, so the name of the core pins the port."""
    jl = FakeJlink(monkeypatch)

    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        out.stdout = out.stdout.replace(*change)
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _ = _run(env, "identify", core="m55_he", attach=True)
    assert data["identity"]["core"] == core and rc == (1 if code else 0)
    assert code is None or code in codes(issues)
    assert "not identified" in [i for i in issues if i.code == "probe.itcm-not-checked"][0].message
    assert sum("connect" in s.splitlines() for s in jl.scripts) == 1


# ── a wrapper that starts J-Link again (tan-cli#1749) ───────────────────────


def start_again(monkeypatch, jl, first):
    """Every session with `connect` has the output of an earlier start in front."""
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        if "connect" in script.splitlines():
            out.stdout = f"{first}{SECOND_START}{out.stdout}"
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)


SECOND_START = "SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)\n"
#: the first start died while it opened the probe
OPEN_CRASH = SECOND_START + (
    "J-Link Command File read successfully.\nProcessing script file...\n"
    "J-Link>exec DisableAutoUpdateFW\nJ-Link>SelectEmuBySN 000999000001\n"
    "Connecting to J-Link ...O.K.\nFirmware: J-Link V13 compiled Aug 26 2026 13:07:02\n"
    "Hardware version: V13.00\nS/N: 999000001\n")
#: it died after it had named the core; and the same without its first line
AT_TARGET = OPEN_CRASH + "J-Link>si SWD\n" + _banner(
    script="exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000")
LOST_LINE = AT_TARGET.partition("\n")[2]


def test_identify_after_a_start_that_never_reached_the_target(env, monkeypatch):
    start_again(monkeypatch, FakeJlink(monkeypatch), OPEN_CRASH)
    rc, data, issues, _ = _run(env, "identify", core="m55_he", attach=True)
    assert rc == 0 and data["identity"]["core"] == "he", issues
    [note] = [i for i in issues if i.code == "probe.jlink-retried"]
    assert "started J-Link 2 times" in note.message
    assert "probe.core-mismatch" not in codes(issues)


@pytest.mark.parametrize("first", [AT_TARGET, LOST_LINE])
def test_identify_after_a_start_that_reached_the_target_names_no_core(env, monkeypatch, first):
    start_again(monkeypatch, FakeJlink(monkeypatch), first)
    rc, data, issues, _ = _run(env, "identify", core="m55_he", attach=True)
    assert rc == 0 and data["identity"]["core"] == "unidentified"  # it reports, it does not refuse
    [note] = [i for i in issues if i.code == "probe.itcm-not-checked"]
    assert "J-Link was started 2 times" in note.message
