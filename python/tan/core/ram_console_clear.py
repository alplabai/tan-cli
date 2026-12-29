# SPDX-License-Identifier: Apache-2.0
"""The RAM console is cleared before a `tan flash --ram --ram-console` start, so that its text is from
the new program (tan-cli#1693). Pure: no IO.

RAM keeps the text of the last program until the power goes off. Zephyr's start code clears
`ram_console_buf` only when it is in `.bss`, and only when the core comes that far. A buffer in a memory
region of its own (`zephyr,ram-console`) or in an image with `CONFIG_SKIP_BSS_CLEAR` is never cleared.
Then even a program that prints leaves the end of the old text behind its own.

So the load session writes zeros there while the core is halted, and reads them back. Only that proves
that the text is new."""
from __future__ import annotations

from tan.core.ram_run import RamImage, RamRunError, read_back


def spans(image: RamImage) -> list[tuple[int, int]]:
    """`(address, size)` of the RAM console without the part that the load itself writes: zeros there
    would damage the program, and the old text is gone there anyway. Nothing when the ELF names no size:
    zeros could hit other data then."""
    if image.console is None or not image.console_sized:
        return []
    start, end = image.console[0], sum(image.console)
    low, high = image.base, image.base + image.size
    parts = ((start, min(end, low)), (max(start, high), end))
    return [(a, b - a) for a, b in parts if a < b]


def proven(transcript: str, image: RamImage) -> bool:
    """The load session read zeros back from all of `spans` before the start. `transcript` is J-Link's
    own output of a load session that counts as good."""
    cleared = [(address, size) for _, address, size in image.clears]
    if image.console is None or not image.console_sized or spans(image) != cleared:
        return False
    before = transcript.partition("J-Link>setpc ")[0]
    try:
        return not any(any(read_back(before, address, size)) for _, address, size in image.clears)
    except RamRunError:  # a part was not read
        return False
