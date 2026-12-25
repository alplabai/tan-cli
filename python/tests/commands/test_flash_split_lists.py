# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: Flow D slices of one board that tan cannot put into one boot list. Each write replaces
the whole list, so the later one would drop the program of the earlier one."""
from __future__ import annotations

import pytest

from tan.core.flash_plan import FLOW_D_METHOD, FlashTarget
from tan.core.flow_d_confirm import not_all_written, split_lists
from tests.commands.test_flash_combined_atoc import TWO, _codes, _confirmed

E7, E8 = "alif:ensemble:e7", "alif:ensemble:e8"
ID = "expect_dpidr: '0x4C013477', jlink_device: CORE"
OTHER = "expect_dpidr: '0x0BE12477', jlink_device: CORE"
YES = {"atoc_unqueryable": True}


def _project(silicon, first, second):
    head, he, hp = TWO.replace("{sku: S}", f'{{silicon: "{silicon}", sku: S}}').split("- {core_id")
    he, hp = (part.replace("jlink_flash_device: PART_PROFILE", f"jlink_flash_device: PART_PROFILE{more}")
              for part, more in ((he, first and f", {first}"), (hp, second and f", {second}")))
    return "- {core_id".join((head, he, hp))


@pytest.mark.parametrize("silicon, first, second", [
    (E7, ID, ""), (E7, "", ID), (E7, ID, OTHER), (E7, ID, "expect_dpidr:"),    (E8, ID, OTHER), (E8, ID, "expect_dpidr:"),
    (E8, ID, f"{ID}, atoc_address: '0x8057E000'"),
], ids=["second without ID", "first without ID", "two IDs", "null ID", "E8 two IDs", "E8 null ID",
        "one with its own package"])
@pytest.mark.parametrize("flags", [YES, {**YES, "confirm_flag": True}], ids=["no flag", "--confirm"])
def test_the_whole_group_is_refused_before_jlink_starts(tmp_path, monkeypatch, silicon, first, second, flags):
    (code, data, issues, *_), order, scripts = _confirmed(
        tmp_path, monkeypatch, _project(silicon, first, second), **flags)
    assert code == 1 and order == [] and scripts == []
    assert [e["status"] for e in data["entries"]] == ["failed", "failed"]
    assert _codes(issues).count("flash.entry-failed") == 2
    for entry in data["entries"]:
        assert "m55_he and m55_hp are for one board" in entry["message"]
        assert "the later list would replace the earlier one" in entry["message"]


def test_the_same_project_with_equal_keys_is_one_write(tmp_path, monkeypatch):
    (code, data, *_), order, scripts = _confirmed(tmp_path, monkeypatch, _project(E7, ID, ID), **YES)
    assert code == 0 and len(scripts) == 1 and order.count("sign") == 1
    assert [e["status"] for e in data["entries"]] == ["ok", "ok"]


def _t(name, **more):
    return FlashTarget("slice", name, FLOW_D_METHOD, {"jlink_flash_device": "PART", **more},
                       output_artefact=f"{name}.bin")


OWN = {"atoc": "a.bin", "atoc_address": "0x8057E000"}


@pytest.mark.parametrize("first, second, one_probe, refused", [
    ({"jlink_serial": "1"}, {"jlink_serial": "2"}, False, False),  # two boards
    ({"jlink_serial": "1"}, {"jlink_serial": "2"}, True, True),  # --probe-serial: one board
    ({"jlink_serial": "1"}, {}, False, True),
    (OWN, {**OWN, "expect_dpidr": "0x1"}, False, False),  # tan cannot know what is in them
    (OWN, {}, False, True),
], ids=["two serials", "one chosen probe", "one serial", "two packages", "one package"])
def test_which_slices_are_one_board(first, second, one_probe, refused):
    said = split_lists([_t("a", **first), _t("b", **second)], one_probe)
    assert sorted(said) == (["a", "b"] if refused else [])


def test_the_refusal_names_what_to_change():
    (said, again) = split_lists([_t("a", expect_dpidr="0x1"), _t("b", **OWN)], False).values()
    assert said == again == (
        "a and b are for one board, but tan cannot put them into one boot list, and the later list "
        "would replace the earlier one. Make this the same in both: flash_args.expect_dpidr ('0x1' vs "
        "not set). Remove flash_args.atoc, atoc_address, so that tan signs both.")


def _rows(**status):
    return [{"id": k, "status": v} for k, v in status.items()]


def test_a_mixed_run_does_not_advise_confirm_for_a_second_boot_list():
    """Two packages of their own, one with `confirm: false`: `--confirm` would replace the list that
    this run has written."""
    both = [_t("a", **OWN), _t("b", **OWN, confirm=False)]
    said = not_all_written(_rows(a="ok", b="planned"), both)
    assert said.startswith("tan did not write b. Do not add `--confirm` for it: b and a must go into one")
    assert "the same flash_args.expect_dpidr, jlink_device and confirm" in said
    assert "Run the same command" not in said
    # Two boards, or no Flow D write beside it: the usual advice.
    two = [_t("a", **OWN, jlink_serial="1"), _t("b", **OWN, jlink_serial="2", confirm=False)]
    assert not_all_written(_rows(a="ok", b="planned"), two).endswith("to write every entry.")
    assert "one boot list" in not_all_written(_rows(a="failed", b="planned"), both)
    third = not_all_written(_rows(a="ok", b="planned", c="planned"), both)
    assert "tan did not write c, because it needs `--confirm`." in third
    assert "write every entry" not in third
