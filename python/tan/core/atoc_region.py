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


def _span(row: Mapping[str, Any]) -> tuple[int, int] | None:
    base, kib = row.get("base"), row.get("size_kib")
    # bool is an int in Python; `size_kib: true` is malformed, not 1 KiB.
    if type(base) is not int or type(kib) is not int or base < 0 or kib <= 0:
        return None
    return base, base + kib * 1024


def _row(memory_map: Iterable[Any], name: str) -> tuple[int, int]:
    rows = [r for r in memory_map if isinstance(r, Mapping) and r.get("name") == name]
    if len(rows) != 1:
        raise AtocRegionError(f"the SoM memory_map has {len(rows)} '{name}' rows, expected one")
    span = _span(rows[0])
    if span is None:
        raise AtocRegionError(f"the SoM memory_map row '{name}' has no usable base and size_kib")
    return span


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


def app_slots(memory_map: Any) -> dict[str, tuple[int, int]]:
    """`{core: (start, end)}` of the `<role>_slot0` rows, the core spelled as in the boot
    list (`M55_HE`). The bootloader's own row is never a slot. A slot must belong to one
    core, lie in MRAM and share no byte with another row. `AtocRegionError` otherwise, and
    for any row without a usable base and size: it could overlap a slot unseen."""
    region = atoc_region(memory_map)
    rows: list[tuple[Mapping[str, Any], tuple[int, int]]] = []
    for row in memory_map:
        span = _span(row) if isinstance(row, Mapping) else None
        if span is None:
            raise AtocRegionError("a row of the SoM memory_map has no usable base and size_kib")
        if row.get("name") != "mram_main":
            rows.append((row, span))
    slots: dict[str, tuple[int, int]] = {}
    for row, span in rows:
        name, cores = row.get("name"), row.get("accessible_from")
        if not isinstance(name, str) or not name.endswith("_slot0"):
            continue
        core = cores[0] if isinstance(cores, list) and len(cores) == 1 else None
        if not isinstance(core, str) or core.rsplit("_", 1)[-1] != name[: -len("_slot0")]:
            raise AtocRegionError(f"the SoM memory_map row '{name}' does not name its one core")
        if span[0] < region.mram_start or span[1] > region.end:
            raise AtocRegionError(f"the SoM memory_map row '{name}' is not inside mram_main")
        others = [o for r, o in rows if r is not row]
        if core.upper() in slots or any(o[0] < span[1] and span[0] < o[1] for o in others):
            raise AtocRegionError(f"the SoM memory_map row '{name}' overlaps another row")
        slots[core.upper()] = span
    return slots


def check_package_end(region: AtocRegion, start: int, size: int) -> None:
    """Raise `AtocRegionError` unless a new package of `size` bytes at `start` ends exactly
    where the region does."""
    if size <= 0 or start < region.mram_start or start + size != region.end:
        raise AtocRegionError(
            f"the new package at {hex_addr(start)} with {size} bytes does not end at the end "
            f"of the atoc region ({hex_addr(region.end)})"
        )
