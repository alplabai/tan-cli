# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: `tan flash` writes MRAM without `--confirm`, and what still needs it. The J-Link is
always a simulated one."""
from __future__ import annotations

import pytest

from tan.commands import flash_cmd, run_cmd
from tan.core import flow_d_confirm
from tan.core.flash_plan import FlashPlanError, check_co_slice_args
from tan.core.run import RunAction
from tests.commands.test_flash_boot_list import (
    FULL, NEW_HP, NOW, REGION, THEN, _board, _decision, _kinds, _run, package,
)
from tests.commands.test_flash_boot_question import HE_LOST, NO_ANSWER, _bytes
from tests.commands.test_flash_command import _flow_d_run
from tests.commands.test_flash_sector_guard import JLink, _codes, _issue, _message, _records
from tests.commands.test_flash_write_guard import ARMED, DONE, _O
from tests.commands.test_flash_write_guard import _kinds as _session_kinds
from tests.commands.test_flash_write_guard import _sessions
from tests.commands.test_run_command import _stub_build

ID = 'expect_dpidr: "0x4C013477", jlink_device: Cortex-M55'
NEEDED = "flash.confirm-required"
NOTHING = "flash.nothing-flashed"
WRONG = _O(success=True, stdout="Found SW-DP with ID 0x0BE12477\n" + DONE, returncode=0)


@pytest.fixture(autouse=True)
def _no_force(monkeypatch):
    monkeypatch.delenv("ALP_FLASH_FORCE", raising=False)


def _args(*more, then=THEN):
    size = len(package(*then)[0])
    keys = ("jlink_flash_device: PART_PROFILE", f'slot0_load_address: "0x{NEW_HP.address:x}"',
            "atoc: pkg.bin", f'atoc_address: "0x{REGION.end - size:x}"', *more)
    return f"{{{', '.join(keys)}}}"


def _flash(tmp_path, monkeypatch, *more, then=THEN, options=None, **kw):
    fake = JLink(monkeypatch, board=_board(*NOW))
    before = _bytes(fake.board)
    out = _run(tmp_path, monkeypatch, then, flash_args=_args(*more, then=then),
               probe_kwargs=options or {}, **kw)
    return fake, out, _bytes(fake.board) == before


# ── the normal case ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("key, options, force", [
    ((), {}, None), (("confirm: true",), {}, None), ((), {"confirm_flag": True}, None), ((), {}, "1"),
], ids=["no flag", "manifest", "--confirm", "ALP_FLASH_FORCE"])
def test_a_flash_writes_and_asks_nothing(tmp_path, monkeypatch, key, options, force):
    if force:
        monkeypatch.setenv("ALP_FLASH_FORCE", force)
    fake, out, same = _flash(tmp_path, monkeypatch, ID, *key, options=options)
    assert out[0] == 0 and _kinds(fake) == FULL and not same
    assert _codes(out) == [] and _decision(out)["question"] is None  # and no warning for the flags


@pytest.mark.parametrize("options, force", [({}, None), ({"confirm_flag": True}, None), ({}, "1")])
def test_a_lost_program_still_stops_the_run(tmp_path, monkeypatch, options, force):
    if force:
        monkeypatch.setenv("ALP_FLASH_FORCE", force)
    fake, out, same = _flash(tmp_path, monkeypatch, ID, then=HE_LOST, options=options)
    assert out[0] == 1 and _kinds(fake) == ["read"] and same and _records() == []
    assert _codes(out) == [NO_ANSWER]


def test_the_chip_is_checked_before_the_write(tmp_path, monkeypatch):
    armed = ARMED.replace("confirm: true, ", "")
    seen, out = _sessions(tmp_path, monkeypatch, id_check=WRONG, flash_args=armed, real_preflight=True)
    assert out[0] == 1 and _session_kinds(seen) == ["id"]
    (tmp_path / "good").mkdir()
    seen, out = _sessions(tmp_path / "good", monkeypatch, flash_args=armed, real_preflight=True)
    assert out[0] == 0 and _session_kinds(seen)[:3] == ["id", "halt", "write"]


def test_a_dry_run_starts_nothing(tmp_path, monkeypatch):
    fake, out, same = _flash(tmp_path, monkeypatch, ID, dry_run=True)
    assert out[0] == 0 and fake.scripts == [] and same and _codes(out) == []
    assert out[1]["entries"][0]["plan"]["writes"]


# ── what is still only a preview ────────────────────────────────────────────


@pytest.mark.parametrize("keys, why", [
    ((ID, "confirm: false"), "flash_args.confirm is false"),
    ((ID, "confirm:"), "flash_args.confirm is false"),
    ((), "the project has no flash_args.expect_dpidr"),
    (("atoc_unqueryable: true",), "the project has no flash_args.expect_dpidr"),
], ids=["false", "empty", "no chip ID", "no chip ID, answered"])
def test_a_preview_starts_nothing_and_fails(tmp_path, monkeypatch, keys, why):
    fake, out, same = _flash(tmp_path, monkeypatch, *keys)
    assert out[0] == 1 and fake.scripts == [] and same
    assert out[1]["entries"][0]["status"] == "planned" and _codes(out) == [NEEDED, NOTHING]
    assert _issue(out, NEEDED).severity == "warning"
    assert f"NOT written: {why}" in _message(out) and "`--confirm` on the command line" in _message(out)


@pytest.mark.parametrize("keys", [(ID, "confirm: false"), ()], ids=["false", "no chip ID"])
def test_confirm_writes_in_both_cases_as_before(tmp_path, monkeypatch, keys):
    fake, out, same = _flash(tmp_path, monkeypatch, *keys, options={"confirm_flag": True})
    assert out[0] == 0 and _kinds(fake) == FULL and not same


@pytest.mark.parametrize("said", ['"false"', "0", "no-thanks"])
def test_a_confirm_that_is_no_boolean_writes_nothing(tmp_path, monkeypatch, said):
    fake, out, same = _flash(tmp_path, monkeypatch, ID, f"confirm: {said}")
    assert out[0] == 1 and fake.scripts == [] and same
    assert out[1]["entries"][0]["status"] == "failed"


# ── a chip that was not measured ────────────────────────────────────────────


@pytest.mark.parametrize("keys, code", [((ID,), NO_ANSWER), ((), NEEDED)], ids=["chip ID", "no chip ID"])
def test_another_chip_is_never_written_without_an_option(tmp_path, monkeypatch, keys, code):
    seen, out = _sessions(
        tmp_path, monkeypatch, flash_args=_args(*keys).replace("pkg.bin", "atoc.bin"),
        silicon="alif:ensemble:e7", real_preflight=True)
    assert out[0] == 1 and seen == [] and code in _codes(out)
    assert "--atoc-unqueryable" in _message(out)


# ── several slices ──────────────────────────────────────────────────────────

BOARD = {"expect_dpidr": "0x4C013477"}


@pytest.mark.parametrize("lead, other, fine", [
    ({}, {"confirm": False}, False), ({"confirm": False}, {}, False), ({}, {"confirm": None}, False),
    ({}, {"confirm": True}, True), ({}, {}, True), ({"confirm": False}, {"confirm": False}, True)])
def test_a_slice_that_says_no_is_not_written_with_another_one(lead, other, fine):
    """Both go into one write, and only the first one's keys count."""
    def check():
        check_co_slice_args("a", {**BOARD, **lead}, "b", {**BOARD, **other})

    if fine:
        return check()
    with pytest.raises(FlashPlanError, match="flash_args.confirm differs"):
        check()


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_project_with_an_entry_that_needs_confirm_says_so(tmp_path, monkeypatch, dry_run):
    parse = flash_cmd.parse_system_manifest
    monkeypatch.setattr(flash_cmd, "parse_system_manifest", lambda text: parse(text.replace(
        "helper_mcus: []", "- {core_id: a32_cluster, os: yocto, output_artefact: a.bin, status: ok, "
        "flash_method: xspi_flashwriter, flash_args: {flash_partition: mtd1, port: COM3}}\n"
        "helper_mcus: []")))
    armed = ARMED.replace("confirm: true, ", "")
    out = _flow_d_run(tmp_path, monkeypatch, flash_args=armed, dry_run=dry_run)
    status = {e["id"]: e["status"] for e in out[1]["entries"]}
    if dry_run:
        assert out[0] == 0 and status == {"a32_cluster": "ok", "m55_hp": "ok"}
        return
    assert out[0] == 1 and status == {"a32_cluster": "planned", "m55_hp": "ok"}
    codes = _codes(out)
    assert NEEDED in codes and NOTHING not in codes
    assert out[3][-1] == (
        "flash: tan did not write a32_cluster, because it needs `--confirm`. Run the same command "
        "again with `--confirm` to write every entry.")


def test_the_last_line_for_two_entries():
    assert flow_d_confirm.not_all_written(["a", "b"]).startswith(
        "flash: tan did not write a, b, because they need `--confirm`.")


# ── tan run --flash ─────────────────────────────────────────────────────────


def test_tan_run_flash_writes_without_another_option(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    # Lays down the project; the dry run starts nothing.
    _run(tmp_path, monkeypatch, THEN, flash_args=_args(ID), dry_run=True)
    monkeypatch.setattr(run_cmd, "_build", _stub_build)
    monkeypatch.setattr(run_cmd, "decide_run_action", lambda *a, **k: RunAction.FLASH)
    out = run_cmd._run(
        build_root=str(tmp_path), sdk_root=str(tmp_path / "sdk"), sdk_root_for_stamp=None,
        board_yaml=None, flash=True, core=None, json_mode=True)
    assert out[0] == 0 and _kinds(fake) == FULL
