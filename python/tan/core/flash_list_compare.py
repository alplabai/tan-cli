# SPDX-License-Identifier: Apache-2.0
"""The write session compares the boot list (ATOC) with the bytes that tan read (tan-cli#1712): what
a second read says after that check failed, and the words for it. Pure.

The check needs bytes, not a good list. What tan read completely behind a proven halt is compared,
also when it is damaged or blank: other bytes mean that tan decided about something else. Without
such bytes there is nothing to compare, and the write goes on as without this check. The same when
two reads gave different bytes: then nobody knows what the board has."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from tan.core import flow_d_messages as messages
from tan.core.atoc_table import OK
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.flow_d_sectors import last_step
from tan.core.sector_pad import ERASE_BLOCK_BYTES, SectorImage

Sectors = Mapping[int, bytes]
#: What the reads of one round gave for each sector: one entry, or two that are not the same.
Reads = Mapping[int, Sequence[bytes]]
_FILE = re.compile(r"\batoc-[0-9A-F]{8}\.bin\"? 0x")
_ERASED = b"\xff" * ERASE_BLOCK_BYTES
WHAT = "The boot list on the board"


def what_changed(transcript: str) -> str:
    """The subject for the message, from the check at which J-Link stopped."""
    return WHAT if _FILE.search(last_step(transcript)[0]) else messages.BESIDE


def erased(before: Reads, now: Sectors) -> list[int]:
    """The addresses of the aligned blocks that are 0xFF now and were not in any read before."""
    return [
        base + at for base in sorted(before.keys() & now.keys())
        for at in range(0, SECTOR_BYTES, ERASE_BLOCK_BYTES)
        if now[base][at : at + ERASE_BLOCK_BYTES] == _ERASED
        and all(read[at : at + ERASE_BLOCK_BYTES] != _ERASED for read in before[base])]


def written(before: Reads, now: Sectors, planned: Sequence[SectorImage]) -> list[int]:
    """The sectors that hold now what the first round was going to write there, and did not in any
    read before. The same program again does not count: its sectors were like that already. Only the
    bytes of the image itself count: a program can change its data beside them at any time."""
    out = []
    for image in planned:
        for base in range(image.address, image.address + len(image.data), SECTOR_BYTES):
            if base not in before or base not in now:
                continue
            low, high = max(image.region.address, base), min(image.region.end, base + SECTOR_BYTES)
            new, part = image.data[low - image.address : high - image.address], slice(
                low - base, high - base)
            if now[base][part] == new and all(read[part] != new for read in before[base]):
                out.append(base)
    return sorted(out)


def written_message(sectors: Sequence[int], folder: str) -> str:
    where = ", ".join(hex_addr(base) for base in sectors)
    return (
        f"The board now holds at {where} what this run was going to write there, and it did not when "
        "tan read it first. J-Link may have started the write although its output does not show it, "
        "so tan stopped, and the board may hold an incomplete program. "
        f"{messages.again(folder)}")


def second_read_trouble(
    before: Reads, now: Sectors, state: str | None, explained: bool, folder: str,
) -> str | None:
    """Why the second round must stop, or `None`. `now`: the sectors of the list that were read
    again. `state`: what they say, `None` when one is missing; a good list was not left behind by a
    write that was cut off. `explained`: something else than the list explains the failed check."""
    blocks = [] if state == OK else erased(before, now)
    if blocks:
        return (
            f"{len(blocks) * ERASE_BLOCK_BYTES} bytes of the boot list became 0xFF after tan had "
            f"read it, the first at {hex_addr(blocks[0])}. J-Link may have started a write that its "
            "output does not show, so tan stopped, and the board may not start any more. What tan "
            f"saved before is in {folder}. Keep the board switched on, and contact Alp Lab support "
            "with that folder.")
    if state is None and not explained:
        return messages.second_read_failed("J-Link did not read all of it", folder, False, WHAT)
    return None
