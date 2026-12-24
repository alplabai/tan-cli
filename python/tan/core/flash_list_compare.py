# SPDX-License-Identifier: Apache-2.0
"""The write session compares the boot list (ATOC) with the bytes that tan read (tan-cli#1712): what
a second read says after that check failed, and the words for it. Pure.

The check needs bytes, not a good list. What tan read completely behind a proven halt is compared,
also when it is damaged or blank: other bytes mean that tan decided about something else. Without
such bytes there is nothing to compare, and the write goes on as without this check."""
from __future__ import annotations

import re
from collections.abc import Mapping

from tan.core import flow_d_messages as messages
from tan.core.atoc_table import OK
from tan.core.flash_backup import list_file
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.flow_d_sectors import last_step
from tan.core.sector_pad import ERASE_BLOCK_BYTES

Sectors = Mapping[int, bytes]
_FILE = re.compile(r"\batoc-[0-9A-F]{8}\.bin\"? 0x")
_ERASED = b"\xff" * ERASE_BLOCK_BYTES
WHAT = "The boot list on the board"


def what_changed(transcript: str) -> str:
    """The subject for the message, from the check at which J-Link stopped."""
    return WHAT if _FILE.search(last_step(transcript)[0]) else messages.BESIDE


def erased(before: Sectors, now: Sectors) -> list[int]:
    """The addresses of the aligned blocks that are 0xFF now and were not."""
    return [
        base + at for base in sorted(before.keys() & now.keys())
        for at in range(0, SECTOR_BYTES, ERASE_BLOCK_BYTES)
        if now[base][at : at + ERASE_BLOCK_BYTES] == _ERASED
        and before[base][at : at + ERASE_BLOCK_BYTES] != _ERASED]


def second_read_trouble(
    before: Sectors, now: Sectors, state: str, beside_changed: bool, folder: str,
) -> str | None:
    """Why the second round must stop, or `None`. `before` and `now`: the sectors of the list in both
    rounds. `state`: what the new ones say; a good list was not left behind by a write that was cut
    off. `beside_changed`: the data beside the images did, which explains the failed check."""
    if not before:
        return None
    if not now:
        return None if beside_changed else messages.second_read_failed(
            "J-Link did not read all of it", folder, False, WHAT)
    blocks = [] if state == OK else erased(before, now)
    if not blocks:
        return None
    file = list_file(blocks[0] - blocks[0] % SECTOR_BYTES)
    return (
        f"{len(blocks) * ERASE_BLOCK_BYTES} bytes of the boot list became 0xFF after tan had read "
        f"it, the first at {hex_addr(blocks[0])}. J-Link may have started a write that its output "
        "does not show, so tan stopped, and the board may not start any more. The boot list from "
        f"before is in {folder} ({file}). Keep the board switched on, and contact Alp Lab support "
        "with that folder.")
