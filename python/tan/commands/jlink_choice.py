# SPDX-License-Identifier: Apache-2.0
"""What tan says when it cannot tell which J-Link probe to use (tan-cli#1693), the same for every
command: a choice that was refused before any session, and a list of J-Link that does not show the
chosen probe alone. One sentence says what is wrong, one what to do."""
from __future__ import annotations

from typing import Any

from tan.core import jlink_session as js
from tan.core.jlink_lease_messages import another_is_there
from tan.core.jlink_probe import (
    CODE_AMBIGUOUS, CODE_CONFLICT, CODE_NOT_FOUND, HANDSHAKE_PREFIX, canon_serial, parse_handshakes,
    parse_show_emu_list,
)
from tan.core.jlink_session import Cause, Outcome
from tan.core.jlink_words import Rerun, Words

_CHOOSE = "choose one with --probe-usb-path and a J-Link wrapper that shows only that probe."


def _tell_apart(serial: str | None, wrapper: str) -> str:
    """What to do about probes with one serial number: `wrapper`, because J-Link opens a probe by its serial
    number only. Unplugging the others is easier, but one of them can be at a board with an incomplete
    program after an earlier flash that did not end well. After a write of this run, `flash_listing` says no
    second sentence at all."""
    from tan.commands.flash_old_records import may_be_open  # noqa: PLC0415 -- it imports the flash modules

    alone = f"{wrapper[0].upper()}{wrapper[1:]}"
    if may_be_open(serial, None):
        return Words(alone)
    return Words(Rerun(f"Unplug the others, or {wrapper}", alone))


def probes(found: Any) -> str:
    """`3-4.1 (serial 1), 3-4.2 (serial 2)` from a `probe_set`."""
    return ", ".join(f"{path} (serial {sn})" for path, sn in sorted(found or ())) or "none"


# ── a selection that refused, before any session ────────────────────────────


def selection_cause(selection: Any) -> Cause | None:
    """`None` when tan could not even list the USB devices: it does not know the reason."""
    if selection.refusal_code == CODE_AMBIGUOUS:
        return Cause.SEVERAL_PROBES
    known = selection.refusal_code == CODE_NOT_FOUND and selection.visible is not None
    return Cause.NO_PROBE if known else None


def selection_words(selection: Any, snapshot: Any) -> str:
    """The message for it."""
    found = f"Found: {probes(snapshot)}."
    if selection.missing is not None:
        return another_is_there(selection.missing, (selection.serial or "", selection.usb_path or ""))
    if selection.refusal_code == CODE_AMBIGUOUS:
        if selection.serial is not None:
            return Words(f"Several J-Link probes have the serial {selection.serial}. ",
                         _tell_apart(selection.serial, _CHOOSE), f" {found}")
        if len(serials := {serial for _path, serial in snapshot or ()}) == 1:
            return Words("Several J-Link probes with the same serial are connected and tan cannot tell which "
                         "one to use. ", _tell_apart(serials.pop(), _CHOOSE), f" {found}")
        return Words(js.SENTENCES[Cause.SEVERAL_PROBES], f" {found}")
    if selection.refusal_code == CODE_NOT_FOUND and selection.visible is not None:
        what, option = ((f"at USB path {selection.usb_path}", "the path") if selection.usb_path
                        else (f"with serial {selection.serial}", "the serial"))
        return Words(f"There is no J-Link probe {what}. Check {option} and the cable",
                     Rerun(", then run the command again"), f". {found}")
    if selection.refusal_code == CODE_CONFLICT:
        return (f"The probe at USB path {selection.usb_path} has the serial {selection.serial}, but "
                "--probe-serial names another one. Give only one of the two options, or matching "
                f"ones. {found}")
    if selection.source == "cli-usb-path":
        return (f"tan cannot find a probe by USB path on this computer, so --probe-usb-path "
                f"{selection.usb_path} does not work here. Use --probe-serial.")
    if selection.source == "cli-serial":
        return ("The value of --probe-serial is not a J-Link serial number. Give the number that "
                "is printed on the probe.")
    return Words(f"tan {selection.refusal}, so it does not know which probe is connected. Correct that",
                 Rerun(" and run the command again"), ".")


def before_a_write(selection: Any, snapshot: Any, ctx: Any, report: dict[str, Any]) -> str:
    """The same for an entry of `tan flash`: it also names an earlier flash that did not end well, and after
    a write of an earlier entry it does not say to run the command again or to unplug a probe."""
    from tan.commands import flash_listing  # noqa: PLC0415 -- it imports the flash modules
    from tan.commands.flash_old_records import with_open  # noqa: PLC0415 -- it imports the flash modules

    said = selection_words(selection, snapshot)
    if selection.missing is not None and not ctx.raw:  # `tan run --flash` comes here too
        said = Words(said, Rerun(" In place of `tan run`, use `tan flash` with that option."))
    if ctx.sessions.written:
        said = flash_listing.refused_choice(ctx, report, selection, snapshot, said)
    return with_open(said, selection.serial, selection.usb_path)


# ── a list of J-Link that does not show the chosen probe alone ──────────────


def not_in_the_list(serial: str | None) -> str:
    return Words(f"The probe with serial {serial} is on USB, but J-Link does not find it. Check that "
                 "your user may open USB devices (the SEGGER udev rules)",
                 Rerun(", then run the command again"), ".")


#: `not_in_the_list` is false for a probe that J-Link has opened in this run.
BACK_ON_USB = ("J-Link lost the probe during the check, but it is on USB again. Check its USB cable and run "
               "the same command again.")


def another_serial(now: str, before: str | None) -> str:
    return Words(f"J-Link now finds another probe (serial {now}) than the one tan checked first "
                 f"(serial {before}). Check which board is connected", Rerun(" and run the command again"), ".")


def _option(selection: Any) -> str:
    """Where the serial number of `selection` came from."""
    return ("`jlink_serial` in the build's system manifest"
            if selection.source == "flash_args.jlink_serial" else "--probe-serial")


def list_problem(
    code: str, chosen: Any, listing: str, *, want: str | None, path: str | None, seen: bool,
    program: str,
) -> tuple[Outcome, str | None]:
    """`code`: the refusal of `verify_listing` for `listing`. `chosen`: the selection. `want`, `path`:
    the serial number and the USB path that the probe must have. `seen`: a good list came before.
    The words are `None` when those of the outcome's cause say it all."""
    serials, places = parse_show_emu_list(listing), parse_handshakes(listing)
    if code == CODE_AMBIGUOUS:
        if len(places) == 1 and path is not None and places != [path]:
            return Outcome.PROBE_CHANGED, Words(
                f"The J-Link wrapper shows the probe at USB path {places[0]}, but {path} was "
                "selected. Set the wrapper to that path, or select the other one.")
        return Outcome.SEVERAL_PROBES, _several(chosen, serials, places, program)
    if chosen.serial is not None and chosen.visible:  # tan has just seen it on USB
        return Outcome.FAILED, not_in_the_list(want)
    if serials and not seen:
        return Outcome.NO_PROBE, Words(
            f"J-Link does not find the probe with serial {want}. Check {_option(chosen)} and ",
            Rerun("the cable, then run the command again", "the USB cable of the probe"),
            f". Found: {', '.join(serials)}.")
    if serials and chosen.serial is None:
        return Outcome.PROBE_CHANGED, another_serial(serials[0], want)
    return Outcome.PROBE_LOST if seen else Outcome.NO_PROBE, None


def _several(chosen: Any, serials: list[str], places: list[str], program: str) -> str:
    if len(places) > 1:
        return Words(f"The J-Link wrapper names several USB paths ({', '.join(places)}). Correct the wrapper "
                     "so that it names only one", Rerun(", then run the command again"),
                     f". J-Link program: {program}.")
    if chosen.serial is None:  # tan could not list the USB devices, so a USB path is no help
        words = ("Several J-Link probes are connected and tan cannot tell which one to use. Choose one "
                 "with --probe-serial.")
        if len({canon_serial(s) for s in serials}) == 1:
            words = Words("Several J-Link probes have the same serial, and J-Link cannot tell them apart. ",
                          _tell_apart(serials[0], "use a J-Link wrapper that shows only the wanted probe."))
        return Words(words, f" Found: {', '.join(serials)}.")
    found = ", ".join(chosen.candidates or places or serials)
    path = chosen.usb_path or "<its USB path>"
    return Words("Several J-Link probes have the same serial, and J-Link cannot tell them apart. Use "
                 "a J-Link wrapper that shows only the wanted probe and prints "
                 f"{HANDSHAKE_PREFIX}{path}. Found: {found}. J-Link program: {program}.")
