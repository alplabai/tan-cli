# SPDX-License-Identifier: Apache-2.0
"""What tan tells the user when J-Link met another board in the write session, or could not connect to
the core before it (tan-cli#1693), or to its watchdog. Pure. `flow_d_messages` has the rest."""
from __future__ import annotations

from tan.core import jlink_session as js
from tan.core import watchdog
from tan.core.flow_d_messages import (
    FLOW_D, NO_JLINK_RUNS, _MAY_BE_INCOMPLETE, _contact, _fails_too, Wording, wrong_chip,
)
from tan.core.jlink_output import JlinkFacts
from tan.core.jlink_session import Cause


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


def wrong_chip_in_probe(expected: str, actual: str, why: str | None) -> str:
    """`tan probe` read another chip ID. `why`: what names `expected` when no build does. That is always
    the ID of the E1M AEN boards, and there may be no project."""
    if why is None:
        said = wrong_chip(expected, actual)
        return f"{said[0].upper()}{said[1:]}"
    return (
        f"The connected chip reports the ID {actual}, but tan expects {expected} ({why}). Check that an "
        f"E1M AEN board is connected; if several boards are connected, {js.CHOOSE_PROBE}.")


def watchdog_refused(words: Wording, why: str, earlier: str | None = None) -> str:
    """The write session stopped at the watchdog of the old program (tan-cli#1754). `why`:
    `watchdog.Found.why`. `earlier`: as in `core_unreachable`; that board must stay switched on."""
    why = f"{why}, so {words.wrote_nothing}."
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


_PROBE_CAUSES = (Cause.PROBE_BUSY, Cause.NO_PROBE, Cause.PROBE_LOST, Cause.PROBE_NOT_OPENED)


def no_access(
    words: Wording, facts: JlinkFacts, cause: Cause | None, said: str | None = None,
    earlier: str | None = None, tries: int = 1,
) -> str | None:
    """The sentences of every command when a check before the write failed because of the probe or the
    power of the board, else `None`. `cause`: of the failure. `said`: the words when those of the cause do
    not fit. `earlier`: as in `core_unreachable`; then nobody is told to unplug the probe. `tries`: as in
    `halt_refused`, which sends the user to the support after several on such a board."""
    if said is not None:
        pass
    elif cause is Cause.NO_TARGET_POWER:
        answered = facts.dpidr or facts.dp_ids or facts.attached is not None
        if answered or (earlier and tries > 1):  # a chip that answers has power, whatever VTref reads
            return None
        if earlier:
            return (
                f"{_MAY_BE_INCOMPLETE} The board has no power (target voltage {facts.volts:.1f} V), so "
                f"{words.wrote_nothing}. Check that the board is switched on and that the debug cable is "
                f"connected, and run the same command again. {_fails_too(earlier)}")
        said = js.no_power(facts)
    elif cause in _PROBE_CAUSES and not (earlier and cause is Cause.PROBE_NOT_OPENED):
        said = js.SENTENCES[cause]
    else:
        return None
    return f"{_MAY_BE_INCOMPLETE + ' ' if earlier else ''}{said} {words.nothing}."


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
