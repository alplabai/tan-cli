# SPDX-License-Identifier: Apache-2.0
"""Where the Alif boot list (ATOC) lives, from the SoM preset's `memory_map` (tan-cli#1696).

The addresses are SDK metadata, never tan constants (ADR-0017): the `atoc` and `mram_main`
rows of `metadata/e1m_modules/<SKU>.yaml`. The list is anchored at the END of MRAM, so the
two rows must end at the same address, and so must a newly signed package. Pure: no IO.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from tan.core.flow_d_report import hex_addr


class AtocRegionError(ValueError):
    """The metadata (or a new package) does not place the boot list consistently."""


@dataclass(frozen=True)
class AtocRegion:
    """`[mram_start, end)` is the MRAM; `[atoc_start, end)` the row set aside for the
    list. A package may start BELOW `atoc_start` (observed), never above `end`."""

    mram_start: int
    atoc_start: int
    end: int


def _row(memory_map: Iterable[Any], name: str) -> tuple[int, int]:
    rows = [r for r in memory_map if isinstance(r, Mapping) and r.get("name") == name]
    if len(rows) != 1:
        raise AtocRegionError(f"the SoM memory_map has {len(rows)} '{name}' rows, expected one")
    base, kib = rows[0].get("base"), rows[0].get("size_kib")
    # bool is an int in Python; `size_kib: true` is malformed, not 1 KiB.
    if type(base) is not int or type(kib) is not int or base < 0 or kib <= 0:
        raise AtocRegionError(f"the SoM memory_map row '{name}' has no usable base and size_kib")
    return base, base + kib * 1024


def atoc_region(memory_map: Any) -> AtocRegion:
    """The region out of a SoM preset's `memory_map` rows. Raises `AtocRegionError` when a
    row is missing, doubled or malformed, or when the two rows do not end together."""
    if not isinstance(memory_map, (list, tuple)):
        raise AtocRegionError("the SoM metadata has no memory_map list")
    atoc_start, atoc_end = _row(memory_map, "atoc")
    mram_start, mram_end = _row(memory_map, "mram_main")
    if atoc_end != mram_end:
        raise AtocRegionError(
            f"the atoc row ends at {hex_addr(atoc_end)} but mram_main ends at {hex_addr(mram_end)}"
        )
    if atoc_start < mram_start:
        raise AtocRegionError("the atoc row starts below mram_main")
    return AtocRegion(mram_start, atoc_start, atoc_end)


def check_package_end(region: AtocRegion, start: int, size: int) -> None:
    """Raise `AtocRegionError` unless a new package of `size` bytes at `start` ends exactly
    where the region does."""
    if size <= 0 or start < region.mram_start or start + size != region.end:
        raise AtocRegionError(
            f"the new package at {hex_addr(start)} with {size} bytes does not end at the end "
            f"of the atoc region ({hex_addr(region.end)})"
        )
