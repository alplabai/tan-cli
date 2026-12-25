# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash --ram` without `--core`, and `--ram` and `--raw` beside a helper MCU. No
hardware: `FakeJlink` answers."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_stopped, jlink_runner
from tan.core import link_refusal, one_slice
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_ram import FakeJlink, _codes, _manifest, _run, _setup, make_elf

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

HELPER = "helper_mcus:\n- {name: cc3501e_otp, chip: cc3501e, flash_policy: recovery_only}\n"


def _slice(core, status="ok", app="mine", os_name="zephyr"):
    return (f"- {{core_id: {core}, os: {os_name}, app: {app}, output_artefact: zephyr.elf,\n"
            f"   status: {status}, "
            "flash_method: zephyr_west_flash, flash_args: {jlink_flash_device: PART}}\n")


def _project(tmp_path, monkeypatch, *slices, he="ram-a", helper=True):
    text = _manifest(extra_slices="".join(slices)).replace("os: zephyr,", f"os: zephyr, app: {he},", 1)
    _setup(tmp_path, monkeypatch, manifest=text.replace("helper_mcus: []\n", HELPER) if helper else text)
    return FakeJlink(monkeypatch)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("hp", ["ok", "failed", "skipped"])
def test_without_core_the_program_of_the_he_runs(tmp_path, monkeypatch, capsys, hp, dry_run):
    jl = _project(tmp_path, monkeypatch, _slice("m55_hp", hp, one_slice.STOCK_PROGRAM))
    rc, data, issues, lines, _s = _run(tmp_path, core=None, dry_run=dry_run)
    said = capsys.readouterr().err.splitlines()
    assert rc == 0, (issues, lines)
    assert [e["id"] for e in data["entries"]] == ["m55_he"] and bool(jl.scripts) != dry_run
    named = data["ramSlice"]
    assert (named["core"], named["app"], named["stockProgram"]) == ("m55_he", "ram-a", False)
    assert named["artefact"].endswith("zephyr.elf") and named["leftAlone"] == ["m55_hp", "cc3501e_otp"]
    (line,) = [text for text in (*said, *lines) if "--ram takes" in text]  # not twice
    assert line in said and "m55_he" in line and "ram-a" in line and "Left alone: m55_hp, cc3501e_otp." in line
    # The same as with `--core`, but for that line and its field.
    with_core = _run(tmp_path, dry_run=dry_run)
    assert with_core[0] == 0 and "ramSlice" not in with_core[1] and _codes(with_core[2]) == _codes(issues)


def test_the_program_is_named_before_the_first_jlink_start(tmp_path, monkeypatch):
    jl, seen = _project(tmp_path, monkeypatch), []
    spawn = jlink_runner.spawn
    monkeypatch.setattr(flash_stopped, "say", seen.append)
    monkeypatch.setattr(
        jlink_runner, "spawn", lambda *a, **k: (seen.append("J-Link"), spawn(*a, **k))[1])
    assert _run(tmp_path, core=None)[0] == 0
    assert "--ram takes m55_he" in seen[0] and set(seen[1:]) == {"J-Link"} and "load" in jl.order


def test_a_build_that_does_not_name_the_app_is_said(tmp_path, monkeypatch, capsys):
    _project(tmp_path, monkeypatch, he="null")
    assert _run(tmp_path, core=None)[0] == 0
    said = capsys.readouterr().err
    assert "tan cannot tell whose program it is" in said and "zephyr.elf" in said


def test_without_core_a_run_still_needs_confirm(tmp_path, monkeypatch):
    jl = _project(tmp_path, monkeypatch)
    rc, _d, issues, _l, _s = _run(tmp_path, core=None, confirm_flag=False)
    assert rc == 1 and "flash.confirm-required" in _codes(issues) and "load" not in jl.order


@pytest.mark.parametrize("he, own, refused", [
    (one_slice.STOCK_PROGRAM, "mine", True),
    (one_slice.STOCK_PROGRAM, one_slice.STOCK_PROGRAM, False),  # nobody else has a program either
    ("mine", "mine", False),
])
def test_the_stock_program_does_not_stand_for_the_users_own(tmp_path, monkeypatch, he, own, refused):
    jl = _project(tmp_path, monkeypatch, _slice("m55_hp", app=own), he=he)
    rc, data, issues, _l, _s = _run(tmp_path, core=None)
    if not refused:
        assert rc == 0 and data["ramSlice"]["stockProgram"] == (he == one_slice.STOCK_PROGRAM)
        return
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert "m55_he" in issues[0].message and "m55_hp" in issues[0].message
    assert _run(tmp_path, core="m55_he")[0] == 0  # the user can still say so


@pytest.mark.parametrize("slices, code, named", [
    ([_slice("M55_HE")], "flash.ram-failed", "2 slice(s) matched: m55_he, M55_HE."),
    ([_slice("m55_hp")], "flash.ram-core-unsupported", "m55_hp"),
    ([_slice("m55_hp"), _slice("a32_0")], "flash.ram-failed",
     "The build has no program for the M55 HE core, the only one that tan can RAM-run "
     "(it has: m55_hp, a32_0)."),
])
def test_no_guess_without_exactly_one_slice(tmp_path, monkeypatch, slices, code, named):
    jl = _project(tmp_path, monkeypatch, *slices)
    if len(slices) > 1 or "M55_HE" not in slices[0]:
        path = tmp_path / "build" / "system-manifest.yaml"
        path.write_text(re.sub(r"- \{core_id: m55_he.*?\}\}\n", "", path.read_text(), flags=re.S))
    rc, _d, issues, _l, _s = _run(tmp_path, core=None)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == [code]
    assert named in issues[0].message


@pytest.mark.parametrize("core", [None, "m55_he"])
@pytest.mark.parametrize("status", ["failed", "skipped", "pending"])
def test_a_program_that_was_not_built_is_named(tmp_path, monkeypatch, core, status):
    jl = _project(tmp_path, monkeypatch, _slice("m55_hp"))
    path = tmp_path / "build" / "system-manifest.yaml"
    path.write_text(path.read_text().replace("status: ok", f"status: {status}", 1))
    rc, _d, issues, _l, _s = _run(tmp_path, core=core)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert issues[0].message.startswith(f"m55_he has the build status '{status}'")
    # The same build here skips it again, and the planner's text says that.
    assert ("Build it first" in issues[0].message) == (status != "skipped")
    assert ("will skip it again" in issues[0].message) == (status == "skipped")
    assert "pick it" not in issues[0].message


@pytest.mark.parametrize("core", [None, "m55_he"])
def test_a_core_that_the_boot_order_does_not_name_is_said(tmp_path, monkeypatch, core):
    jl = _project(tmp_path, monkeypatch, _slice("m55_hp"))
    path = tmp_path / "build" / "system-manifest.yaml"
    path.write_text(path.read_text().replace("boot_order: []", "boot_order: [{core: m55_hp}]"))
    rc, _d, issues, _l, _s = _run(tmp_path, core=core)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert issues[0].message.startswith("The `boot_order` of this build does not name m55_he")
    assert "metadata/e1m_modules/S.yaml" in issues[0].message and "pick it" not in issues[0].message


@pytest.mark.parametrize("core, change, said", [
    ("m55_he", ("os: zephyr, app: ram-a, output_artefact: zephyr.elf, status: ok",
                'os: "off", status: pending'), "m55_he is switched off in board.yaml"),
    ("M55_HE", ("", ""), "The build has no program for M55_HE (it has: m55_he)."),
])
def test_a_core_without_a_program_is_named(tmp_path, monkeypatch, core, change, said):
    jl = _project(tmp_path, monkeypatch)
    path = tmp_path / "build" / "system-manifest.yaml"
    path.write_text(path.read_text().replace(*change, 1))
    rc, _d, issues, _l, _s = _run(tmp_path, core=core)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert issues[0].message.startswith(said) and "build it first" in issues[0].message


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("hp", [
    _slice("m55_hp"), _slice("m55_hp", "failed"), _slice("m55_hp", "skipped"),
    '- {core_id: m55_hp, os: "off", status: pending}\n', ""], ids=["ok", "failed", "skipped", "off", "none"])
def test_a_core_that_cannot_do_it_is_not_sent_to_a_build(tmp_path, monkeypatch, hp, dry_run):
    jl = _project(tmp_path, monkeypatch, hp)
    rc, _d, issues, _l, _s = _run(tmp_path, core="m55_hp", dry_run=dry_run)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-core-unsupported"]
    assert "supports only the M55 HE core" in issues[0].message and "uild it" not in issues[0].message


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("core", [None, "m55_hp"])
def test_the_core_is_checked_before_the_image(tmp_path, monkeypatch, core, dry_run):
    """A program for the HP, linked for the flash: no rebuild for the ITCM can help."""
    _setup(tmp_path, monkeypatch, elf=make_elf(base=0x80010000, entry=0x80010101),
           manifest=_manifest().replace("m55_he", "m55_hp"))
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _l, _s = _run(tmp_path, core=core, dry_run=dry_run)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-core-unsupported"]
    assert "ebuild" not in issues[0].message


def test_only_a_core_that_can_do_it_is_sent_to_a_ram_run():
    ram = link_refusal.RAM_RUN_ONLY_METHOD
    he = link_refusal.ram_run_only_project_refusal([("m55_he", ram), ("m55_hp", "x")], None, None)
    hp = link_refusal.ram_run_only_project_refusal([("m55_he", "x"), ("m55_hp", ram)], None, None)
    assert "RAM-run m55_he with `tan flash --ram`;" in he
    assert "tan flash --ram" not in hp and "cannot run the program of m55_hp from RAM" in hp
    assert "`cores.m55_he`" in hp


def test_the_names_of_the_stock_programs_are_those_of_the_planner():
    text = (Path(flash_cmd.__file__).parents[1] / "planner" / "orchestrator.py").read_text(encoding="utf-8")
    assert f'STOCK_SHIM_APP = "{one_slice.STOCK_PROGRAM}"' in text
    assert f'STOCK_IMAGE_APP = "{one_slice.STOCK_IMAGE}"' in text


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_raw_write_without_core_leaves_a_helper_mcu_alone(tmp_path, monkeypatch, dry_run):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    path = tmp_path / "build" / "system-manifest.yaml"
    path.write_text(path.read_text().replace("helper_mcus: []\n", HELPER))
    raw.FakeJlink(monkeypatch)
    rc, data, issues, lines, _s = flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None, core=None,
        helper=None, dry_run=dry_run, skip_missing_tools=False, capture=True, cwd=str(tmp_path),
        raw=tuple(raw._specs(paths)), confirm_flag=True, probe_usb_path=raw.USB,
        enumerate_probes=lambda: [raw.JLinkProbe(raw.USB, raw.SERIAL)])
    assert rc == 0, (issues, lines)
    assert [(e["id"], e["status"]) for e in data["entries"]] == [("m55_he", "ok")]
