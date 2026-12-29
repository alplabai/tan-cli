# SPDX-License-Identifier: Apache-2.0
"""What tan says when another command or an earlier J-Link uses the probe (tan-cli#1731)."""
from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Sequence

from tan.core.flash_backup import Holder
from tan.core.flow_d_messages import FLOW_D, _nothing, end_a_hanging_one, session_runs
from tan.core.jlink_probe import canon_serial
from tan.core.jlink_words import Rerun, Words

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


def for_west(text: str) -> str:
    """The same for a `west flash`, which takes no `--probe-serial` from tan."""
    return text.replace(CAN_TELL, (
        " `west` chooses the probe by itself, so tan cannot tell them apart: wait for that end also when it "
        "is another board."))


def _probe_of(serial: str | None) -> str:
    """`serial`: of the probe of the other write, when this command does not know its own."""
    return f" That write used the J-Link probe with the serial number {serial}.{CAN_TELL}" if serial else ""


def waits_for_earlier(programs: Sequence[str]) -> str:
    """`programs`: none when tan cannot tie the J-Link that runs to the earlier session."""
    what = (f"The J-Link of an earlier session still runs: {', '.join(programs)}." if programs else
            "A J-Link still runs on this PC, perhaps the one of an earlier tan.")
    return f"{what} tan waits a few seconds for its end."


def waits_for_missing(serial: str, usb_path: str, broken: bool, limit_s: float) -> str:
    """The probe of an earlier J-Link is not on USB, so tan does not choose one yet. An empty name is one
    that tan does not know."""
    names = _named((serial, usb_path))
    which = f"The J-Link probe {names}" if names else "Perhaps a J-Link probe"
    why = ("An earlier J-Link was stopped or crashed" if broken else
           "tan did not see how an earlier J-Link ended")
    return (f"{which} is not on USB now. {why}, so the probe can be restarting. tan waits up to "
            f"{limit_s:.0f} s until it is back.")


def _named(names: tuple[str, str]) -> str:
    serial, usb_path = names
    return " ".join(([f"at USB path {usb_path}"] if usb_path else [])
                    + ([f"with serial {serial}"] if serial else []))


def _not_back(missing: tuple[str, str], other: tuple[str, str]) -> tuple[str, str]:
    """What is wrong, and the name of the probe that is there. With one serial number for both, it can also be
    the same probe at another USB port."""
    if missing[0] and canon_serial(missing[0]) == canon_serial(other[0]):
        return (f"The J-Link probe with serial {missing[0]}, which an earlier command used, is not at USB path "
                f"{missing[1]} any more", f"the one with this serial at USB path {other[1]}")
    return (f"The J-Link probe {_named(missing)}, which an earlier command used, has not come back to USB",
            f"the one {_named(other)}")


def takes_another(missing: tuple[str, str], other: tuple[str, str]) -> str:
    """For a command that only reads. `missing`, `other`: the serial number and the USB path."""
    wrong, there = _not_back(missing, other)
    return f"{wrong}, so tan takes {there}. It can be on another board."


def another_is_there(
    missing: tuple[str, str], other: tuple[str, str], west_min: int = 0, forgets: str | None = None,
) -> Words:
    """The refusal of a command that writes, resets or loads. `west_min`: for a `west flash`, which takes no
    option from tan, the minutes after which tan does not look for the first one any more. `forgets`: the
    folder in which tan cannot note this stop, so that no time ends it."""
    wrong, there = _not_back(missing, other)
    first = "Connect the first one again and run the command again, or"
    if west_min and forgets:
        step = (f"{FLOW_D.nothing}. {first} make the folder {forgets} writable: tan cannot note this stop there, "
                "so it stops `west` each time.")
    elif west_min:  # an earlier entry can have written
        step = (f"{FLOW_D.nothing}. {first}, if the one that is there is right, run it again in {west_min} "
                "minutes.")
    else:  # a serial number that both have, or that tan does not know, does not tell them apart
        apart = missing[0] and canon_serial(missing[0]) != canon_serial(other[0])
        option = f"--probe-serial {other[0]}" if apart else f"--probe-usb-path {other[1]}"
        step = f"Nothing was written. {first} choose the one that is there with {option}."
    return Words(f"{wrong}, and {there} can be on another board.", Rerun(f" {step}"))


def earlier_runs(
    programs: Sequence[str], reads: bool, may_end: bool = True, log: str | None = None,
    has_jlink: bool = False,
) -> str:
    """`programs`: of that very session. `reads`: it does not write the flash. `may_end`: they are
    J-Link itself or what tan started, and not something else that J-Link's script left. `log`: the
    output of a session that reads after a write that is not proven good, or of a `west flash`.
    `has_jlink`: J-Link itself is one of them."""
    who = "The J-Link of an earlier session" if may_end or has_jlink else (
        "A program that was started with the J-Link of an earlier session")
    if log and reads:
        return _nothing(f"{who} still runs: {', '.join(programs)}") + (
            " It only reads, but the write before it is not known to be good, and its end can reset the "
            "board. So keep the board switched on, do not end it, and run the same command again when it "
            f"has ended. Its output: {log}. {end_a_hanging_one('')}")
    return _nothing(f"{who} still runs: {', '.join(programs)}") + (
        " It may be writing, so do not end it while it works. Run the same command again when it has ended. "
        f"Its output: {log}. {end_a_hanging_one('')}" if log else
        " It may be writing, so do not end it. Run the same command again when it has ended."
        if not reads else
        " It only reads, so wait for its end or end it yourself, then run the same command again."
        if may_end else
        " It only reads, so wait for its end, then run the same command again. End a program of this list "
        "yourself only if no other work needs it."
        if has_jlink else
        " It may still use the probe. If no other work needs it, you may end it. Run the same command "
        "again when it has ended.")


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


def ended_id(name: str) -> str:
    """The ID of one session for `--jlink-ended`. `name`: of its folder, or its run ID."""
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]


def ended_command(
    names: tuple[str | None, str | None], sessions: Sequence[str], jlink: str | None = None,
) -> str:
    """`names`: the serial number and the USB path of the probe of this command. `jlink`: its J-Link
    program, when tan does not take that one by itself."""
    options = [
        *([f"--jlink {_quoted(jlink)}"] if jlink else []),
        *([f"--probe-serial {names[0]}"] if names[0] else []),
        *([f"--probe-usb-path {names[1]}"] if names[1] else []),
        *(f"--jlink-ended {ended_id(name)}" for name in sessions)]
    return f"`tan probe identify {' '.join(options)}`"


def _quoted(path: str) -> str:
    """In double quotes. On Windows PowerShell still replaces `$name` and cmd `%name%` in it: no quoting
    suits both."""
    return f'"{path}"' if os.name == "nt" else '"' + re.sub(r'([\\"$`])', r"\\\1", path) + '"'


def write_unknown(folder: str, command: str, serial: str | None = None) -> str:
    """tan was killed during a write, and nothing on this PC shows whether its J-Link has ended."""
    return (f"An earlier `tan flash` did not end properly, and tan cannot see whether its J-Link still "
            f"writes, so {STARTED_NOTHING}. Keep the board switched on, check that no J-Link runs on this PC "
            "and on the PC with the probe, then run "
            f"{command} and after it the same command again. "
            f"The folder of that write is {folder}.{_probe_of(serial)}")


def read_unknown(command: str, folders: Sequence[str], reads: bool = True) -> str:
    """Nothing on this PC shows whether the J-Link of a read after a write that is not proven good has
    ended, for example behind a wrapper with ssh. `reads`: `False` for a `west flash`."""
    return _nothing("tan cannot see whether the J-Link of an earlier session has ended") + (
        " It only reads, but the write before it is not known to be good, and its end can reset the board. "
        if reads else " It may still be writing. ") + (
        "So keep the board switched on and check that no J-Link runs on this PC and on the PC with the probe. "
        "If one runs there, do not end it, and wait for its end. Then run "
        f"{command} and after it the same command again. Files of that session: {', '.join(folders)}.")


def write_perhaps_runs(folder: str, serial: str | None = None) -> str:
    """As before, but a J-Link runs on this PC."""
    return (f"An earlier `tan flash` did not end properly, and a J-Link runs on this PC that can be the one "
            f"of it, so {STARTED_NOTHING}. Do not end it, because it may be writing: keep the board switched "
            "on and run the same command again when it has ended. The folder of that write is "
            f"{folder}.{_probe_of(serial)}")


def if_another(command: str, read: bool) -> str:
    """After `some_jlink_runs`. `read`: all these sessions only read; nobody may guess about a write."""
    return (f" If you know that it is another one, run {command} and then the same "
            "command again.") if read else ""


def cleared(wanted: str, kind: str, folder: str) -> str:
    what = ("the interrupted flash in" if kind == "write" else "the session of")
    kept = (" That flash stays open: the next `tan flash` still compares the board with the saved data."
            if kind == "write" else "")
    return f"tan notes that the J-Link of {what} {folder} has ended, as you say (ID {wanted}).{kept}"


def not_found(wanted: str) -> str:
    return f"No session with the ID {wanted} waits for `--jlink-ended`, so tan changed nothing for it."


def not_cleared(why: str) -> str:
    return (f"tan cannot note that this J-Link has ended ({why}), so {STARTED_NOTHING}. Correct that and run "
            "the same command again.")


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


def earlier_unknown(command: str) -> str:
    """`command`: `ended_command`."""
    return ("an earlier `tan flash` did not end properly and tan cannot see whether its J-Link still writes "
            f"(when you have checked that it has ended, run {command})")


def works_now(holder: Holder) -> str:
    return f"`{holder.command}` (PID {holder.pid}) works now"


def version_skipped(why: str) -> str:
    return (f"The J-Link version was not read, because {why}, and tan starts no J-Link beside a write. Run "
            "`tan doctor` again when it has ended.")
