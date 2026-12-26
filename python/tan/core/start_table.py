# SPDX-License-Identifier: Apache-2.0
"""Can the core start the image that a direct start would give it (tan-cli#1696)?

tan signs a boot list whose entry starts an M55 core at `slot0_load_address`. The core then takes
its stack pointer and its first instruction from the first two words there (the vector table). An
image that keeps room for an MCUboot header in front of its program has none there: it is written
without an error and does not start. No IO here; `tan.commands.flash_start_guard` reads the files."""
from __future__ import annotations

import struct
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: Registered issue code (`contract/issue-codes.json`).
CODE_CANNOT_START = "flash.image-cannot-start"

#: The first four bytes of an image that MCUboot's `imgtool` has signed.
MCUBOOT_MAGIC = bytes.fromhex("3db8f396")
#: Where the program can begin behind the room for a header (`CONFIG_ROM_START_OFFSET`).
_HEADER_SIZES = (0x200, 0x400, 0x800, 0x1000)
#: How many bytes of the file decide.
HEAD_BYTES = _HEADER_SIZES[-1] + 8
_DTCM = 0x20000000

#: `boot.method` when a `boot:` block has none. Only Alif parts have this write method, and the
#: planner gives them the same (`tan.planner.secure`, compared by a test).
DEFAULT_BOOT_METHOD = "mcuboot"

_NOT_YET = "and tan flash cannot write such a program yet."


@dataclass(frozen=True)
class Memory:
    """What the SDK metadata says about the module. `None`: not known, and then not judged."""

    mram: tuple[int, int] | None = None  #: `(first, end)`
    dtcm: int | None = None  #: bytes of the core's own DTCM
    largest_dtcm: int | None = None  #: of all cores of the chip


def _stack_problem(stack: int, image: tuple[int, int], memory: Memory) -> str | None:
    """Only what surely is no RAM of the core. tan does not know the address of every RAM."""
    first, end = memory.mram or image
    if stack == 0:
        return "its stack pointer is 0"
    if stack % 4:  # Armv8-M; the 8 bytes of the procedure call standard are the compiler's matter
        return f"its stack pointer 0x{stack:X} is not aligned to 4 bytes"
    if min(first, image[0]) <= stack <= max(end, image[1]):
        return f"its stack pointer 0x{stack:X} is in the flash memory"
    if memory.dtcm and _DTCM + memory.dtcm < stack <= _DTCM + (memory.largest_dtcm or 0):
        return f"its stack pointer 0x{stack:X} is after the end of the data memory of this core"
    return None


def problem(head: bytes, size: int, address: int, memory: Memory, offset: int = 0) -> str | None:
    """Why the core cannot start from the words at `offset`. `head`, `size`: the first bytes and the
    size of the file, which is written to `address`."""
    if len(head) < offset + 8:
        return f"it has only {size} bytes"
    stack, reset = struct.unpack_from("<II", head, offset)
    image = (address, address + size)
    if found := _stack_problem(stack, image, memory):
        return found
    if not reset & 1:
        return f"its reset address 0x{reset:X} is no Thumb address (bit 0 is not set)"
    if not address + offset <= reset - 1 < image[1]:
        return f"its reset address 0x{reset:X} is outside the image (0x{address:X} to 0x{image[1]:X})"
    return None


def for_mcuboot(head: bytes, size: int, address: int, memory: Memory) -> bool:
    """An MCUboot header, or empty room for one with a good vector table behind it."""
    if head.startswith(MCUBOOT_MAGIC):
        return True
    return any(
        not head[:offset].strip(b"\0") or not head[:offset].strip(b"\xff")
        for offset in _HEADER_SIZES if problem(head, size, address, memory, offset) is None)


def refusal(head: bytes, size: int, address: int, memory: Memory) -> str | None:
    """What is wrong and what to do, or `None` for an image that can start."""
    why = problem(head, size, address, memory)
    if why is None:
        return None
    if for_mcuboot(head, size, address, memory):
        return (f"this program is built to be started by MCUboot, {_NOT_YET} "
                "Remove `CONFIG_BOOTLOADER_MCUBOOT=y` from the project and build it again.")
    return (f"the image does not begin with a valid vector table, so the core cannot start it: {why}. "
            f"Build the program again for this core and for the address 0x{address:X}.")


def selects_mcuboot(board: Any) -> bool:
    """`board.yaml` makes `tan build` build the program for MCUboot. Without a `boot:` block it
    does not, whatever the module has."""
    boot = board.get("boot") if isinstance(board, Mapping) else None
    if not isinstance(boot, Mapping) or not boot:
        return False
    return str(boot.get("method") or DEFAULT_BOOT_METHOD).lower() == "mcuboot"


#: About the project, not about a program: the one that is there can be of an older build.
PROJECT_REFUSAL = (f"board.yaml selects MCUboot (`boot:` block), {_NOT_YET} "
                   "Remove the `boot:` block from board.yaml and build the project again.")
#: board.yaml has changed since the build.
BUILD_REFUSAL = (f"the project was built for MCUboot, {_NOT_YET} "
                 "Build the project again without a `boot:` block in board.yaml.")
