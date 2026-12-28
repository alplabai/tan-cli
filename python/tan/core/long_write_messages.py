# SPDX-License-Identifier: Apache-2.0
"""What tan says about a write by a program that is not J-Link, such as `dd` or `west flash`
(tan-cli#1739). Pure. The texts about J-Link are in `flow_d_messages`."""
from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

#: The progress line that `dd status=progress` draws again and again. In another language it can look
#: different; then tan names no amount.
_DD_BYTES = re.compile(r"[\r\n] *(\d+) bytes")


@dataclass(frozen=True)
class Job:
    """`device`: the block device on this PC; `None` for a board. `remote`: `program` is only the
    connection to a command that runs on the board."""

    program: str
    device: str | None = None
    remote: bool = False

    @property
    def place(self) -> str:
        return self.device or "the board"


def job(argv: Sequence[str]) -> Job:
    """`argv`: the program that writes, for a pipeline the last one."""
    name = os.path.basename(argv[0])
    name = name[:-4] if name.lower().endswith(".exe") else name
    if name == "dd":
        return Job(name, next((a[3:] for a in argv[1:] if a.startswith("of=")), None))
    if name == "bmaptool" and len(argv) > 3:
        return Job(name, argv[-1])
    if name == "west" and len(argv) > 1:
        return Job(f"{name} {argv[1]}")
    return Job(name, remote=name == "ssh")


def written(what: Job, said: str) -> int | None:
    """The bytes that `dd` has written by its own count. `said`: the end of its output."""
    found = _DD_BYTES.findall(said) if what.program == "dd" else []
    return int(found[-1]) if found else None


def still_running(what: Job, seconds: float, amount: int | None) -> str:
    minutes = max(1, int(seconds // 60))
    for_now = f"for more than {minutes} minute{'' if minutes == 1 else 's'}"
    if what.device:
        so_far = f" ({amount} bytes so far)" if amount is not None else ""
        does = f"`{what.program}` has been writing to {what.device} {for_now}{so_far}"
    elif what.remote:
        does = f"the command that writes the flash of the board has been running {for_now}"
    else:
        does = f"`{what.program}` has been running {for_now} and may be writing to the board"
    return (
        f"tan: {does}. tan has no time limit for it. Ctrl-C stops it, and {what.place} may then be "
        "incomplete.")


def waits_for(what: Job, program: str, seconds: float) -> str:
    """`what` has ended, and `program`, which gave it the data, has not."""
    minutes = max(1, int(seconds // 60))
    return (
        f"tan: `{what.program}` has ended, and tan has been waiting for `{program}` for more than {minutes} "
        f"minute{'' if minutes == 1 else 's'}. If it does not end by itself, tan ends it.")


def interrupted(
    what: Job, running: Sequence[str] = (), apart: Sequence[str] = (), unseen: bool = False,
    after: str = "",
) -> str:
    """The write was cut off. `running`: the programs that tan could not end. `apart`: those that it did
    not try to end. `unseen`: tan cannot see what the program started. `after`: `what` had ended well, and
    tan was waiting for this program."""
    if what.remote:
        return (
            "The connection to the board was ended during the write, and the command on the board may "
            "still be running, so the flash of the board may hold an incomplete image. Do not reboot "
            "the board: wait until no `flash_erase` or `mtd_debug` runs on it, then run the same "
            "command again.")
    holds = f"{what.place} may hold an incomplete {'image' if what.device else 'program'}"
    if running:
        head = (
            f"The write was interrupted, but {' and '.join(running)} did not end and may still be writing, "
            f"so {holds}. Wait until ")
        if not apart:
            return f"{head}it has ended, then run the same command again."
        return (
            f"{head}that has ended. tan did not stop {' and '.join(apart)}, which it started and which may "
            f"still be writing too: wait until no such program writes to {what.place}. Then run the same "
            "command again.")
    if after:
        return (
            f"`{what.program}` had ended, but `{after}` was stopped before its end, so tan cannot tell "
            f"whether the image on {what.place} is complete. Do not start a board from it: run the same "
            "command again and let it finish.")
    if what.device:
        return (
            f"`{what.program}` was stopped before the write was complete, so {holds}. Do not start a "
            "board from it: run the same command again and let it finish.")
    head = f"`{what.program}` was stopped before its end, so {holds}. "
    again = "then run the same command again and let it finish."
    if apart:
        return (
            f"{head}tan did not stop {' and '.join(apart)}, which it started and which may still be "
            "writing. Keep the board switched on, wait until no such program writes to the board, "
            f"{again}")
    if unseen:
        return (
            f"{head}tan cannot see whether a program that it started is still writing to the board. Keep "
            f"the board switched on, make sure that no such program runs, {again}")
    return f"{head}Keep the board switched on, run the same command again and let it finish."


def not_cut(what: Job | None, started: bool) -> str:
    """The signal came when no program of the write ran."""
    if what is None or not started:
        return "The program for the write was not started."
    return f"`{what.program}` had ended before that."


def told_to_end(name: str, text: str = "") -> str:
    """tan got the signal `name`. `text`: from `interrupted` or `not_cut`."""
    return f"tan was told to end ({name}) and started no other entry.{text and ' '}{text}"
