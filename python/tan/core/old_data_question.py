# SPDX-License-Identifier: Apache-2.0
"""The questions about the saved data of an earlier flash, and what tan says about its folders
(tan-cli#1712). Pure.

`Question.id` is a short hash over all that the question shows. An answer on the command line has
to name it (`--old-data restore:1a2b3c4d`), so it never counts for another folder, probe or place
on the board, nor for the other kind of question."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from tan.core.flash_backup import KEPT
from tan.core.flow_d_messages import FLOW_D, NEW_ACCESS, NO_JLINK_RUNS, time_text
from tan.core.jlink_probe import canon_serial

RESTORE, KEEP, OTHER_BOARD = ANSWERS = "restore", "keep", "other-board"
#: The kinds: may the J-Link of an earlier flash still run, and what to do with lost data.
JLINK, DATA = "jlink", "data"
#: A question at the terminal ends after this time, and tan holds the lock of the probe until then.
WAIT_S = 120

_DOES = {
    RESTORE: "to put the lost data back",
    KEEP: "to keep what is on the board",
    OTHER_BOARD: (
        "if the saved data is of another board (tan can then ask again at the next flash; to end "
        "that, move the folder to another place)"),
}


class Saved(NamedTuple):
    """A folder of the store, as a message names it."""

    path: str
    created: str
    serial: str
    usb_path: str

    def row(self) -> dict[str, Any]:
        return {
            "path": self.path, "created": self.created, "probeSerial": self.serial or None,
            "usbPath": self.usb_path or None}


def probe_text(serial: str, usb_path: str) -> str:
    port = f" on USB port {usb_path}" if usb_path else ""
    return f"J-Link {serial}{port}" if serial else f"a J-Link without a known serial number{port}"


def named(saved: Sequence[Saved]) -> str:
    return ", ".join(
        f"{s.path} ({time_text(s.created)}, {probe_text(s.serial, s.usb_path)})" for s in saved)


def _this_run(saved: Sequence[Saved], ours: tuple[str, str]) -> str:
    """The probe of this run, and how it differs from those of the folders."""
    keys = {(canon_serial(s.serial), s.usb_path) for s in saved}
    if keys == {(canon_serial(ours[0]), ours[1])} and ours[0]:
        return "This run uses the same J-Link."
    if not ours[0] or any(not serial for serial, _port in keys):
        differs = "tan cannot know whether it is the same one"
    else:
        differs = "the USB port is not the same, so it can be another J-Link with this serial number"
    return f"This run uses {probe_text(*ours)}: {differs}."


@dataclass(frozen=True)
class Question:
    """`what`: what is wrong. `lost`: `(address, size)` on the board. `ours`: the probe of this
    run."""

    kind: str
    what: str
    saved: tuple[Saved, ...]
    ours: tuple[str, str]
    offers: tuple[str, ...]
    lost: tuple[tuple[int, int], ...] = ()

    @property
    def id(self) -> str:
        shown = [
            self.kind, canon_serial(self.ours[0]), self.ours[1],
            [[s.path, canon_serial(s.serial), s.usb_path] for s in self.saved], self.lost,
            self.offers]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:8]

    def options(self) -> list[str]:
        return [f"--old-data {offer}:{self.id}" for offer in self.offers]

    def _when(self, verb: str) -> str:
        return f"When {NO_JLINK_RUNS}, {verb}" if self.kind == JLINK else verb.capitalize()

    def _answers(self, words: Sequence[str]) -> str:
        *first, last = [f"{word} {_DOES[offer]}" for word, offer in zip(words, self.offers)]
        return f"{', '.join(first)}, or {last}"

    def ask(self) -> str:
        return (
            f"{self.what}\nKeep the board switched on. {self._when('type')} "
            f"{self._answers(self.offers)}. Anything else, or no answer in {WAIT_S} seconds, stops.")

    def refusal(self, given: str | None) -> str:
        """Nothing was written. `given`: an `--old-data` that does not answer this question."""
        unused = f"`--old-data {given}` does not answer this question. " if given else ""
        return (
            f"{self.what} {unused}{FLOW_D.wrote_nothing}. {NEW_ACCESS} Keep the board switched "
            f"on. {self._when('run')} the same command again with "
            f"{self._answers([f'`{option}`' for option in self.options()])}.")

    def block(self) -> dict[str, Any]:
        """For the JSON output."""
        return {
            "question": self.kind, "id": self.id, "answers": self.options(),
            "from": [s.row() for s in self.saved],
            "thisProbe": {"probeSerial": self.ours[0] or None, "usbPath": self.ours[1] or None}}


def about_jlink(
    saved: Sequence[Saved], with_data: bool, ours: tuple[str, str], listed: bool, again: bool,
) -> Question:
    """`listed`: tan could list the programs of this PC, and no J-Link is there. `again`: tan asks
    at every flash, because this run does not know its probe."""
    many = len(saved) > 1
    where = " on the other PC of the J-Link wrapper" if listed else (
        ": tan cannot list the programs of this PC")
    data = (
        "The same answer counts for data that the board has lost from there. " if with_data else
        f"There is no saved data in {'these folders' if many else 'this folder'}. ")
    hint = (
        " This run does not know the serial number of its J-Link, so tan asks this at every flash; "
        "name it with --probe-serial to end that." if again else "")
    what = (
        f"{'Earlier flashes' if many else 'An earlier flash'} did not end properly, and "
        f"{'their' if many else 'its'} J-Link may still run{where}. {'Folders' if many else 'Folder'}"
        f": {named(saved)}. {data}{_this_run(saved, ours)}{hint}")
    return Question(
        JLINK, what, tuple(saved), ours, ANSWERS if with_data else (KEEP, OTHER_BOARD))


def about_data(
    lost: Sequence[tuple[int, int]], sources: Sequence[Saved], others: Sequence[Saved],
    ours: tuple[str, str], newer: bool,
) -> Question:
    """`others`: more folders with data for the same place. `newer`: `flash_rerun.has_newer`."""
    more = "" if not others else (
        f" More saved data for the same place is in {named(others)}; tan takes the newest that no "
        "failed write had changed.")
    mixed = "" if not newer else (
        " The board has newer data in the same 16 KiB sector. tan does not offer to put the old "
        "data back, because the storage would then be a mix of old and new data.")
    what = (
        f"The board has lost {sum(size for _at, size in lost)} bytes beside the new program, the "
        f"first at 0x{lost[0][0]:08X}. tan saved them in {named(sources)}.{more}{mixed} "
        f"{_this_run([*sources, *others], ours)} tan cannot know whether this is the same board. If "
        "your program erases or formats this storage itself, answer keep.")
    return Question(
        DATA, what, (*sources, *others), ours, (KEEP, OTHER_BOARD) if newer else ANSWERS,
        tuple(lost))


# ── what tan did with the folders ───────────────────────────────────────────


def put_back(count: int, saved: Sequence[Saved], checked: bool) -> str:
    seen = "and a new J-Link session read them there" if checked else (
        "but tan could not check them in a new J-Link session")
    return f"tan put {count} bytes of old data back from {named(saved)}, {seen}."


def preview(count: int, saved: Sequence[Saved]) -> str:
    """For `--dry-run`, which does not read the board."""
    return (
        "; what the board has lost there, tan would put back after a question, up to "
        f"{count} bytes from {named(saved)}")


#: Why a folder was closed.
ON_BOARD, NO_DATA, ANSWERED, COVERED, CHANGED_LATER = (
    "on-board", "no-data", "answered-keep", "covered", "changed-later")
_CLOSED = {
    ON_BOARD: "its data is on the board",
    NO_DATA: "it only said that the board may be incomplete, and this flash was good",
    ANSWERED: "you answered keep",
    COVERED: "the new program is now in the place of a part of its data",
    CHANGED_LATER: "the board has other data now",
}


def closed(saved: Saved, state: str, reason: str) -> str:
    """tan does not ask about this folder any more."""
    stays = " tan does not delete it." if state == KEPT else ""
    return f"tan closed the folder {named([saved])}: {_CLOSED[reason]}.{stays}"


def changed_later(saved: Saved) -> str:
    """After a good write that tan could not compare: the storage beside the program is 0xFF now."""
    return (
        "The board has lost data beside the earlier program since the flash that saved it in "
        f"{named([saved])}. That flash ended without an error, so the program probably erased its own "
        "storage, or this is another board. tan kept what is on the board, and does not ask about "
        "this folder or delete it. If you miss data, contact Alp Lab support with that folder.")


def program_not_written(saved: Saved, sectors: Sequence[str]) -> str:
    return (
        f"The flash of {time_text(saved.created)} did not end properly, and this flash did not write "
        f"its program at {', '.join(sectors)} again. That program may be incomplete, so flash it "
        "again too.")


def not_updated(error: str) -> str:
    return (
        f"tan could not update a folder with old data ({error}). The board is not changed by that, "
        "but the next flash can ask about this folder again.")
