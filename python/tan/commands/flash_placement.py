# SPDX-License-Identifier: Apache-2.0
"""Where the images of a Flow D entry go: checked before anything is written, in a dry run too.

J-Link rewrites whole 16 KiB sectors, so an image must not share one with another image or with a
resident program (tan-cli#1343), and its sectors must lie in the MRAM (tan-cli#1712)."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tan.commands import flash_raw
from tan.core import flow_d_messages as messages
from tan.core.atoc_replacement import resident_regions
from tan.core.flash_plan import FLOW_D_METHOD, FlashPlanError
from tan.core.flow_d_report import SectorOverlapError, find_overlaps, hex_addr
from tan.core.raw_write import RawError
from tan.core.sector_pad import Region, whole_sectors

OUTSIDE_MRAM = "flash.write-outside-mram"


class OutsideMramError(FlashPlanError):
    """An image, or the rest of its sectors, is not in the MRAM of the module."""

    code = OUTSIDE_MRAM


def mram_window(ctx: Any) -> tuple[int, int] | None:
    """`(first, end)` of the MRAM, from the same metadata as for `--raw`. `None`: not known."""
    try:
        base, size = flash_raw._mram_window(ctx)
    except RawError:
        return None
    return base, base + size


def check(
    ctx: Any, entry_id: str, flash_args: Any, writes: list[dict[str, Any]],
    keeps_place: Callable[[str, int, int | None], bool],
) -> None:
    """Raises `SectorOverlapError` or `OutsideMramError`. `keeps_place`: from
    `flash_package_names.keeps_place`."""
    # A resident region that starts exactly where a write does IS that write's predecessor and is
    # REPLACED by it, whatever its name (the bench's `ALP-HE@0x80010000` vs tan's `m55_he`).
    write_starts = {int(w["address"], 16) for w in writes if w.get("address")}
    overlaps = find_overlaps(writes, [
        (name, address, size) for name, address, size in (resident_regions(flash_args) or ())
        if address is not None and address not in write_starts
        and keeps_place(name, address, size)])
    refusing = f"{FLOW_D_METHOD}[{entry_id}]: refusing -- "
    if overlaps:
        raise SectorOverlapError(
            refusing + "; ".join(overlaps)
            + ". The loader rewrites whole 16 KiB sectors and fills the rest with 0xFF, so these "
            "writes would erase each other. Move the app or the ATOC, or fix "
            "flash_args.slot0_load_address / atoc_address.")
    window = mram_window(ctx)
    outside = [] if window is None else [
        text for w in writes if w.get("address") and (text := _outside(w, *window))]
    if window is not None and outside:
        raise OutsideMramError(
            refusing + messages.outside_mram(outside, hex_addr(window[0]), hex_addr(window[1])))


def _outside(write: dict[str, Any], first: int, end: int) -> str | None:
    """The size is not known when the file cannot be read yet; the address still counts."""
    region = Region(write["name"], int(write["address"], 16), write.get("size") or 1)
    low, high = whole_sectors(region)
    if first <= low and high <= end:
        return None
    return f"{region.name} at {hex_addr(region.address)}-{hex_addr(region.end)}"
