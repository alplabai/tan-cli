# SPDX-License-Identifier: Apache-2.0
"""What `tan probe boot-list` reads, and whether the reads fit together (tan-cli#1696).
Pure: no IO.

Two reads. The first is only the 16-byte trailer at the end of the region: it says where the
package starts. The second is the package, never less than the `atoc` row of the metadata,
because "empty" is a statement about that whole row. The trailer is read once more after it.

The whole package is read, not only the header and the entries. The decoder also needs the
certificates, which say where a program is stored and where it is loaded. They are spread over
the package, so reading only them needs a third session with `connect`, and each such session
can reset the board. One larger read is the smaller risk."""
from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from typing import Any

from tan.core.atoc_region import AtocRegion, AtocRegionError, atoc_region, check_package_end
from tan.core.probe_dump import dump_script
from tan.core.probe_plan import window_refusal
from tan.core.ram_run import DHCSR_LINE, KEEP_HALTED

TRAILER_BYTES = 16
_TRAILER_WORDS = TRAILER_BYTES // 4
#: The `silicon` of every SoM whose chip has this boot list starts with it.
ENSEMBLE = "alif:ensemble:"


def board_region(memory_maps: Mapping[str, Any]) -> AtocRegion:
    """The one region that all these SoMs (`{sku: memory_map}`) share. The chip ID does not say
    which of them is connected, so a difference is an error, never a choice. Raises
    `AtocRegionError`, also for a region that tan must not read."""
    regions = {atoc_region(rows) for rows in memory_maps.values()}
    if not regions:
        raise AtocRegionError("the alp-sdk metadata has no E1M AEN module")
    if len(regions) > 1:
        raise AtocRegionError(
            f"the modules {', '.join(sorted(memory_maps))} keep the boot list at different places")
    [region] = regions
    if region.mram_start % 4 or region.end - region.atoc_start < TRAILER_BYTES:
        raise AtocRegionError("the memory_map rows of the boot list have unusable values")
    refusal = window_refusal(region.mram_start, (region.end - region.mram_start) // 4, "boot-list")
    if refusal:
        raise AtocRegionError(refusal)
    return region


def trailer_address(region: AtocRegion) -> int:
    return region.end - TRAILER_BYTES


def trailer_bytes(words: Sequence[int]) -> bytes:
    return struct.pack(f"<{_TRAILER_WORDS}I", *words)


def read_range(trailer: bytes, region: AtocRegion) -> tuple[int, int]:
    """`(address, length)` of the second read. A package range that does not fit the region is
    not read: then it is only the `atoc` row, where the decoder says what is wrong."""
    _crc, _header, start, size = struct.unpack("<4I", trailer)
    try:
        check_package_end(region, start, size)
    except AtocRegionError:
        start = region.atoc_start
    address = min(start, region.atoc_start) & ~3
    return address, region.end - address


def list_script(pre: Sequence[str], dest: str, region: AtocRegion, address: int, length: int) -> str:
    """`connect`, one `savebin` of the package, the trailer again, `exit`."""
    head = dump_script(pre, dest, address, length).removesuffix("exit\n")
    return f"{head}mem32 0x{trailer_address(region):X}, 0x{_TRAILER_WORDS:X}\nexit\n"


def halted_list_script(
    pre: Sequence[str], dest: str, region: AtocRegion, address: int, length: int
) -> str:
    """`list_script` with the core halted, and DHCSR in front of and behind the reads as the proof of it.
    The core stays halted when the session ends (`KEEP_HALTED`). For `tan flash --ram`."""
    lines = list_script(pre, dest, region, address, length).splitlines()
    return "\n".join([*lines[: len(pre)], "halt", DHCSR_LINE, KEEP_HALTED, *lines[len(pre) : -1],
                      DHCSR_LINE, "exit"]) + "\n"


def same_list(first: bytes, data: bytes, last: bytes) -> bool:
    """The trailer had the same value before, in and after the read of the package."""
    return first == data[-TRAILER_BYTES:] == last
