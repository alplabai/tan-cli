# SPDX-License-Identifier: Apache-2.0
"""What tan says when another command or an earlier J-Link uses the probe (tan-cli#1731)."""
from __future__ import annotations

from collections.abc import Sequence

from tan.core.flash_backup import Holder
from tan.core.flow_d_messages import FLOW_D, session_runs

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
    name = CAN_TELL if how == WE_UNNAMED else ""
    end = (" It has loaded its program and only reads now, so you can also end it with Ctrl-C."
           if holder is not None and holder.only_reads else "")
    return (f"{_who(holder)} {how}, so {nothing}. Wait until it has ended and run the same command "
            f"again.{end}{name}")


def waits(holder: Holder | None, limit_s: float) -> str:
    return f"{_who(holder)} uses the J-Link probe. tan waits up to {limit_s:.0f} s for its end."


def for_a_reader(text: str) -> str:
    """A message about an earlier J-Link that was made for `tan flash`."""
    return text.replace(FLOW_D.wrote_nothing, STARTED_NOTHING)


#: The way out for a user with several boards.
CAN_TELL = " With `--probe-serial`, tan can tell them apart."


def _probe_of(serial: str | None) -> str:
    """`serial`: of the probe of the other write, when this command does not know its own."""
    return f" That write used the J-Link probe with the serial number {serial}.{CAN_TELL}" if serial else ""


def write_runs(
    folder: str, programs: Sequence[str], log: str, over: bool, serial: str | None = None,
) -> str:
    """The session of a write whose tan has gone still runs. `over`: the write has provably ended, and
    only another program is left."""
    if over:
        return for_a_reader(session_runs(folder, programs, log, True)) + _probe_of(serial)
    who = f" ({', '.join(programs)})" if programs else ""
    return (f"The J-Link{who} of an earlier `tan flash` still runs, so {STARTED_NOTHING}. It may be "
            "writing: keep the board and the probe connected and switched on, and do not end it. "
            f"Run the same command again when it has ended. Its folder is {folder}.{_probe_of(serial)}")


def write_unknown(folder: str, serial: str | None = None) -> str:
    """tan was killed during a write, and nothing on this PC shows whether its J-Link has ended."""
    return (f"An earlier `tan flash` did not end properly, and tan cannot see whether its J-Link still "
            f"writes, so {STARTED_NOTHING}. Keep the board switched on, and run that `tan flash` "
            f"again: it asks whether J-Link has ended. The folder of that write is {folder}."
            f"{_probe_of(serial)}")


def damaged(records: Sequence[tuple[str, str]]) -> str:
    """`records`: each folder, and why tan cannot read it."""
    names = ", ".join(f"{folder} ({why})" for folder, why in records)
    these = "that folder" if len(records) == 1 else "these folders"
    return (f"tan cannot read what an earlier `tan flash` noted in {names}, so it cannot see whether that "
            "flash has ended. If a flash was interrupted, keep the board switched on and contact Alp Lab "
            f"support with {these}. If no flash was interrupted, move {these} to another place.")


def no_lock(why: str) -> str:
    return (f"tan cannot see whether another tan command uses the J-Link probe ({why}). It goes on. Do "
            "not flash the board at the same time.")


#: Why doctor does not start J-Link, for `version_skipped`.
EARLIER_RUNS = "the J-Link of an earlier `tan flash` still runs"
EARLIER_UNKNOWN = ("an earlier `tan flash` did not end properly and tan cannot see whether its J-Link "
                   "still writes")


def works_now(holder: Holder) -> str:
    return f"`{holder.command}` (PID {holder.pid}) works now"


def version_skipped(why: str) -> str:
    end = (" Run that `tan flash` again: it asks whether J-Link has ended." if why == EARLIER_UNKNOWN
           else " Run `tan doctor` again when it has ended.")
    return f"The J-Link version was not read, because {why}, and tan starts no J-Link beside a write.{end}"
