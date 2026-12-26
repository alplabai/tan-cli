# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1756: `tan flash --raw` checks the chip ID that the SDK has for the SKU, also when the
project has none. The harness is that of `test_flash_raw.py`."""
from __future__ import annotations

import os

import pytest

from tan.commands import flash_cmd
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED
from tests.commands.test_flash_raw import (
    FakeJlink, _codes, _ram_only, _real_preflight, _run, _setup, _soc, _specs,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")

E8 = "0x4C013477"
DEBUG = {"jlink_flash_device": "PART", "expect_dpidr": E8}
UNARMED = "flash.dpidr-preflight-unarmed"


def _start(tmp_path, monkeypatch, args="{}", debug=DEBUG, chip=E8):
    paths = _ram_only(tmp_path, monkeypatch, debug, args)
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", _real_preflight)
    found = f"Found SW-DP with ID {chip}\n" + HALTED
    jl = FakeJlink(monkeypatch, halt_out=found + DONE, write_out=found + LOADED + DONE)
    jl.blobs = [p.read_bytes() for p in paths]
    return jl, _specs(paths)


@pytest.mark.parametrize("args", [
    "{}", "{jlink_device: Cortex-M55}",  # one key without the other was refused before
    "{expect_dpidr: '0x4C013477'}", "{expect_dpidr: 0x4C013477}", "{expect_dpidr: '0x4c013477'}",
    "{expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}",
])
def test_the_id_of_the_sdk_is_checked_before_the_write(tmp_path, monkeypatch, args):
    jl, specs = _start(tmp_path, monkeypatch, args)
    rc, data, issues, *_ = _run(tmp_path, specs)
    assert rc == 0, issues
    assert data["entries"][0]["jlink"]["idCheck"]["dpidr"] == E8
    assert UNARMED not in _codes(issues)
    assert "SWDSelect" in jl.scripts[0] or "SWDSelect" in jl.scripts[1]  # behind the probe list


def test_another_chip_is_never_written(tmp_path, monkeypatch):
    jl, specs = _start(tmp_path, monkeypatch, chip="0x0BE12477")
    rc, data, *_ = _run(tmp_path, specs)
    text = data["entries"][0]["message"]
    assert rc == 1 and "0x0BE12477" in text and E8 in text
    assert jl.halt_checks == [] and not any("loadbin" in s for s in jl.scripts)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_project_with_another_id_is_refused_before_j_link_starts(tmp_path, monkeypatch, dry_run):
    jl, specs = _start(
        tmp_path, monkeypatch, "{expect_dpidr: '0x0BE12477', jlink_device: Cortex-M55}")
    rc, data, issues, *_ = _run(tmp_path, specs, dry_run=dry_run)
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and jl.scripts == []
    assert data["entries"][0]["message"] == (
        "mram_raw[m55_he]: flash_args.expect_dpidr is 0x0BE12477, but this project is for S, whose "
        "chip has the ID 0x4C013477 in the SDK. Remove the key, or use the project of the right "
        "module.")


@pytest.mark.parametrize("args", ["{expect_dpidr: null}", "{expect_dpidr: '0x4C01'}",
                                  "{expect_dpidr: TBD}"])
def test_an_id_that_cannot_be_used_is_still_refused(tmp_path, monkeypatch, args):
    jl, specs = _start(tmp_path, monkeypatch, args)
    rc, _d, issues, *_ = _run(tmp_path, specs)
    assert rc == 1 and _codes(issues) == ["flash.raw-invalid"] and jl.scripts == []


@pytest.mark.parametrize("known", [None, "", "TBD", 0x4C013477, "4C013477"])
def test_without_a_readable_id_the_write_says_that_it_was_not_checked(
    tmp_path, monkeypatch, known,
):
    _jl, specs = _start(tmp_path, monkeypatch, debug={**DEBUG, "expect_dpidr": known})
    rc, data, issues, *_ = _run(tmp_path, specs)
    (said,) = [i.message for i in issues if i.code == UNARMED]
    assert rc == 0 and "idCheck" not in data["entries"][0]["jlink"]
    assert "did not run" in said
    assert "flash_args.expect_dpidr AND flash_args.jlink_device" in said  # `--raw` needs both


def test_the_switch_for_an_id_check_is_satisfied_by_the_sdk(tmp_path, monkeypatch):
    _jl, specs = _start(tmp_path, monkeypatch)
    monkeypatch.setenv("ALP_FLASH_REQUIRE_DPIDR", "1")
    assert _run(tmp_path, specs)[0] == 0


def test_a_project_that_is_linked_for_mram_is_checked_too(tmp_path, monkeypatch):
    _blobs, paths = _setup(tmp_path, monkeypatch)
    _soc(tmp_path, monkeypatch, [{"order_code": "ORDER", "mram_mb": 5.5, "debug": DEBUG}])
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", _real_preflight)
    jl = FakeJlink(monkeypatch, write_out="Found SW-DP with ID 0x0BE12477\n" + DONE)
    assert _run(tmp_path, _specs(paths))[0] == 1
    assert not any("loadbin" in s for s in jl.scripts)
