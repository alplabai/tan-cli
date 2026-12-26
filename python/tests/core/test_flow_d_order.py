# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: programs at a place that nothing on the board uses are written first."""
from __future__ import annotations

import re
from dataclasses import replace

import pytest

from tan.core.atoc_table import parse_atoc
from tan.core.flash_plan import FlashInputs, plan_alif_mram_jlink
from tan.core.flow_d_order import new_places_first, used_spans
from tan.core.flow_d_sectors import Swap
from tan.core.sector_pad import Region
from tests.core.atoc_bytes import ALP_HE, ALP_HP, DEVICE, HE, HP, REGION, memory, package

S = 0x4000  # one sector
A, B, C, LIST = 0x80010000, 0x80020000, 0x80024000, 0x8003F000


def _swap(name, address, size=0x100):
    return Swap(f"/b/{name}.bin", f"0x{address:x}", Region(name, address, size), f"/s/{name}.bin")


def _script(*swaps):
    """The script of the real plan: the first program, the others, and the list."""
    first, *more, last = swaps
    plan = plan_alif_mram_jlink(
        FlashInputs(artefact=first.path, flash_args={
            "jlink_flash_device": "P", "slot0_load_address": first.address,
            "atoc": last.path, "atoc_address": last.address},
            core_id="a", sku="S", dry_run=True,
            extra_apps=tuple((s.region.name, s.path, s.address) for s in more)),
        lambda _tool: True)
    assert plan.jlink_script.count("loadbin") == len(swaps)
    return plan.jlink_script


def _order(script):
    return re.findall(r"loadbin \S*?(\w+)\.bin", script)


@pytest.mark.parametrize("used, order", [
    ([(A, A + 0x100), (LIST, LIST + 0x1000)], ["b", "c", "a", "atoc"]),
    ([(B, B + 0x100)], ["a", "c", "b", "atoc"]),
    ([(A, A + 0x100), (B, B + 0x100), (C, C + 1)], ["a", "b", "c", "atoc"]),
    ([(B + S - 1, B + S)], ["a", "c", "b", "atoc"]),  # another byte of the same sector
    ([(B + S, B + S + 1)], ["a", "b", "c", "atoc"]),
    ([(A, A + 1), (B + S, B + S + 1)], ["b", "a", "c", "atoc"]),  # b ends where the old one starts
    ([(A, A + 1), (B - 1, B)], ["b", "c", "a", "atoc"]),  # b starts where the old one ends
    ([], ["a", "b", "c", "atoc"]),
    (None, ["a", "b", "c", "atoc"]),
])
def test_new_places_come_first_and_the_list_last(used, order):
    swaps = [_swap("a", A), _swap("b", B), _swap("c", C), _swap("atoc", LIST, 0x1000)]
    script = _script(*swaps)
    out = new_places_first(script, swaps, used)
    assert _order(out) == order
    assert sorted(out.splitlines()) == sorted(script.splitlines())
    assert [x for x in out.splitlines() if "loadbin" not in x] == [
        x for x in script.splitlines() if "loadbin" not in x]


def test_a_list_at_a_new_place_is_still_the_last_one():
    swaps = [_swap("a", A), _swap("atoc", LIST, 0x1000)]
    assert _order(new_places_first(_script(*swaps), swaps, [(A, A + 1)])) == ["a", "atoc"]


def test_the_old_list_uses_its_package_and_its_programs():
    data, _report = package(DEVICE, ALP_HE, ALP_HP)
    table = parse_atoc(memory(data, ALP_HE, ALP_HP), REGION.mram_start, REGION)
    used = used_spans(table)
    assert used[0] == (REGION.end - len(data), REGION.end)
    assert (HE, HE + len(ALP_HE.image)) in used and (HP, HP + len(ALP_HP.image)) in used


def test_a_list_that_is_not_good_says_nothing():
    assert used_spans(parse_atoc(bytes(0x40000), REGION.mram_start, REGION)) is None
    # Also when it was decoded: a wrong signature is found after that.
    data, _report = package(DEVICE, ALP_HE)
    table = parse_atoc(memory(data, ALP_HE), REGION.mram_start, REGION)
    assert used_spans(table) and used_spans(replace(table, state="damaged")) is None
