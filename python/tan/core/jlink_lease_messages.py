# SPDX-License-Identifier: Apache-2.0
"""What tan says when another command or an earlier J-Link uses the probe (tan-cli#1731)."""
from __future__ import annotations

from tan.core.flash_backup import Holder
from tan.core.flow_d_messages import FLOW_D

#: For the commands that do not write the flash, in place of `FLOW_D.wrote_nothing`.
STARTED_NOTHING = "tan started no J-Link"

#: How the other command can have the probe of this one.
SAME_PROBE, SAME_SERIAL, UNNAMED_PROBE, WE_UNNAMED = (
    "uses the same J-Link probe",
    "uses a J-Link probe with the same serial number",
    "works without a name for its J-Link probe, which can be this one",
    "uses a J-Link probe, and this command does not know whether it has the same one")


def _who(holder: Holder | None) -> str:
    return "Another tan command" if holder is None else (
        f"Another tan command, `{holder.command}` (PID {holder.pid}),")


def busy(holder: Holder | None, how: str = SAME_PROBE, nothing: str = STARTED_NOTHING) -> str:
    """`holder`: `None` when tan cannot tell which command it is."""
    name = " With `--probe-serial`, tan can tell them apart." if how == WE_UNNAMED else ""
    end = (" It has loaded its program and only reads now, so you can also end it with Ctrl-C."
           if holder is not None and holder.only_reads else "")
    return (f"{_who(holder)} {how}, so {nothing}. Wait until it has ended and run the same command "
            f"again.{end}{name}")


def waits(holder: Holder | None, limit_s: float) -> str:
    return f"{_who(holder)} uses the J-Link probe. tan waits up to {limit_s:.0f} s for its end."


def for_a_reader(text: str) -> str:
    """A message about an earlier J-Link that was made for `tan flash`."""
    return text.replace(FLOW_D.wrote_nothing, STARTED_NOTHING)


def write_runs(folder: str) -> str:
    return (f"The J-Link of an earlier `tan flash` still runs, so {STARTED_NOTHING}. It may be "
            "writing: keep the board and the probe connected and switched on, and do not end it. "
            f"Run the same command again when it has ended. Its folder is {folder}.")


def write_unknown(folder: str) -> str:
    """tan was killed during a write, and nothing on this PC shows whether its J-Link has ended."""
    return (f"An earlier `tan flash` did not end properly, and tan cannot see whether its J-Link still "
            f"writes, so {STARTED_NOTHING}. Keep the board switched on, and run that `tan flash` "
            f"again: it asks whether J-Link has ended. The folder of that write is {folder}.")


def no_lock(why: str) -> str:
    return (f"tan cannot see whether another tan command uses the J-Link probe ({why}). It goes on. Do "
            "not flash the board at the same time.")


def version_skipped(who: str) -> str:
    return (f"The J-Link version was not read, because {who} works now and tan starts no J-Link beside "
            "it. Run `tan doctor` again when it has ended.")
