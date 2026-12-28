# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1734: the memory that `zephyr.dts` names and the ELF file does not."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core.dts_shared_regions import DtsRegions, shared_regions

#: Zephyr's own `zephyr.dts` of alp-sdk `examples/aen/aen-alp-rpc` for the AEN803 M55-HE, cut to
#: the nodes around the question.
RPC = (Path(__file__).parents[1] / "fixtures" / "zephyr_dts" / "aen803_m55_he_aen_alp_rpc.dts"
       ).read_text(encoding="utf-8")
SHM = ((0x02010000, 0x02020000),)


def dts(body: str, root_cells: str = "#address-cells = <1>; #size-cells = <1>;") -> str:
    return f"/dts-v1/;\n\n/ {{\n\t{root_cells}\n{body}\n}};\n"


REGION = "m: memory@2010000 { reg = < 0x2010000 0x100 >; };"
ONE = ((0x02010000, 0x02010100),)


def test_the_build_of_aen_alp_rpc():
    """The disabled ethernet node, with all of SRAM0 as its region, does not count."""
    found = shared_regions(RPC)
    assert (found.ranges, found.problem) == (SHM, None)


def test_an_enabled_node_brings_its_region():
    found = shared_regions(RPC.replace('status = "disabled";', 'status = "okay";'))
    assert found.ranges == ((0x02000000, 0x02400000), *SHM)


@pytest.mark.parametrize("gone", ["\t\tzephyr,ipc-shm = &sram_ipc0;", "\t\t\tmemory-region = < &sram_ipc0 >;"])
def test_the_chosen_node_and_the_memory_region_each_suffice(gone):
    assert gone in RPC
    assert shared_regions(RPC.replace(gone, "")).ranges == SHM


def test_a_declared_region_that_nothing_names_does_not_count():
    assert shared_regions(dts(REGION)) == shared_regions(dts(""))
    assert shared_regions(dts(REGION)).ranges == ()


@pytest.mark.parametrize("body", [
    "chosen { zephyr,ipc-shm = &m; };",
    "chosen { zephyr,ipc-shm = &{/memory@2010000}; };",
    'chosen { zephyr,ipc-shm = "/memory@2010000"; };',
    "a { memory-region = < &m >; };",
    "a { memory-region = < &{/memory@2010000} >; };",
    "a { memory-region = < 0x7 >; };",
    'a { memory-region = < &m >; status = "ok"; };',
])
def test_every_way_to_name_a_region(body):
    region = REGION.replace("reg =", "phandle = <0x7>; reg =")
    assert shared_regions(dts(f"{body}\n{region}")).ranges == ONE


def test_the_status_of_the_region_does_not_matter():
    region = REGION.replace("reg =", 'status = "disabled"; reg =')
    assert shared_regions(dts(f"a {{ memory-region = <&m>; }};\n{region}")).ranges == ONE


def test_several_regions_and_several_reg_entries():
    body = """
    a { memory-region = < &m >, < &n >; };
    m: m@0 { reg = < 0x8000000 0x10 >, < 0x8001000 0x20 >; };
    n: n@1 { reg = < 0x2000000 0x40 >; };"""
    assert shared_regions(dts(body)).ranges == (
        (0x02000000, 0x02000040), (0x08000000, 0x08000010), (0x08001000, 0x08001020))


def test_two_address_cells_and_ranges_of_the_parents():
    body = """
    a { memory-region = < &m >; };
    outer {
        #address-cells = < 1 >; #size-cells = < 1 >;
        ranges = < 0x1000 0x2000000 0x10000 >;
        inner {
            #address-cells = < 2 >; #size-cells = < 1 >;
            ranges = < 0x0 0x0 0x1000 0x8000 >;
            m: m@0,100 { reg = < 0x0 0x100 0x20 >; };
        };
    };"""
    assert shared_regions(dts(body)).ranges == ((0x02000100, 0x02000120),)


def test_the_default_cells_and_a_window_that_does_not_have_the_address():
    body = """
    a { memory-region = < &m >; };
    bus { ranges = < 0 0 0 0x100000 0x10 >;
        m: m { reg = < 0x0 0x2010000 0x100 >; }; };"""
    assert shared_regions(dts(body, "")).ranges == ONE


def test_a_high_cell_is_part_of_the_address():
    body = """
    a { memory-region = <&m>; };
    bus { #address-cells = <2>; #size-cells = <2>;
        m: m { reg = < 0x1 0x2010000 0x0 0x100 >; }; };"""
    assert shared_regions(dts(body, "#address-cells = <2>; #size-cells = <1>;")).ranges == (
        (0x102010000, 0x102010100),)


def _behind_ranges(address: int, ranges: str) -> tuple[tuple[int, int], ...]:
    body = f"""
    a {{ memory-region = <&m>; }};
    bus {{ #address-cells = <1>; #size-cells = <1>; ranges = {ranges};
        m: m {{ reg = < {address:#x} 0x10 >; }}; }};"""
    return shared_regions(dts(body)).ranges


def test_only_the_first_window_that_has_the_address_translates_it():
    """The result of the first window is inside the second one."""
    assert _behind_ranges(0x100, "< 0x0 0x2000 0x1000 >, < 0x2000 0x8000 0x1000 >") == (
        (0x2100, 0x2110),)


@pytest.mark.parametrize("address,start", [(0xFFF, 0x2FFF), (0x1000, 0x1000)])
def test_the_end_of_a_window_is_outside_it(address, start):
    assert _behind_ranges(address, "< 0x0 0x2000 0x1000 >") == ((start, start + 0x10),)


@pytest.mark.parametrize("label", ["first", "second"])
def test_every_label_of_a_node(label):
    body = f"a {{ memory-region = <&{label}>; }};\nfirst: second: {REGION.removeprefix('m: ')}"
    assert shared_regions(dts(body)) == DtsRegions(ONE)


def test_a_node_that_is_opened_twice_is_one_node():
    body = """
    a { memory-region = <&m>; };
    m: m { reg = < 0x2010000 0x100 >; };
    a { status = "disabled"; };"""
    assert shared_regions(dts(body)) == DtsRegions()


def test_a_quote_behind_a_backslash_does_not_end_a_string():
    body = f'model = "a \\" b; {{";\na {{ memory-region = <&m>; }};\n{REGION}'
    assert shared_regions(dts(body)) == DtsRegions(ONE)


@pytest.mark.parametrize("cell", ["0x100000000", "-1"])
def test_a_number_that_is_not_a_cell(cell):
    body = f"a {{ memory-region = <&n>; }};\nn: n {{ reg = < {cell} 0x10 >; }};"
    found = shared_regions(dts(body))
    assert found.ranges == () and found.problem == "it has a cell outside 0..0xFFFFFFFF"


@pytest.mark.parametrize("text", [
    "", "not a devicetree", "/dts-v1/;\n", "/dts-v1/;\n/ {", "/dts-v1/;\n/ { };\n };\n",
    '/dts-v1/;\n/ { a = "no end; };', "/dts-v1/;\n/ { /* no end };",
    "/dts-v1/;\n&m { };\n", dts("/delete-node/ a;"), dts("{ };"), "\0" * 64,
    "/dts-v1/;\n" + "/ { " + "a { " * 5000,
])
def test_a_file_that_is_not_zephyr_s_form(text):
    found = shared_regions(text)
    assert found.ranges == () and found.problem


@pytest.mark.parametrize("body", [
    "a { memory-region = < &gone >; };",
    "a { memory-region = < 0x99 >; };",
    "a { memory-region = < >; };",
    "a { memory-region; };",
    'a { memory-region = "memory@2010000"; };',
    "chosen { zephyr,ipc-shm = &gone; };",
    "a { memory-region = < &n >; }; n: n { };",
    "a { memory-region = < &n >; }; n: n { reg = < 0x2010000 >; };",
    "a { memory-region = < &n >; }; n: n { reg = < 0x2010000 0x0 >; };",
    "a { memory-region = < &n >; }; n: n { reg = < (1 << 4) 0x10 >; };",
    "a { memory-region = < &n >; }; p { #size-cells = <0>; n: n { reg = < 1 >; }; };",
])
def test_a_strange_region_is_told_and_hides_no_other(body):
    found = shared_regions(dts(f"{body}\nb {{ memory-region = <&m>; }};\n{REGION}"))
    assert found.ranges == ONE and found.problem
