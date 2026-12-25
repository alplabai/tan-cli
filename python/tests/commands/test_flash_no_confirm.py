# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: `tan flash` writes MRAM without `--confirm`, and what still needs it. The J-Link is
always a simulated one."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd, run_cmd
from tan.commands.build.manifest import write_post_build_manifest
from tan.commands.flash_boot_question import known_ids
from tan.core import flow_d_confirm
from tan.core.flash_plan import (
    FLOW_D_METHOD, FlashPlanError, FlashTarget, check_co_slice_args, merge_flow_d_targets,
)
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
    (("confirm: false", "atoc_unqueryable: true"), "flash_args.confirm is false"),
], ids=["false", "empty", "answered"])
def test_a_preview_starts_nothing_and_fails(tmp_path, monkeypatch, keys, why):
    fake, out, same = _flash(tmp_path, monkeypatch, *keys)
    assert out[0] == 1 and fake.scripts == [] and same
    assert out[1]["entries"][0]["status"] == "planned" and _codes(out) == [NEEDED, NOTHING]
    assert _issue(out, NEEDED).severity == "warning"
    assert f"NOT written: {why}" in _message(out) and "`--confirm` on the command line" in _message(out)


@pytest.mark.parametrize("options, force", [({"confirm_flag": True}, None), ({}, "1")])
def test_the_command_line_is_the_later_word(tmp_path, monkeypatch, options, force):
    if force:
        monkeypatch.setenv("ALP_FLASH_FORCE", force)
    fake, out, same = _flash(tmp_path, monkeypatch, ID, "confirm: false", options=options)
    assert out[0] == 0 and _kinds(fake) == FULL and not same


@pytest.mark.parametrize("said", ['"false"', "0", "no-thanks"])
def test_a_confirm_that_is_no_boolean_writes_nothing(tmp_path, monkeypatch, said):
    fake, out, same = _flash(tmp_path, monkeypatch, ID, f"confirm: {said}")
    assert out[0] == 1 and fake.scripts == [] and same
    assert out[1]["entries"][0]["status"] == "failed"


def test_a_build_drops_the_no_of_the_project(tmp_path, monkeypatch):
    """On purpose: `confirm: false` is only in the manifest, and every build writes that file new.
    The docs say so. Only `--dry-run` is a preview that stays one."""
    import tan.planner_root as planner_root

    _fake, out, _same = _flash(tmp_path, monkeypatch, ID, "confirm: false")
    assert out[0] == 1 and out[1]["entries"][0]["status"] == "planned"
    manifest = tmp_path / "build" / "system-manifest.yaml"
    planned = manifest.read_text(encoding="utf-8").replace(", confirm: false", "")
    monkeypatch.setattr(planner_root, "emit", lambda *_a, **_k: planned)
    done = write_post_build_manifest(
        sdk_root=str(tmp_path / "sdk"), board_yaml=str(tmp_path / "board.yaml"), base=str(tmp_path),
        plan_build_root="build", results=[])
    assert done.write_failed_reason is None and "confirm" not in manifest.read_text(encoding="utf-8")


# ── the chip ID of an Ensemble E8 ───────────────────────────────────────────


@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("keys", [(), ("jlink_device: Cortex-M55",), ('expect_dpidr: "0x4c013477"',),
                                  ("expect_dpidr: 0x4C013477",)],
                         ids=["no key", "no ID", "no device", "a number"])
def test_the_known_id_is_checked_when_the_project_has_none(tmp_path, monkeypatch, keys, confirm):
    def flash(folder, **kw):
        folder.mkdir()
        return _sessions(folder, monkeypatch, real_preflight=True,
                         flash_args=_args(*keys).replace("pkg.bin", "atoc.bin"),
                         atoc_unqueryable=True, probe_kwargs={"confirm_flag": confirm}, **kw)

    seen, out = flash(tmp_path / "wrong", id_check=WRONG)
    assert out[0] == 1 and _session_kinds(seen) == ["id"]
    assert "the connected chip reports the ID 0x0BE12477, but this build is for 0x4C013477" in _message(out)
    seen, out = flash(tmp_path / "good")
    assert out[0] == 0 and _session_kinds(seen)[:3] == ["id", "halt", "write"]
    assert "flash.dpidr-preflight-unarmed" not in [i.code for i in out[2]]


@pytest.mark.parametrize("options", [{}, {"confirm_flag": True}])
def test_another_id_in_the_project_is_refused_before_jlink_starts(tmp_path, monkeypatch, options):
    fake, out, same = _flash(tmp_path, monkeypatch, ID.replace("4C013477", "0BE12477"), options=options)
    assert out[0] == 1 and fake.scripts == [] and same and _codes(out) == ["flash.entry-failed"]
    assert _message(out).endswith(
        "flash_args.expect_dpidr is 0x0BE12477, but this project is for an Ensemble E8, which has the "
        "ID 0x4C013477. Remove the key, or build the project for the right module.")


@pytest.mark.parametrize("in_sdk", [True, False])
def test_a_manifest_without_the_chip(tmp_path, monkeypatch, in_sdk):
    """The SDK metadata names it. When nothing does, tan treats it as a chip that it does not know."""
    fake, out, same = _flash(tmp_path, monkeypatch, silicon="", metadata=in_sdk)
    if in_sdk:
        assert out[0] == 0 and _kinds(fake) == FULL and not same
        assert "flash.dpidr-preflight-unarmed" not in [i.code for i in out[2]]
    else:
        assert out[0] == 1 and fake.scripts == [] and same and NEEDED in _codes(out)


def test_the_key_in_the_project_answers_the_question_in_advance(tmp_path, monkeypatch):
    fake, out, same = _flash(tmp_path, monkeypatch, ID, "atoc_unqueryable: true", then=HE_LOST)
    assert out[0] == 0 and _kinds(fake) == FULL and not same
    assert _codes(out) == ["flash.programs-delisted"]
    assert "no longer starts m55_he" in _issue(out, "flash.programs-delisted").message


# ── a chip that was not measured ────────────────────────────────────────────


def test_another_chip_with_its_id_and_the_flag_is_written(tmp_path, monkeypatch):
    """The flag is about the list, and the ID is checked. So `--confirm` adds nothing."""
    def flash(folder, **kw):
        folder.mkdir()
        return _sessions(folder, monkeypatch, flash_args=_args(ID).replace("pkg.bin", "atoc.bin"),
                         silicon="alif:ensemble:e7", atoc_unqueryable=True, real_preflight=True, **kw)

    seen, out = flash(tmp_path / "good")
    assert out[0] == 0 and _session_kinds(seen)[0] == "id" and "write" in _session_kinds(seen)
    seen, out = flash(tmp_path / "wrong", id_check=WRONG)
    assert out[0] == 1 and _session_kinds(seen) == ["id"]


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
    with pytest.raises(FlashPlanError, match="flash_args.confirm differs") as said:
        check()
    # What the project says, not what tan makes of it.
    assert "not set" in str(said.value) and "True" not in str(said.value)


@pytest.mark.parametrize("keys", [
    {}, {"jlink_device": "Cortex-M55"}, {"expect_dpidr": "0x4c013477", "jlink_device": "Cortex-M55"},
    {"expect_dpidr": 0x4C013477}])
def test_slices_with_and_without_the_id_stay_in_one_write(tmp_path, keys):
    """Two writes would mean two boot lists, and the second one replaces the first."""
    def one(name, **more):
        return FlashTarget("slice", name, FLOW_D_METHOD, {
            "jlink_flash_device": "PART", "slot0_load_address": "0x80010000", **more},
            output_artefact=f"{name}.bin")

    both = (one("a", expect_dpidr="0x4C013477", jlink_device="Cortex-M55"), one("b", **keys))
    chip = SimpleNamespace(silicon="alif:ensemble:e8", sku="S")
    (lead,) = merge_flow_d_targets(known_ids(both, chip, str(tmp_path)))
    assert lead.id == "a" and [c.id for c in lead.co_slices] == ["b"]
    chip.silicon = "alif:ensemble:e7"
    assert known_ids(both, chip, str(tmp_path)) == both


def _with_a_planned_entry(monkeypatch):
    parse = flash_cmd.parse_system_manifest
    monkeypatch.setattr(flash_cmd, "parse_system_manifest", lambda text: parse(text.replace(
        "slices:\n", "slices:\n- {core_id: a32_cluster, os: yocto, output_artefact: a.bin, status: ok, "
        "flash_method: xspi_flashwriter, flash_args: {flash_partition: mtd1, port: COM3}}\n")))


def test_a_failed_write_after_a_planned_entry_can_have_reached_the_board(tmp_path, monkeypatch):
    _with_a_planned_entry(monkeypatch)
    broken = _O(success=False, stdout="Error while programming flash.\n", returncode=1)
    seen, out = _sessions(tmp_path, monkeypatch, write=broken, flash_args=ARMED)
    assert out[0] == 1 and "write" in _session_kinds(seen)
    assert [e["status"] for e in out[1]["entries"]] == ["planned", "failed"]
    assert NOTHING not in _codes(out) and not any("nothing reached" in line for line in out[3])
    said = ("tan did not write a32_cluster, because it needs `--confirm`. First solve the failure of "
            "the other entry.")
    assert f"flash: {said}" in out[3] and out[3][-1] == "flash: 1 failure(s)."
    assert _issue(out, NEEDED).message.endswith(said)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_project_with_an_entry_that_needs_confirm_says_so(tmp_path, monkeypatch, dry_run):
    _with_a_planned_entry(monkeypatch)
    armed = ARMED.replace("confirm: true, ", "")
    out = _flow_d_run(tmp_path, monkeypatch, flash_args=armed, dry_run=dry_run)
    status = {e["id"]: e["status"] for e in out[1]["entries"]}
    if dry_run:
        assert out[0] == 0 and status == {"a32_cluster": "ok", "m55_hp": "ok"}
        return
    assert out[0] == 1 and status == {"a32_cluster": "planned", "m55_hp": "ok"}
    codes = _codes(out)
    assert NEEDED in codes and NOTHING not in codes
    said = ("tan did not write a32_cluster, because it needs `--confirm`. Run the same command "
            "again with `--confirm` to write every entry.")
    assert out[3][-1] == f"flash: {said}" and _issue(out, NEEDED).message.endswith(f" In this run {said}")


def test_the_last_line_for_two_entries():
    rows = [{"id": "a", "status": "planned"}, {"id": "b", "status": "planned"}]
    assert flow_d_confirm.not_all_written(rows).startswith(
        "tan did not write a, b, because they need `--confirm`.")


def test_without_a_chip_id_the_safe_step_comes_first():
    said = flow_d_confirm.why_not({})
    assert said.index("Set flash_args.expect_dpidr and flash_args.jlink_device") < said.index("--confirm")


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
