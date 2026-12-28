# SPDX-License-Identifier: Apache-2.0
"""The files of whole sectors that a Flow D write gives to J-Link (`flash_sector_guard`), and the preview
of that write for `plan`."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tan.commands import flash_watchdog
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import hex_addr
from tan.core.flow_d_sectors import Swap, whole_sector_script
from tan.core.sector_pad import Region, edge_sectors, whole_sectors


def regions_of(writes: list[dict[str, Any]]) -> list[Region]:
    return [Region(w["name"], int(w["address"], 16), w["size"]) for w in writes]


def swaps_of(writes: list[dict[str, Any]], folder: str) -> list[Swap]:
    return [
        Swap(w["path"], w["address"], r, sector_file(folder, "new", whole_sectors(r)[0]))
        for w, r in zip(writes, regions_of(writes))
    ]


def sector_file(folder: str, kind: str, address: int) -> str:
    return os.path.join(folder, f"{kind}-{address:08X}.bin")


def what_arrived(path: str) -> bytes:
    """What J-Link read into the file `path`."""
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def preview(ctx: Any, script: str, writes: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """The write script and the whole sectors for `plan`, without any file or J-Link. The file
    names are placeholders. Unchanged when an image cannot be read yet."""
    if not writes or not all(w.get("size") for w in writes):
        return script, []
    regions, sectors = regions_of(writes), []
    try:
        old = [(base, sector_file("tan-sectors", "old", base)) for base in edge_sectors(regions)]
        padded = whole_sector_script(script, swaps_of(writes, "tan-sectors"), old)
    except FlashPlanError:  # the real run refuses it
        return script, []
    for region in regions:
        low, high = whole_sectors(region)
        sectors.append({
            "name": region.name, "first": hex_addr(low), "end": hex_addr(high),
            "keptBytes": high - low - region.size})
    return flash_watchdog.previewed(ctx, padded, "tan-sectors"), sectors
