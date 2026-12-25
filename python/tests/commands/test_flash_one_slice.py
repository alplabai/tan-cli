# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash --ram` without `--core`, and `--ram` and `--raw` beside a helper MCU. No
hardware: `FakeJlink` answers."""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tan.core import one_slice
from tests.commands import test_flash_raw as raw
from tests.commands.test_flash_ram import FakeJlink, _codes, _manifest, _run, _setup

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
def test_without_core_the_program_of_the_he_runs(tmp_path, monkeypatch, hp, dry_run):
    jl = _project(tmp_path, monkeypatch, _slice("m55_hp", hp, one_slice.STOCK_PROGRAM))
    rc, data, issues, lines, _s = _run(tmp_path, core=None, dry_run=dry_run)
    assert rc == 0, (issues, lines)
    assert [e["id"] for e in data["entries"]] == ["m55_he"] and bool(jl.scripts) != dry_run
    named = data["ramSlice"]
    assert (named["core"], named["app"], named["stockProgram"]) == ("m55_he", "ram-a", False)
    assert named["artefact"].endswith("zephyr.elf") and named["leftAlone"] == ["m55_hp", "cc3501e_otp"]
    (line,) = [text for text in lines if "--ram takes" in text]
    assert "m55_he" in line and "ram-a" in line and "Left alone: m55_hp, cc3501e_otp." in line
    # The same as with `--core`, but for that line and its field.
    with_core = _run(tmp_path, dry_run=dry_run)
    assert with_core[0] == 0 and "ramSlice" not in with_core[1] and _codes(with_core[2]) == _codes(issues)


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
    ([_slice("m55_hp"), _slice("a32_0")], "flash.ram-failed", "2 slice(s) matched: a32_0, m55_hp."),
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
def test_a_program_that_was_not_built_is_named(tmp_path, monkeypatch, core):
    jl = _project(tmp_path, monkeypatch)
    path = tmp_path / "build" / "system-manifest.yaml"
    path.write_text(path.read_text().replace("status: ok", "status: failed"))
    rc, _d, issues, _l, _s = _run(tmp_path, core=core)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert "'m55_he' build status is 'failed'" in issues[0].message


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
