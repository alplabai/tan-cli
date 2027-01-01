# SPDX-License-Identifier: Apache-2.0
"""The one question of `tan reset` and of a load into the RAM while an earlier flash of the board may be
incomplete (tan-cli#1731), and the words around it. Pure.

`tan.commands.open_flash` finds the record and asks. The form is that of `boot_list_question`: one sentence
for what can happen, one for what to do first, then the question."""
from __future__ import annotations

from tan.core.boot_list_question import YES, no_answer
from tan.core.flow_d_messages import time_text
from tan.core.old_data_question import Saved

ALLOW_FLAG = "--allow-incomplete-flash"

#: By command: how the sentence about the incomplete program ends, and the question.
RESET, RAM = "reset", "ram"
#: The board tests in `python/scripts` ask nothing and do not start.
TEST = "test"
_RISK = {
    RESET: " and may not start again after this reset.",
    RAM: (". A load into the RAM writes no flash memory, but it can restart the chip, and then the board may not "
          "start again."),
    TEST: " and may not start again after a restart.",
}
_ASKS = {RESET: "Send the reset anyway?", RAM: "Load into the RAM anyway?"}


def _probe(saved: Saved) -> str:
    port = f"USB port {saved.usb_path}" if saved.usb_path else ""
    return " at ".join(filter(None, (f"J-Link {saved.serial}" if saved.serial else "", port)))


def about_record(command: str, entry: str, saved: Saved, same: bool, usb_path: str = "",
                 later: Saved | None = None) -> str:
    """`entry`: the part of the project that it wrote. `same`: its J-Link has the serial number of the one of
    this run, which is at `usb_path`. Two probes can have one serial number, so another port is named. `later`: a good
    flash of the same places after it. tan cannot know that it was the same board, so the user decides."""
    probe, other = _probe(saved), ""
    if same and saved.usb_path and saved.usb_path != usb_path:
        now = f", and this run uses USB port {usb_path}" if usb_path else ""
        other = f" That flash used {probe}{now}."
    elif not same:
        other = (f" That flash used {probe or 'a J-Link that tan could not name'}, and tan cannot tell whether "
                 "it was this board.")
    return (
        f"An earlier `tan flash` of {entry} did not end well ({time_text(saved.created)}, {saved.path}), so "
        f"the board may hold an incomplete program{_RISK[command]}{other} {_way_out(saved.path, later)}")


def _way_out(folder: str, later: Saved | None) -> str:
    if later is None:
        return ("Keep the board switched on, and run that `tan flash` again first: that usually repairs it. If you "
                f"have already repeated it, or that was another board, move {folder} to another place.")
    port = f" at USB port {later.usb_path}" if later.usb_path else " with the same J-Link serial number"
    return (f"A later flash{port} was good and covered the same places ({time_text(later.created)}). If that was "
            f"this board, or the earlier one was another board, move {folder} to another place. If only the later "
            "one was another board, keep this one switched on and run the earlier `tan flash` again first.")


def about_unread(command: str, why: str) -> str:
    """tan cannot read a record, so it can be of a flash of this board."""
    return (
        f"tan cannot read the record of an earlier flash ({why}), so the board may hold an incomplete "
        f"program{_RISK[command]} Keep the board switched on, and run a normal `tan flash` to the MRAM first: "
        "it says what to do about the record, and writes nothing before.")


def ask(command: str, what: str, seconds: float) -> str:
    return (f"{what}\ntan has not touched the board yet. {_ASKS[command]} Type {YES}. Anything else, or no "
            f"answer in {seconds:g} seconds, stops:")


def refusal(what: str, why: str = "") -> str:
    """`why`: what happened at the terminal; empty when tan could not ask."""
    return (f"{what} tan did not touch the board{f', because {why}' if why else ''}. To go on "
            f"anyway, {f'type {YES} next time, or ' if why else ''}add `{ALLOW_FLAG}`.")


__all__ = ["ALLOW_FLAG", "RAM", "RESET", "TEST", "YES", "about_record", "about_unread", "ask", "no_answer", "refusal"]
