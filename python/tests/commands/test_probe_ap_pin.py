# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1641: `tan probe` picks the Ensemble E8 access port from the core name when
there is no manifest, and gates every core-name or HP pin on a DP-level SW-DP read.
No hardware: `jlink_runner.spawn` is the stub J-Link of `test_probe_command.py`."""
from __future__ import annotations

import os

import pytest

from tan.commands import probe_cmd
from tan.core import probe_plan as pp
from tan.core import ram_run
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    FakeJlink, _manifest, _run, codes, env,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")


class ScanLandsOnHp(FakeJlink):
    """The AEN803 bench shape of tan-cli#1641: J-Link's own AP scan finds the HP first, so
    the attach lands on the HE only when the script pins the HE's AP."""

    def _spawn(self, argv, script, *a, **kw):
        pinned = {"0x00300000": "he", "0x00200000": "hp"}
        self.ap = next((c for addr, c in pinned.items() if f"Addr={addr}" in script), "hp")
        return super()._spawn(argv, script, *a, **kw)


def _e8_sdk(env, monkeypatch, silicon="alif:ensemble:e8"):
    from tan.commands import build_output

    (env / "metadata").mkdir(exist_ok=True)
    monkeypatch.setattr(probe_cmd, "resolve_metadata_sdk_root", lambda *_a: env)
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc",
                        lambda *a, **k: (silicon, "V", [], 0, []))


def _dp_then_attach(jl):
    """The gated shape: the DP-level read first (no `connect`, no AP pin), then the attach."""
    dp, *rest = jl.probe_scripts()
    assert "SWDReadDP" in dp and "connect" not in dp.split() and "CORESIGHT" not in dp
    return rest


def test_read_on_the_he_with_no_manifest_pins_the_he_ap_after_the_dp_gate(env, monkeypatch):
    jl = ScanLandsOnHp(monkeypatch, mem={0xE000ED28: (0x8200, 0, 0, 0)})
    rc, data, issues, _ = _run(env, "read", "0xE000ED28", "4", core="m55_he")
    assert rc == 0 and "probe.core-mismatch" not in codes(issues), issues
    assert data["read"]["data"][0] == "0x00008200"
    assert data["apPin"] == {"address": "0x00300000", "source": "core-name", "silicon": None}
    assert data["dpGate"] == {"dpidr": "0x4C013477", "required": "0x4C013477", "match": True}
    [script] = _dp_then_attach(jl)
    assert "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000" in script


def test_an_unresolved_manifest_part_is_not_assumed_to_be_an_e8(env, monkeypatch):
    """tan-cli#1641 review: a manifest naming a SKU tan cannot resolve (no SDK) is not an
    E8 by default -- no pin, and the refusal points at --sdk-root, not --build-root."""
    jl = ScanLandsOnHp(monkeypatch)
    rc, data, issues, _ = _run(env, "read", "0xE000ED28", "4", core="m55_he",
                               build_root=_manifest(env))
    assert data["apPin"] == {"address": None, "source": "part-unresolved", "silicon": None}
    assert not any("CORESIGHT" in s for s in jl.probe_scripts())
    assert rc == 1 and codes(issues) == ["probe.core-mismatch"]
    assert "--sdk-root" in issues[0].message and "--build-root" not in issues[0].message


def test_no_manifest_is_not_reported_when_the_dpidr_was_compared(env, monkeypatch):
    """tan-cli#1684: `dpidrMatch: true` came with "the DPIDR match was skipped"."""
    FakeJlink(monkeypatch)
    rc, data, issues, _ = _run(env, "identify", core="m55_he", attach=True)
    assert rc == 0 and data["identity"]["dpidrMatch"] is True
    assert data["identity"]["expectedDpidr"] == "0x4C013477"
    assert "probe.no-manifest" not in codes(issues), issues
    # the DP-only read compares with nothing, so the note stays
    _rc, data, issues, _ = _run(env, "identify", core="m55_he")
    assert data["identity"]["dpidrMatch"] is None and "probe.no-manifest" in codes(issues)


def _with_silicon(env, silicon, **kw):
    """`_manifest`, with `hw_info.silicon` as `tan build` writes it."""
    root = _manifest(env, **kw)
    path = env / "build" / "system-manifest.yaml"
    text = path.read_text(encoding="utf-8").replace(
        "hw_info: {sku: S}", f"hw_info: {{sku: S, silicon: '{silicon}'}}")
    path.write_text(text, encoding="utf-8")
    return root


@pytest.mark.parametrize("core,address", [("m55_he", "0x00300000"), ("m55_hp", "0x00200000")])
def test_without_an_sdk_the_manifests_silicon_pins_the_core(env, monkeypatch, core, address):
    """tan-cli#1679: no alp-sdk root, but the build manifest names the chip."""
    jl = ScanLandsOnHp(monkeypatch)
    root = _with_silicon(env, "alif:ensemble:e8", slices=[(core, "{expect_dpidr: '0x4C013477'}")])
    for verb, args in (("read", ("0x20000000", "1")), ("identify", (None, None))):
        rc, data, issues, _ = _run(env, verb, *args, core=core, build_root=root,
                                   attach=verb == "identify")
        assert rc == 0, issues
        assert data["apPin"] == {
            "address": address, "source": "silicon", "silicon": "alif:ensemble:e8"}
    assert all(f"Addr={address}" in s for s in jl.probe_scripts() if "connect" in s.split())
    _rc, data, issues, _ = _run(env, "regs", core=core, build_root=root)
    assert "probe.part-unresolved" not in codes(issues) and data["apPin"]["address"] == address


def test_a_manifest_part_that_is_not_an_e8_keeps_the_scan(env, monkeypatch):
    jl = FakeJlink(monkeypatch)
    _rc, data, _i, _l = _run(env, "read", "0x20000000", "1", core="m55_he",
                             build_root=_with_silicon(env, "alif:ensemble:e4"))
    assert data["apPin"] == {"address": None, "source": "scan", "silicon": "alif:ensemble:e4"}
    assert not any("CORESIGHT" in s for s in jl.probe_scripts())


@pytest.mark.parametrize("verb,args", [("read", ("0x20000000", "1")), ("regs", (None, None)),
                                       ("identify", (None, None))])
def test_a_manifest_and_an_sdk_that_name_different_parts_are_refused(env, monkeypatch, verb, args):
    _e8_sdk(env, monkeypatch, "alif:ensemble:e4")
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, verb, *args, core="m55_he",
                             build_root=_with_silicon(env, "alif:ensemble:e8"))
    assert rc == 1 and codes(issues) == ["probe.part-conflict"] and jl.scripts == []
    for text in ("alif:ensemble:e8", "alif:ensemble:e4", "hw_info.silicon", "--sdk-root"):
        assert text in issues[0].message


def test_manifest_part_rule():
    e8, e4 = "alif:ensemble:e8", "alif:ensemble:e4"
    assert pp.manifest_part("S", None, e8) == pp.manifest_part("S", e8, None) == e8
    assert pp.manifest_part("S", e8, e8) == e8
    assert pp.manifest_part("S", None, None) is None and pp.manifest_part("S", None, "") is None
    with pytest.raises(pp.PartConflict):
        pp.manifest_part("S", e4, e8)


def test_read_on_the_hp_with_no_manifest_pins_the_hp_ap_after_the_dp_gate(env, monkeypatch):
    jl = ScanLandsOnHp(monkeypatch)
    rc, data, issues, _ = _run(env, "read", "0x20000000", "1", core="m55_hp")
    assert rc == 0, issues
    assert data["apPin"]["address"] == "0x00200000" and data["apPin"]["source"] == "core-name"
    [script] = _dp_then_attach(jl)
    assert "Addr=0x00200000" in script


@pytest.mark.parametrize("dpidr,code", [("0x0BE12477", "probe.dpidr-mismatch"),
                                        ("0xFFFFFFFF", "probe.dpidr-unread")])
@pytest.mark.parametrize("core,manifest_silicon", [
    ("m55_he", None), ("m55_hp", None), ("m55_hp", "alif:ensemble:e8")])
def test_a_core_name_or_hp_pin_never_connects_to_another_board(env, monkeypatch, dpidr, code,
                                                                core, manifest_silicon):
    """tan-cli#1642 review items 1/4: a core-name pin, and any HP pin (a powered-off HP at a
    pinned AP makes J-Link connect under reset), attach only after the DP-level SW-DP read
    shows the AEN's 0x4C013477."""
    root = None
    if manifest_silicon:
        _e8_sdk(env, monkeypatch, manifest_silicon)
        root = _manifest(env, slices=[(core, "{jlink_device: Cortex-M55}")])
    jl = FakeJlink(monkeypatch, dpidr=dpidr)
    for verb, args in (("read", ("0x20000000", "1")), ("identify", (None, None))):
        jl.scripts.clear()
        rc, data, issues, _ = _run(env, verb, *args, core=core, build_root=root,
                                   attach=verb == "identify")
        assert rc == 1 and codes(issues) == [code], (verb, issues)
        assert [s for s in jl.probe_scripts() if "connect" in s.split()] == []
        assert "read" not in data


def test_an_he_pin_from_an_e8_manifest_needs_no_dp_gate(env, monkeypatch):
    _e8_sdk(env, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _ = _run(env, "read", "0x20000000", "1", core="m55_he",
                             build_root=_manifest(env, slices=[("m55_he", "{}")]))
    assert rc == 0 and len(jl.probe_scripts()) == 1, issues


def test_a_core_name_pin_refusal_names_build_root(env, monkeypatch):
    FakeJlink(monkeypatch, ap="hp")  # a part whose AP map is not the E8's
    rc, data, issues, _ = _run(env, "read", "0x20000000", "1", core="m55_he")
    assert rc == 1 and codes(issues) == ["probe.core-mismatch"] and "read" not in data
    assert "--build-root" in issues[0].message and "no system manifest" in issues[0].message


def test_a_known_non_e8_part_keeps_the_scan_and_no_hint(env, monkeypatch):
    _e8_sdk(env, monkeypatch, "alif:ensemble:e4")
    jl = FakeJlink(monkeypatch, ap="hp")
    rc, data, issues, _ = _run(env, "read", "0x20000000", "1", core="m55_he",
                               build_root=_manifest(env))
    assert data["apPin"]["address"] is None and "CORESIGHT" not in jl.probe_scripts()[0]
    assert rc == 1 and "--build-root" not in issues[0].message
    assert "--sdk-root" not in issues[0].message


def test_ap_pin_rule():
    from tan.commands import flash_ram_port

    assert pp.ap_pin("m55_he", None, False) == (0x00300000, "core-name")
    assert pp.ap_pin("m55_hp", None, False) == (0x00200000, "core-name")
    assert pp.ap_pin("m55_he", "alif:ensemble:e8", True) == (0x00300000, "silicon")
    assert pp.ap_pin("m55_hp", "alif:ensemble:e8", True) == (0x00200000, "silicon")
    assert pp.ap_pin("m55_he", "alif:ensemble:e4", True) == (None, "scan")
    assert pp.ap_pin("m55_he", None, True) == (None, "part-unresolved")
    assert pp.ap_pin(None, None, False) == (None, None)
    assert pp.pin_hint("silicon") == "" and "--build-root" in pp.pin_hint("core-name")
    assert "--sdk-root" in pp.pin_hint("part-unresolved")
    # `tan flash --ram` shares the rule, and refuses a part without a pin (tan-cli#1753)
    assert flash_ram_port.he_ap_for(ram_run.E8_SILICON) == ram_run.HE_AP_ADDR
    assert flash_ram_port.he_ap_for(None) is None and flash_ram_port.he_ap_for("alif:ensemble:e4") is None


def test_needs_dp_gate():
    assert pp.needs_dp_gate("regs", "m55_he", "silicon")
    assert pp.needs_dp_gate("read", "m55_he", "core-name")
    assert pp.needs_dp_gate("read", "m55_hp", "silicon")
    assert not pp.needs_dp_gate("read", "m55_he", "silicon")
    assert not pp.needs_dp_gate("read", "m55_hp", "scan")
    assert not pp.needs_dp_gate("identify", None, None)
