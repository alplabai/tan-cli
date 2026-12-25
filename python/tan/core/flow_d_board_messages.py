# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when J-Link met another board in the write session, or could not connect to
the core before it (tan-cli#1693), or to its watchdog. Pure. `flow_d_messages` has the rest."""
from __future__ import annotations

from tan.core import watchdog
from tan.core.flow_d_messages import (
    FLOW_D, NO_JLINK_RUNS, _MAY_BE_INCOMPLETE, _contact, _fails_too, Wording,
)


def written_to_another_chip(
    known: str, seen: str, *, nothing: bool, may_run: bool, folder: str | None, log: str | None,
    words: Wording = FLOW_D,
) -> str:
    """The write session read the chip ID `seen`, and the check before it `known`. `nothing`: J-Link
    stopped before it wrote. `folder`: the data beside the images, from the board with `known`."""
    both = f"the check before the write read the chip ID {known}, but the write session read {seen}"
    if nothing and not may_run:
        said = f"{words.nothing}: {both}. Another board is connected now."
    else:
        said = (f"{both[0].upper()}{both[1:]}. The write may have gone to another board, which can "
                "now hold an incomplete or a wrong program.")
    if may_run:
        said += f" J-Link may still be writing: wait until {NO_JLINK_RUNS}."
    said += (" Do not run the command again yet. Keep the board switched on, and check which board is "
             "connected to the probe.")
    if not nothing or may_run:
        said += f" If it is not the board for this project, {_contact(log)}."
    if folder:
        said += (f" The data in {folder} is from the board with the ID {known}: do not write it to "
                 "another one.")
    return said


def watchdog_refused(words: Wording, said: str, earlier: str | None = None, off: bool = False) -> str:
    """The write session stopped at the watchdog of the old program (tan-cli#1754). `said`, `off`: as
    in `watchdog.cannot`. `earlier`: as in `core_unreachable`; that board must stay switched on."""
    why = f"{watchdog.cannot(said, off)}, so {words.wrote_nothing}."
    if earlier:
        return f"{_MAY_BE_INCOMPLETE} {why} Run the same command again. {_fails_too(earlier)}"
    return f"{why} {watchdog.SWITCH_OFF}"


#: How tan tells two boards apart.
PROBE, CHIP = "on the J-Link probe with the serial number", "with the chip ID"


def another_board_after(what: str, before: str, now: str, *, good: bool, start: bool) -> str:
    """A check after the write met another board. `what`: `PROBE` or `CHIP`. `good`: J-Link reported a
    good write. `start`: it was the check whether the new program started."""
    boards = f"the board {what} {before}, but now the board {what} {now} is connected"
    if not good:
        return (
            f"The write failed on {boards}, so tan could not read the first one. It may hold an incomplete "
            "program: keep it switched on, connect the probe to it again, and run the same command again.")
    left = ("did not check whether the new program started on the first one" if start else
            "could not compare the first one with the new data")
    return (
        f"J-Link reported a good write on {boards}, so tan {left}. This is no reason to flash the first one "
        "again. Check which board is connected before you run another command.")


def core_unreachable(
    words: Wording, device: str | None, transcript: str | None, earlier: str | None = None,
) -> str:
    """The chip answers, but J-Link could not connect to the core. `device`: `jlink_flash_device`, which
    J-Link used. `earlier`: the folder with the data from before an earlier flash that is open."""
    head = f"{_MAY_BE_INCOMPLETE} " if earlier else ""
    used = f" with the device {device}" if device else ""
    return (
        f"{head}J-Link could not connect to the core{used}, so {words.wrote_nothing}. Check that this "
        "is the part on your board: it is flash_args.jlink_flash_device in build/system-manifest.yaml, "
        "and `tan build` takes it from the alp-sdk metadata of the module in board.yaml (som.sku). "
        "Correct the module there and build again. If it is right, "
        + (f"run the same command again. {_fails_too(earlier)}" if earlier else
           f"keep the board switched on and {_contact(transcript)}."))
