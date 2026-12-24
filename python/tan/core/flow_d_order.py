# SPDX-License-Identifier: Apache-2.0
"""The order in which one Flow D write session writes its programs (tan-cli#1712). Pure.

A power cut in the middle of a write is worst while the board's boot list names a program that is
only half there. So the programs come first that go to a place which nothing on the board uses:
until the others are written, the board can still start as before. The boot package is always last,
because the new list must not name a program that is not there yet."""
from __future__ import annotations

from collections.abc import Sequence

from tan.core.atoc_decision import Span
from tan.core.atoc_table import OK, AtocTable
from tan.core.flash_plan import commander_path
from tan.core.flow_d_sectors import Swap
from tan.core.sector_pad import whole_sectors


def used_spans(table: AtocTable) -> list[Span] | None:
    """What the board's list uses: its own package and every program that it names. `None` when it is
    not known."""
    if table.state != OK or table.package_start is None or table.package_size is None:
        return None
    return [(table.package_start, table.package_start + table.package_size),
            *((e.image_address, e.image_end) for e in table.entries)]


def new_places_first(script: str, swaps: Sequence[Swap], used: Sequence[Span] | None) -> str:
    """`script` with the `loadbin` lines of those programs in front whose whole sectors nothing on
    the board uses. Everything else keeps its place. `swaps`: the images; the one of the boot
    package has the name `atoc`. Without `used` nothing changes."""
    if used is None:
        return script
    new = {}
    for swap in swaps:
        low, high = whole_sectors(swap.region)
        new[f"loadbin {commander_path(swap.path)} {swap.address}, noreset"] = (
            swap.region.name != "atoc" and not any(a < high and low < b for a, b in used))
    lines = script.splitlines()
    places = [n for n, line in enumerate(lines) if line in new]
    ordered = sorted((lines[n] for n in places), key=lambda line: not new[line])
    for n, line in zip(places, ordered):
        lines[n] = line
    return "\n".join(lines) + "\n"
