# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1699: which memory a RAM image uses outside its own TCM, and what the boot list says
about a program on the A32 cores."""
from __future__ import annotations

from dataclasses import replace

import pytest

from tan.core import ram_shared_memory as sm
from tan.core.atoc_scan import a32_entries
from tan.core.atoc_table import DAMAGED, EMPTY, UNKNOWN_FORMAT, UNREADABLE, AtocTable, parse_atoc
from tan.core.boot_list_report import judge
from tan.core.dts_shared_regions import DtsRegions
from tan.core.ram_run import apertures_for, parse_elf, plan_ram_image
from tests.core.atoc_bytes import ALP_HE, ALP_HP, DEVICE, REGION, Prog, memory, package
from tests.core.ram_elf import ALLOC, BANKS, CODE, NOBITS, PROGBITS, TLS, WRITE, binary, elf

DTCM_GLOBAL = 0x58800000
DTCM_END = 0x20040000
#: The start flag and the core: 0x40 starts it at boot, 0 is the A32_0, 0xF names no core.
BOOTLOAD = Prog(b"BOOTLOAD", 0x40, image=b"linux " * 9)
KERNEL = Prog(b"A32_APP", 0x01, image=b"kernel " * 9)
NO_CORE = Prog(b"OTHER", 0x4F, image=b"other " * 9)


def _shared(dtcm_global=DTCM_GLOBAL, image=None, devicetree=DtsRegions(), **kw):
    data = elf(**kw)
    parsed, apertures = parse_elf(data), apertures_for("m55_he", BANKS)
    plan = plan_ram_image(parsed, image or binary(), core_id="m55_he", apertures=apertures)
    return sm.shared_memory(parsed, data, plan, apertures, dtcm_global, devicetree)


def _table(*progs):
    data, _report = package(*progs)
    window = memory(data, *progs)
    return judge(parse_atoc(window, REGION.mram_start, REGION), window, REGION.mram_start)


# ── the memory ──────────────────────────────────────────────────────────────


def test_an_image_in_the_tcm_uses_no_shared_memory():
    shared = _shared(
        image=binary(0x100), segments=(CODE, (0x20000000, 0x40, 16, 16), (0x20000100, 0x20000100, 0, 0x100)),
        sections=((0x0, 64, PROGBITS, ALLOC), (0x20000100, 0x100), (DTCM_GLOBAL, 0x40000),
                  (0x58000000, 0x40000)))
    assert shared.ranges == ()
    assert shared.data() == {
        "ranges": [], "a32": "not-read", "bootListState": None, "programs": [], "reason": None}


@pytest.mark.parametrize("address,ranges", [
    (DTCM_END - 1, ()), (DTCM_END, ((DTCM_END, DTCM_END + 1),)),
    (0x3FFFF, ()), (0x40000, ((0x40000, 0x40001),)),
])
def test_the_last_byte_of_the_tcm_and_one_past_it(address, ranges):
    assert _shared(sections=((address, 1),)).ranges == ranges


@pytest.mark.parametrize("kw,ranges", [
    # A `.bss` that only a section names, and one that only a segment names.
    ({"sections": ((0x02010000, 0x80000),)}, ((0x02010000, 0x02090000),)),
    ({"segments": (CODE, (0x02010000, 0x02010000, 0, 0x80000))}, ((0x02010000, 0x02090000),)),
    # A NOLOAD buffer in SRAM1, which the M55 sees far away from SRAM0.
    ({"sections": ((0x08000000, 0x100),)}, ((0x08000000, 0x08000100),)),
    # Data that runs in the DTCM but is loaded from SRAM0.
    ({"segments": ((0x02000000, 0x02000000, 64, 64), (0x20000000, 0x02000040, 16, 16)),
      "entry": 0x02000101, "image": binary(0x100, reset=0x02000101)},
     ((0x02000000, 0x02000100),)),
    # Only the stack.
    ({"image": binary(sp=0x02001000)}, ((0x02000FFC, 0x02001000),)),
    # The other M55's TCM is not this core's own.
    ({"sections": ((0x50000000, 4),)}, ((0x50000000, 0x50000004),)),
])
def test_what_counts(kw, ranges):
    assert _shared(**kw).ranges == ranges


def test_the_stack_may_start_at_the_end_of_the_dtcm():
    assert _shared(image=binary(sp=DTCM_END)).ranges == ()


@pytest.mark.parametrize("section", [
    (0x02000000, 16, PROGBITS, 0),  # debug data
    (0x02000000, 0, NOBITS, ALLOC),
    (0x02000000, 16, NOBITS, ALLOC | WRITE | TLS),
])
def test_a_section_without_memory_does_not_count(section):
    assert _shared(sections=(section,)).ranges == ()


def test_only_the_part_outside_counts_and_neighbours_are_joined():
    shared = _shared(sections=((DTCM_END - 16, 32), (DTCM_END + 16, 16), (0x02000000, 8)))
    assert shared.ranges == ((0x02000000, 0x02000008), (DTCM_END, DTCM_END + 32))


def test_without_the_global_dtcm_address_that_window_counts_as_shared():
    assert _shared(dtcm_global=None, sections=((DTCM_GLOBAL, 4),)).ranges == (
        (DTCM_GLOBAL, DTCM_GLOBAL + 4),)


# ── the devicetree (tan-cli#1734) ───────────────────────────────────────────


def test_a_devicetree_region_counts_like_a_section():
    named = DtsRegions(((0x02010000, 0x02020000),))
    assert _shared(devicetree=named).ranges == named.ranges


@pytest.mark.parametrize("base", [0x0, 0x58000000, 0x20000000, DTCM_GLOBAL])
def test_a_devicetree_region_in_the_own_tcm_is_not_shared(base):
    """By the local and by the global address."""
    shared = _shared(devicetree=DtsRegions(((base, base + 0x1000),)))
    assert (shared.ranges, shared.a32) == ((), "not-read")


def test_a_devicetree_that_cannot_be_used_is_unknown():
    shared = _shared(devicetree=DtsRegions(problem="it is odd"))
    assert (shared.a32, shared.reason) == ("unknown", "the zephyr.dts of the build cannot be used: it is odd")
    assert sm.unknown_words(shared).endswith("restart the board and build the image again.")


def test_a_devicetree_problem_takes_no_memory_away():
    shared = _shared(devicetree=DtsRegions(problem="it is odd"), sections=((0x02010000, 16),))
    assert (shared.ranges, shared.a32) == (((0x02010000, 0x02010010),), "not-read")


SOURCE = "names this memory (`zephyr,ipc-shm` or `memory-region`)."
IN_DTS = DtsRegions(((0x02010000, 0x02020000),))


def _messages(**kw):
    found = sm.judge_list(_shared(**kw), _table(DEVICE, BOOTLOAD))
    unknown = sm.unknown(found, "of a test")
    return sm.stop_words(found), sm.unknown_words(unknown), sm.with_cause(found, "It failed")


def test_memory_that_only_the_devicetree_names_says_so():
    stop, unknown, cause = _messages(devicetree=IN_DTS)
    assert all(SOURCE in words for words in (stop, unknown, cause))
    assert "ITCM and DTCM only" not in stop + unknown
    assert "To run this image, flash a boot package without that program" in stop
    assert "run this image only with a boot package that has no A32 program." in unknown


def test_memory_that_the_elf_file_has_too_has_no_source_sentence():
    stop, unknown, cause = _messages(devicetree=IN_DTS, sections=((0x02010000, 0x80000),))
    assert "zephyr.dts" not in stop + unknown + cause


def test_the_source_sentence_names_only_the_part_that_the_elf_file_does_not_have():
    stop, unknown, _cause = _messages(devicetree=IN_DTS, sections=((0x08000000, 16),))
    named = "names SRAM0 0x02010000-0x0201FFFF of it ("
    assert named in stop and named in unknown
    assert "also in its devicetree" in stop and "also in its devicetree" in unknown


# ── the boot list ───────────────────────────────────────────────────────────

IN_SRAM0 = {"sections": ((0x02010000, 0x80000),)}


def _judged(table):
    return sm.judge_list(_shared(**IN_SRAM0), table)


@pytest.mark.parametrize("prog,row", [
    (BOOTLOAD, {"name": "BOOTLOAD", "core": "A32_0", "start": "boot"}),
    (KERNEL, {"name": "A32_APP", "core": "A32_1", "start": "none"}),
])
def test_an_a32_program_counts_with_and_without_a_start_flag(prog, row):
    found = _judged(_table(DEVICE, ALP_HE, prog))
    assert (found.a32, found.state, found.programs) == ("in-list", "ok", (row,))


def test_a_list_with_m55_programs_only():
    found = _judged(_table(DEVICE, ALP_HE, ALP_HP))
    assert (found.a32, found.state, found.programs, found.reason) == ("not-in-list", "ok", (), None)


def test_a_core_the_list_does_not_name_is_unknown():
    found = _judged(_table(DEVICE, NO_CORE))
    assert (found.a32, found.state) == ("unknown", "ok")
    assert found.programs == ({"name": "OTHER", "core": None, "start": "boot"},)
    assert found.reason.endswith("does not say which core runs OTHER")
    assert _judged(_table(NO_CORE, BOOTLOAD)).a32 == "in-list"


def test_a_damaged_list_that_still_names_an_a32_program():
    table = _table(DEVICE, replace(BOOTLOAD, digest=bytes(32)))
    assert table.state == DAMAGED and _judged(table).a32 == "in-list"


def _window(*progs, **kw):
    return memory(package(*progs, **kw)[0], *progs)


def _flip(data, back, bit=1):
    """`data` with one bit changed, `back` bytes before its end."""
    return data[:-back] + bytes([data[-back] ^ bit]) + data[len(data) - back + 1:]


#: The list ends with the entry of the last program and the 16-byte trailer.
ONE = _window(DEVICE, BOOTLOAD)


@pytest.mark.parametrize("data", [
    _flip(ONE, 16), _flip(ONE, 12), _flip(ONE, 4),  # the checksum, the header address, the size
    _flip(ONE, 0x10 + 0x20 - 0x10),  # the version of the entry
    _window(DEVICE, BOOTLOAD, count=1), _window(DEVICE, BOOTLOAD, count=40),
    _window(DEVICE, BOOTLOAD, word_c=1), _window(DEVICE, BOOTLOAD, signature=b"OEMTOC02"),
    _window(DEVICE, replace(BOOTLOAD, content_magic=b"xxBS")),
])
def test_one_wrong_value_does_not_hide_an_a32_program(data):
    table = parse_atoc(data, REGION.mram_start, REGION)
    assert table.state in (DAMAGED, UNKNOWN_FORMAT) and table.entries == ()
    found = sm.judge_list(_shared(**IN_SRAM0), table, a32_entries(data))
    assert (found.a32, found.state) == ("in-list", table.state)
    assert found.programs == ({"name": "BOOTLOAD", "core": "A32_0", "start": "boot"},)


def test_the_raw_entries():
    assert a32_entries(_window(DEVICE, ALP_HE, NO_CORE)) == ()
    assert [e.name for e in a32_entries(_window(BOOTLOAD, ALP_HE, KERNEL))] == ["BOOTLOAD", "A32_APP"]
    assert a32_entries(_window(replace(BOOTLOAD, name=b"A\x01B")))[0].name == "A?B"
    assert a32_entries(_window(BOOTLOAD, signature=b"XXXXXX01")) == ()
    # Not a program, whatever the core bits say: 0 would be the A32_0.
    assert a32_entries(_window(replace(DEVICE, flags=0), replace(BOOTLOAD, kind=5))) == ()
    for data in (b"", bytes(15), bytes(4096), b"\xff" * 4096, ONE[-0x30:], ONE[-0x50:]):
        assert a32_entries(data) == ()


def test_a_file_without_a_section_table_is_not_a_file_without_sections():
    data = bytearray(elf())
    assert sm.allocated_sections(bytes(data)) == []
    data[32:36] = bytes(4)
    assert sm.allocated_sections(bytes(data)) is None


@pytest.mark.parametrize("state,reason", [
    (EMPTY, "reads as empty"), (DAMAGED, "is damaged"),
    (UNKNOWN_FORMAT, "a format that tan does not know"), (UNREADABLE, "could not be read"),
])
def test_a_list_that_says_nothing_is_unknown(state, reason):
    found = _judged(AtocTable(state, "details"))
    assert (found.a32, found.state) == ("unknown", state)
    assert reason in found.reason and found.data()["reason"] == "details"


# ── the words ───────────────────────────────────────────────────────────────


def test_the_ranges_in_a_message():
    shared = _shared(sections=tuple((0x08000000 + 32 * i, 16) for i in range(5)))
    assert shared.words() == (
        "memory outside the core's own ITCM and DTCM (0x08000000-0x0800000F, 0x08000020-0x0800002F, "
        "0x08000040-0x0800004F and 2 more)")


def test_several_a32_programs_are_all_named():
    words = sm.stop_words(_judged(_table(BOOTLOAD, KERNEL, NO_CORE)))
    assert "the A32 programs in the boot list of this board (BOOTLOAD, A32_APP, normally Linux)" in words
    assert "a boot package without those programs" in words


def test_the_cause_is_added_only_for_an_image_outside_the_tcm():
    assert sm.with_cause(_shared(), "It failed") == "It failed"
    assert sm.with_cause(_shared(**IN_SRAM0), "It failed.").startswith("It failed. The image also uses ")
