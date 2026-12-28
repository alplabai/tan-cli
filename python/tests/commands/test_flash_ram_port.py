# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1753: `tan flash --ram` starts no J-Link without a proven access port of the M55-HE.

No hardware: `jlink_runner.spawn` is the stub J-Link of `test_flash_ram`, and the alp-sdk metadata is a
small tree with the values of the real one. The scripts are the real ones."""
from __future__ import annotations

import json
import os

import pytest
import yaml

from tan.commands import flash_cmd, flash_ram, flash_ram_port
from tan.core import ram_run
from tests.commands.test_flash_ram import (
    _REAL_LOAD_APERTURES, E8_BANKS, FakeJlink, _codes, _manifest, _run, _setup, make_bin, make_elf,
)
from tests.commands.test_model_device_live import invoke
from tests.conftest import sdk_root

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

SDK = sdk_root()
CODE = "flash.ram-port-unproven"
#: SKU -> (part, its J-Link flash device in alp-sdk)
OTHERS = {
    "E1M-AEN301": ("e3", "AE302F80F55D5_HE"), "E1M-AEN401": ("e4", None),
    "E1M-AEN501": ("e5", "AE512F80F55D5_HE"), "E1M-AEN601": ("e6", "AE612FA0E5597LS0_M55_HE"),
    "E1M-AEN701": ("e7", "AE722F80F55D5_HE")}
E8S = {sku: ("e8", "AE822FA0E5597LS0_M55_HE") for sku in ("E1M-AEN801", "E1M-AEN803")}
PIN = ["exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000",
       "exec CORESIGHT_SetIndexAHBAPToUse = 0"]


def _metadata(sdk, modules, schema=2):
    (sdk / "metadata" / "e1m_modules").mkdir(parents=True, exist_ok=True)
    socs = sdk / "metadata" / "socs" / "alif" / "ensemble"
    socs.mkdir(parents=True, exist_ok=True)
    for sku, (part, device) in modules.items():
        (sdk / "metadata" / "e1m_modules" / f"{sku}.yaml").write_text(
            f"schema_version: {schema}\nsku: {sku}\nsilicon: alif:ensemble:{part}\nsilicon_variant: X\n",
            encoding="utf-8")
        (socs / f"{part}.json").write_text(json.dumps({
            "cores": [{"id": "m55_he"}, {"id": "m55_hp"}],
            "variants": [{"order_code": "X", "sram_banks_kb": dict(E8_BANKS),
                          "debug": {"jlink_flash_device": device}}]}), encoding="utf-8")


def _board(tmp_path, monkeypatch, sku, *, silicon=None, modules=None, **kw):
    """A built project for `sku` and an alp-sdk that has `modules` (all of them by default)."""
    hw_info = f"hw_info: {{sku: '{sku}'" + (f", silicon: '{silicon}'}}" if silicon else "}")
    manifest = _manifest("{}").replace("zephyr_west_flash", "ram_run_only").replace(
        "hw_info: {sku: S, silicon: 'alif:ensemble:e8'}", hw_info)
    assert hw_info in manifest
    _setup(tmp_path, monkeypatch, manifest=manifest, **kw)
    monkeypatch.setattr(flash_ram, "_load_apertures", _REAL_LOAD_APERTURES)
    _metadata(tmp_path / "sdk", {**OTHERS, **E8S} if modules is None else modules)
    return FakeJlink(monkeypatch)


def _edit_manifest(tmp_path, old, new):
    path = tmp_path / "build" / "system-manifest.yaml"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def _refused(jl, result):
    rc, data, issues, _lines, _sdk = result
    assert jl.order == [], "J-Link was started"
    assert rc == 1 and _codes(issues) == [CODE] and issues[0].severity == "error"
    entry, = data["entries"]
    assert entry["status"] == "failed" and "ram" not in entry and "plan" not in entry
    assert entry["message"] == issues[0].message
    return issues[0].message


@pytest.mark.parametrize("sku", E8S)
@pytest.mark.parametrize("silicon", [None, "alif:ensemble:e8"])
def test_an_e8_runs_and_every_connect_has_the_port(tmp_path, monkeypatch, sku, silicon):
    jl = _board(tmp_path, monkeypatch, sku, silicon=silicon)
    rc, data, issues, *_ = _run(tmp_path, ram_console=True)
    assert rc == 0 and CODE not in _codes(issues), issues
    assert data["entries"][0]["ram"]["loaded"] is True
    sessions = {jl.kind(s): s.splitlines() for s in jl.scripts if jl.kind(s) != "list"}
    assert list(sessions) == ["preflight", "check", "halt", "load", "read"]
    assert "connect" not in sessions.pop("preflight")
    for kind, lines in sessions.items():
        at = lines.index("connect")
        assert lines[at - 2:at] == PIN and lines.count("connect") == 1, kind
        assert sum("CORESIGHT" in line for line in lines) == 2, kind


@pytest.mark.parametrize("kw", [{}, {"dry_run": True}, {"confirm_flag": False}, {"assume_he": True},
                                {"core": None}], ids=str)
@pytest.mark.parametrize("sku", OTHERS)
def test_every_other_module_is_refused_before_j_link(tmp_path, monkeypatch, sku, kw):
    monkeypatch.setenv("ALP_FLASH_FORCE", "0" if kw else "1")
    jl = _board(tmp_path, monkeypatch, sku)
    said = _refused(jl, _run(tmp_path, **kw))
    assert _cause(sku) in said


def _cause(sku):
    return (f"tan cannot RAM-run a program on the {sku} (alif:ensemble:{OTHERS[sku][0]}) yet: J-Link could "
            "stop or overwrite the other core. ")


WRITES = " This WRITES the flash memory and needs Alif's SETOOLS."
FOR_THE_FLASH = "Use `tan flash` without --ram with a program built for the flash memory." + WRITES
FOR_THE_RAM = ("Build the program again for the flash memory (if board.yaml has `diagnostics.link: itcm`, "
               "remove it) and use `tan flash`." + WRITES)
NO_WAY = "`tan flash` cannot write this part yet either. Check for a newer tan and alp-sdk."


@pytest.mark.parametrize("method", ["ram_run_only", "zephyr_west_flash"])
@pytest.mark.parametrize("sku", OTHERS)
def test_the_next_step_is_true_for_the_module(tmp_path, monkeypatch, sku, method):
    """`tan flash` refuses a part without a J-Link flash device and a program for the RAM."""
    jl = _board(tmp_path, monkeypatch, sku)
    if method != "ram_run_only":
        _edit_manifest(tmp_path, "ram_run_only", method)
    said = _refused(jl, _run(tmp_path))
    step = FOR_THE_RAM if method == "ram_run_only" else FOR_THE_FLASH
    assert said.endswith(": " + _cause(sku) + (step if OTHERS[sku][1] else NO_WAY))


@pytest.mark.parametrize("silicon, modules", [(None, None), ("e", {})], ids=["alp-sdk", "manifest"])
@pytest.mark.parametrize("sku", OTHERS)
def test_the_two_commands_do_not_send_the_user_to_each_other(tmp_path, monkeypatch, sku, silicon, modules):
    """A program for the RAM: `tan flash` said "RAM-run it", `--ram` said "use tan flash"."""
    silicon = silicon and f"alif:ensemble:{OTHERS[sku][0]}"
    jl = _board(tmp_path, monkeypatch, sku, silicon=silicon, modules=modules)
    if modules is not None and not OTHERS[sku][1]:
        _edit_manifest(tmp_path, "flash_args: {}", "flash_args: {jlink_flash_device: null}")
    with_ram = _refused(jl, _run(tmp_path))
    rc, _data, issues, *_ = _run(tmp_path, ram=False)
    assert rc == 2 and _codes(issues) == ["flash.ram-run-only-project"] and jl.order == []
    step = _cause(sku) + (FOR_THE_RAM if OTHERS[sku][1] else NO_WAY)
    assert issues[0].message.endswith(". " + step) and with_ram.endswith(": " + step)
    assert "--ram" not in issues[0].message


@pytest.mark.parametrize("sku", E8S)
def test_on_an_e8_the_program_for_the_ram_is_still_sent_to_ram(tmp_path, monkeypatch, sku):
    _board(tmp_path, monkeypatch, sku)
    said = _run(tmp_path, ram=False)[2][0].message
    assert "RAM-run m55_he with `tan flash --ram`; to flash only another slice" in said


def test_an_empty_flash_device_in_the_manifest_counts_too(tmp_path, monkeypatch):
    jl = _board(tmp_path, monkeypatch, "E1M-AEN401", silicon="alif:ensemble:e4", modules={})
    _edit_manifest(tmp_path, "flash_args: {}", "flash_args: {jlink_flash_device: null}")
    assert NO_WAY in _refused(jl, _run(tmp_path))


def test_the_part_of_the_manifest_is_enough_to_refuse(tmp_path, monkeypatch):
    jl = _board(tmp_path, monkeypatch, "E1M-AEN701", silicon="alif:ensemble:e7", modules={})
    assert _cause("E1M-AEN701") in _refused(jl, _run(tmp_path))


@pytest.mark.parametrize("kw", [{}, {"dry_run": True}], ids=str)
def test_an_unknown_part_is_refused_and_told_how_to_name_it(tmp_path, monkeypatch, kw):
    jl = _board(tmp_path, monkeypatch, "E1M-AEN803", modules={})
    said = _refused(jl, _run(tmp_path, **kw))
    assert "cannot tell which part the E1M-AEN803 has" in said and "--sdk-root <path>" in said
    assert str(tmp_path / "sdk" / "metadata") in said


def test_an_old_alp_sdk_is_named_as_the_cause(tmp_path, monkeypatch):
    jl = _board(tmp_path, monkeypatch, "E1M-AEN803", modules={})
    _metadata(tmp_path / "sdk", E8S, schema=1)
    said = _refused(jl, _run(tmp_path))
    assert "unsupported SoM preset schema_version 1" in said and said.endswith("-- update alp-sdk.")
    assert "--sdk-root" not in said and said.count("e1m_modules") == said.count(str(tmp_path)) == 1


def test_the_way_out_of_an_unknown_part_works(tmp_path, monkeypatch):
    """The same build with an alp-sdk that knows the module."""
    jl = _board(tmp_path, monkeypatch, "E1M-AEN803", modules={})
    _refused(jl, _run(tmp_path))
    _metadata(tmp_path / "sdk", E8S)
    assert _run(tmp_path)[0] == 0 and jl.scripts


@pytest.mark.parametrize("method, step", [
    ("ram_run_only", "Set `som.sku` in board.yaml and build again."),
    # `tan build --board` with a board target that no module of alp-sdk has
    ("none", "Build again with `tan build --board` and the board target that alp-sdk has for the module.")])
def test_a_build_that_names_no_module_is_refused(tmp_path, monkeypatch, method, step):
    jl = _board(tmp_path, monkeypatch, "")
    _edit_manifest(tmp_path, "ram_run_only", method)
    assert _refused(jl, _run(tmp_path)).endswith(
        ": tan cannot tell which module this program is for, so it does not RAM-run it. " + step)


def test_the_method_of_a_build_without_a_module_is_that_of_tan_flash():
    assert flash_ram_port._BOARD_BUILD_WITHOUT_MODULE == flash_cmd.NO_FLASH_METHOD


@pytest.mark.parametrize("sku, silicon", [
    ("E1M-AEN803", "alif:ensemble:e7"), ("E1M-AEN701", "alif:ensemble:e8")])
def test_two_sources_that_differ_prove_no_part(tmp_path, monkeypatch, sku, silicon):
    jl = _board(tmp_path, monkeypatch, sku, silicon=silicon)
    said = _refused(jl, _run(tmp_path))
    assert "but the alp-sdk metadata says" in said and "Rebuild, or pass --sdk-root" in said


def test_the_part_is_refused_before_the_image_is_read(tmp_path, monkeypatch):
    """Else the user would build the image again for a part that is refused all the same."""
    mram = 0x80010000
    jl = _board(tmp_path, monkeypatch, "E1M-AEN701", elf=make_elf(base=mram, entry=mram | 1),
                binary=make_bin(reset=mram | 1))
    _refused(jl, _run(tmp_path))
    (tmp_path / "build" / "zephyr.elf").unlink()
    _refused(jl, _run(tmp_path))


def test_a_core_that_never_runs_from_ram_is_named_first(tmp_path, monkeypatch):
    jl = _board(tmp_path, monkeypatch, "E1M-AEN701")
    _edit_manifest(tmp_path, "m55_he", "m55_hp")
    assert _codes(_run(tmp_path, core="m55_hp")[2]) == ["flash.ram-core-unsupported"]
    assert jl.scripts == []


def test_one_entry_in_the_table_gives_a_part_its_ram_run(tmp_path, monkeypatch):
    """The refusal asks for a proven port, not for the E8."""
    monkeypatch.setitem(ram_run.PROVEN_PORTS, "alif:ensemble:e6", {"m55_he": ram_run.HE_AP_ADDR})
    jl = _board(tmp_path, monkeypatch, "E1M-AEN601")
    rc, _data, issues, *_ = _run(tmp_path)
    assert rc == 0, issues
    connects = [s.splitlines() for s in jl.scripts if "\nconnect\n" in s]
    assert len(connects) == 3 and all(PIN[0] in lines for lines in connects)


def test_only_the_e8_is_proven_today():
    """Another part needs the evidence of a real module first."""
    assert ram_run.PROVEN_PORTS == {"alif:ensemble:e8": {"m55_he": 0x00300000, "m55_hp": 0x00200000}}
    assert flash_ram_port.he_ap_for(None) is None


@pytest.mark.parametrize("sku", OTHERS)
def test_a_model_run_on_the_device_is_refused_too(tmp_path, monkeypatch, sku):
    jl = _board(tmp_path, monkeypatch, sku)
    (tmp_path / "board.yaml").write_text(f"som: {{sku: {sku}}}\n", encoding="utf-8")
    code, doc = invoke("run", "--device", "--project", str(tmp_path), "--confirm",
                       "--sdk-root", str(tmp_path / "sdk"))
    assert jl.order == [], "J-Link was started"
    assert code == 1 and [i["code"] for i in doc["issues"]] == [CODE], doc


@pytest.mark.parametrize("skus", [("E1M-AEN803", "E1M-AEN701"), ("E1M-AEN701", "E1M-AEN803")], ids=str)
def test_model_ab_asks_for_both_modules_before_the_first_runs(tmp_path, monkeypatch, skus):
    for name, sku in zip("ab", skus):
        (tmp_path / name).mkdir()
        jl = _board(tmp_path / name, monkeypatch, sku)
        (tmp_path / name / "board.yaml").write_text(f"som: {{sku: {sku}}}\n", encoding="utf-8")
    code, doc = invoke("ab", "--device", "--confirm", "--project", str(tmp_path / "a"), "--against-project",
                       str(tmp_path / "b"), "--sdk-root", str(tmp_path / "a" / "sdk"))
    assert jl.order == [], "J-Link was started"
    assert code == 1 and [i["code"] for i in doc["issues"]] == [CODE], doc
    refused = tmp_path / "ab"[skus.index("E1M-AEN701")]
    assert doc["issues"][0]["message"].startswith(f"{refused.as_posix()}: tan cannot RAM-run")


@pytest.mark.skipif(SDK is None, reason="needs the metadata of an alp-sdk checkout")
def test_every_aen_module_of_the_real_metadata():
    seen = {}
    for path in sorted((SDK / "metadata" / "e1m_modules").glob("E1M-AEN*.yaml")):
        silicon = yaml.safe_load(path.read_text(encoding="utf-8"))["silicon"]
        ctx = type("Ctx", (), {"sdk_root": str(SDK), "sku": path.stem, "silicon": silicon})
        target = type("Target", (), {"flash_args": {}, "flash_method": "ram_run_only"})
        port, refusal = flash_ram_port.find(ctx, target)
        seen[path.stem] = port
        assert (port is None) == (refusal is not None)
        if refusal and path.stem in OTHERS:
            assert ("cannot write this part" in refusal) == (OTHERS[path.stem][1] is None), refusal
    assert {**dict.fromkeys(OTHERS), **dict.fromkeys(E8S, 0x00300000)}.items() <= seen.items()
    assert all(port is None for sku, port in seen.items() if sku not in E8S)
