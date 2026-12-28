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


def interrupted(what: Job, running: Sequence[str] = ()) -> str:
    """The write was cut off. `running`: the programs that tan could not end."""
    if what.remote:
        return (
            "The connection to the board was ended during the write, and the command on the board may "
            "still be running, so the flash of the board may hold an incomplete image. Do not reboot "
            "the board: wait until no `flash_erase` or `mtd_debug` runs on it, then run the same "
            "command again.")
    holds = f"{what.place} may hold an incomplete {'image' if what.device else 'program'}"
    if running:
        return (
            f"The write was interrupted, but {' and '.join(running)} did not end and may still be "
            f"writing, so {holds}. Wait until it has ended, then run the same command again.")
    if what.device:
        return (
            f"`{what.program}` was stopped before the write was complete, so {holds}. Do not start a "
            "board from it: run the same command again and let it finish.")
    return (
        f"`{what.program}` was stopped before its end, so {holds}. Keep the board switched on, run the "
        "same command again and let it finish.")


def ended_before(what: Job) -> str:
    """The signal came when the program had already ended by itself."""
    return f"`{what.program}` had ended before that."


def told_to_end(name: str, text: str) -> str:
    """tan got the signal `name`. `text`: from `interrupted` or `ended_before`."""
    return f"tan was told to end ({name}) and started no other entry. {text}"
