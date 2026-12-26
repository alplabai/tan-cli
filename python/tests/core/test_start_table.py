# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: can the core start the image from its first two words?"""
from __future__ import annotations

import struct

import pytest

from tan.core.start_table import HEAD_BYTES, MCUBOOT_MAGIC, Memory, problem, refusal, selects_mcuboot

HE, HP = 0x80010000, 0x802B0000
#: An Ensemble E8: 5.5 MB of MRAM, 256 KB DTCM for the HE and 1024 KB for the HP.
E8_HE = Memory((0x80000000, 0x80580000), 0x40000, 0x100000)
E8_HP = Memory((0x80000000, 0x80580000), 0x100000, 0x100000)
UNKNOWN = Memory()
FOR_MCUBOOT, NO_TABLE = "is built to be started by MCUboot", "does not begin with a valid vector table"


def _image(at=HE, *, stack=0x200060F8, reset=None, before=b"", size=0x3000):
    reset = at + len(before) + 0x101 if reset is None else reset
    return (before + struct.pack("<II", stack, reset)).ljust(size, b"\xbf")


def _refusal(data, at=HE, memory=E8_HE):
    return refusal(data[:HEAD_BYTES], len(data), at, memory)


@pytest.mark.parametrize("data, at, memory", [
    (_image(), HE, E8_HE), (_image(HP, stack=0x20100000), HP, E8_HP),
    (_image(stack=0x20040000), HE, E8_HE),  # the end of the memory: a stack grows down
    (_image(stack=0x02400000), HE, E8_HE), (_image(stack=0x08001000), HE, E8_HE),  # SRAM0, SRAM1
    (_image(stack=0x58820000), HE, E8_HE),  # the DTCM at its other address
    (_image(stack=0x63000000), HE, E8_HE),  # tan does not know what is there, so it does not judge
    (_image(stack=0x20100008), HE, E8_HE),  # nor after the largest data memory of the chip
    (_image(stack=0x20005004), HE, E8_HE),  # aligned to 4 bytes only
    (_image(stack=0x200FFFF8), HE, UNKNOWN), (_image(stack=0xC0001000), HE, UNKNOWN),
    (_image(reset=HE + 0x2FFF), HE, E8_HE), (_image(reset=HE | 1), HE, E8_HE)])
def test_a_program_that_can_start_is_accepted(data, at, memory):
    assert _refusal(data, at, memory) is None


@pytest.mark.parametrize("data, memory, why", [
    (_image(stack=0), UNKNOWN, "its stack pointer is 0"),
    (_image(stack=0x20000102), UNKNOWN, "0x20000102 is not aligned to 4 bytes"),
    (_image(stack=HE + 0x100), UNKNOWN, "is in the flash memory"),
    (_image(stack=0x80400000), E8_HE, "is in the flash memory"),
    (_image(stack=0x20100000), E8_HE, "after the end of the data memory of this core"),  # for the HP
    (_image(reset=HE + 0x100), E8_HE, "is no Thumb address"),
    (_image(reset=0x101), E8_HE, "its reset address 0x101 is outside the image (0x80010000 to 0x80013000)"),
    (_image(reset=HE + 0x3001), E8_HE, "is outside the image"),
    (_image(reset=HP + 0x101), E8_HE, "is outside the image"),
    (b"\xff" * 0x3000, E8_HE, "0xFFFFFFFF is not aligned"), (bytes(0x3000), E8_HE, "its stack pointer is 0"),
    (_image()[:7], E8_HE, "it has only 7 bytes"), (b"", E8_HE, "it has only 0 bytes")])
def test_a_program_that_cannot_start_is_refused(data, memory, why):
    message = _refusal(data, memory=memory)
    assert why in message and NO_TABLE in message and FOR_MCUBOOT not in message
    assert message.endswith("Build the program again for this core and for the address 0x80010000.")


@pytest.mark.parametrize("before", [
    bytes(0x200), bytes(0x400), bytes(0x800), bytes(0x1000), b"\xff" * 0x800,
    MCUBOOT_MAGIC.ljust(0x800, b"\0")])
@pytest.mark.parametrize("memory", [E8_HE, UNKNOWN])
def test_a_program_for_mcuboot_is_named_as_such(before, memory):
    message = _refusal(_image(before=before), memory=memory)
    assert message == (
        "this program is built to be started by MCUboot, and tan flash cannot write such a program yet. "
        "Remove `CONFIG_BOOTLOADER_MCUBOOT=y` from the project and build it again, or write the signed "
        "file (`zephyr.signed.bin`) as section 0.5 of docs/aen-provisioning.md in alp-sdk describes.")


def test_room_with_other_data_or_a_bad_table_behind_it_is_no_mcuboot_program():
    assert NO_TABLE in _refusal(_image(before=b"x" * 0x800))
    assert NO_TABLE in _refusal(_image(before=bytes(0x800), reset=0x101))


def test_an_address_in_the_header_is_no_start():
    data = _image(before=bytes(0x800), reset=HE + 0x11)
    assert "outside the image" in problem(data, len(data), HE, E8_HE, 0x800)


@pytest.mark.parametrize("board, selected", [
    ({"boot": {"method": "mcuboot"}}, True), ({"boot": {"signing": {"algorithm": "ecdsa_p256"}}}, True),
    ({"boot": {"method": "none"}}, False), ({"boot": {}}, False), ({"boot": None}, False), ({}, False),
    ({"boot": "mcuboot"}, False), (None, False), ([], False)])
def test_which_board_yaml_selects_mcuboot(board, selected):
    assert selects_mcuboot(board) is selected
