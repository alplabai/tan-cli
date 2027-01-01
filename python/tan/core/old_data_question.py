# SPDX-License-Identifier: Apache-2.0
"""The questions about the saved data of an earlier flash, and what tan says about its folders
(tan-cli#1712). Pure.

`Question.id` is a short hash. An answer on the command line has to name it
(`--old-data restore:1a2b3c4d`), so it never counts for another folder, place or probe, nor for the
other kind of question. tan cannot see that another board is on the same probe."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from tan.core.flow_d_messages import FLOW_D, time_text
from tan.core.jlink_probe import canon_serial

RESTORE, KEEP, OTHER_BOARD = ANSWERS = "restore", "keep", "other-board"
#: The kinds: may the J-Link of an earlier flash still run, and what to do with lost data.
JLINK, DATA = "jlink", "data"
#: A question at the terminal ends after this time, and tan holds the lock of the probe until then.
WAIT_S = 120

_DOES = {
    RESTORE: "put the copy back",
    KEEP: "leave the board as it is, also when your program erased this data itself",
    OTHER_BOARD: "the copy is of another board, tan asks again next time",
}
#: In the question about J-Link, which comes before tan knows what is lost.
_RESTORE_LOST = "put back the data saved in this folder, if some is lost"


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

    def differs(self, ours: tuple[str, str]) -> bool:
        """The probe of the folder is not known to be `ours`."""
        return not self.serial or (canon_serial(self.serial), self.usb_path) != (
            canon_serial(ours[0]), ours[1])


def _probe(serial: str, usb_path: str) -> str:
    port = f", USB port {usb_path}" if usb_path else ""
    return f"J-Link {serial}{port}" if serial else f"a J-Link without a known serial number{port}"


def _this_run(saved: Sequence[Saved], ours: tuple[str, str]) -> str:
    return f" This run uses {_probe(*ours)}." if any(s.differs(ours) for s in saved) else ""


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
        """The lost ranges count only for `restore`: a program that writes to its storage between
        two runs must not change the ID of the other answers every time."""
        shown = [
            self.kind, canon_serial(self.ours[0]), self.ours[1],
            sorted([s.path, canon_serial(s.serial), s.usb_path] for s in self.saved),
            self.lost if RESTORE in self.offers else (), self.offers]
        return hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:8]

    def options(self) -> list[str]:
        return [f"--old-data {offer}:{self.id}" for offer in self.offers]

    def _answers(self, words: Sequence[str]) -> str:
        does = {**_DOES, RESTORE: _RESTORE_LOST} if self.kind == JLINK else _DOES
        return "".join(f"\n  {word}: {does[offer]}" for word, offer in zip(words, self.offers))

    def ask(self) -> str:
        return (
            f"{self.what} Keep the board switched on. Type one of these; anything else, or no answer "
            f"in {WAIT_S} seconds, stops:{self._answers(self.offers)}")

    def refusal(self, unused: Sequence[str] = (), left: Sequence[str] | None = None) -> str:
        """Nothing was written. `unused`: answers of `--old-data` that no question of this run had.
        `left`: the options that flash what is not flashed yet, one entry each, this one first.
        `None`: the run has written nothing. Empty: no options flash only the rest."""
        wrong = f" No question of this run has the ID of {', '.join(unused)}." if unused else ""
        how = " with one of these options:"
        if left is not None and not left:
            how = (". That also writes again what is already flashed, because no option flashes only "
                   "the rest. Add one of these options:")
        elif left:
            how = f" only for what is not flashed yet (`{left[0]}`){how}"
        if left and len(left) > 1:
            rest = "".join(f", then with `{one}`" for one in left[1:])
            how = (f" one time for each entry that is not flashed yet: with `{left[0]}` and one of the "
                   f"options below{rest}.")
        return (
            f"{self.what}{wrong} {FLOW_D.wrote_nothing}. Keep the board switched on, and run the same "
            f"command again{how}{self._answers([f'`{option}`' for option in self.options()])}")

    def block(self) -> dict[str, Any]:
        """For the JSON output."""
        return {
            "question": self.kind, "id": self.id, "answers": self.options(),
            "from": [s.row() for s in self.saved],
            "thisProbe": {"probeSerial": self.ours[0] or None, "usbPath": self.ours[1] or None}}


def about_jlink(
    saved: Sequence[Saved], with_data: bool, ours: tuple[str, str], listed: bool, again: bool,
    script: str | None = None,
) -> Question:
    """`listed`: tan could list the programs of this PC, and no J-Link is there. `again`: tan asks
    at every flash, because this run does not know its probe. `script`: the script that started
    J-Link, empty when only its name is not known; `None`: perhaps there was none."""
    why = "tan cannot see whether its J-Link still runs" if script is None else (
        f"its J-Link was started by a script{f' ({script})' if script else ''}, so tan cannot see "
        "whether it still runs")
    where = (
        f"{why}. Look on this PC, and on the PC with the probe if that is another one." if listed
        else "its J-Link may still run. tan cannot list the programs of this PC, so check the PC "
        "with the probe first.")
    folders = ", ".join(
        s.path + (f" ({_probe(s.serial, s.usb_path)})" if s.differs(ours) else "") for s in saved)
    hint = (
        " Without `--probe-serial`, tan asks this at every flash." if again else "")
    what = (
        f"An earlier flash did not end properly, and {where} "
        f"{'Folders' if len(saved) > 1 else 'Folder'}: {folders}.{_this_run(saved, ours)}{hint}")
    return Question(
        JLINK, what, tuple(saved), ours, ANSWERS if with_data else (KEEP, OTHER_BOARD))


def about_data(
    lost: Sequence[tuple[int, int]], saved: Sequence[Saved], ours: tuple[str, str], newer: bool,
) -> Question:
    """`newer`: `flash_rerun.has_newer`."""
    copies = ", ".join(
        f"{time_text(s.created)}: {s.path} ({_probe(s.serial, s.usb_path)})" for s in saved)
    mixed = " The copies are from different times, so `restore` is not possible." if newer else ""
    what = (
        f"The board has lost {sum(size for _at, size in lost)} bytes at 0x{lost[0][0]:08X}. tan has "
        f"a copy from {copies}.{mixed}{_this_run(saved, ours)} tan cannot see whether this is the "
        "same board.")
    return Question(
        DATA, what, tuple(saved), ours, (KEEP, OTHER_BOARD) if newer else ANSWERS, tuple(lost))


# ── what tan did with the folders ───────────────────────────────────────────


#: Why a folder was closed. The first two are no text for the user.
ON_BOARD, SUPERSEDED, ANSWERED, CHANGED_LATER, NOT_SEEN = (
    "on-board", "superseded", "answered-keep", "changed-later", "not-seen")


def put_back(count: int, folders: Sequence[str], checked: bool) -> str:
    seen = "and a new J-Link session read them there" if checked else (
        "but tan could not check them in a new J-Link session")
    return f"tan put {count} bytes of old data back from {', '.join(folders)}, {seen}."


def answered_keep(folder: str) -> str:
    return f"tan closed the folder {folder}: you answered keep. tan does not delete it."


def changed_later(folder: str) -> str:
    """After a good write that tan could not compare: the storage beside the program is 0xFF now."""
    return (
        f"The board has lost data beside the earlier program; tan has a copy in {folder}. That flash "
        "ended without an error, so the program probably erased its own storage, or this is another "
        "board. tan kept what is on the board and does not delete the copy. If you miss data, "
        "contact Alp Lab support with that folder.")


def not_seen(folder: str) -> str:
    """The folder of an interrupted flash, closed without a question about it."""
    return (
        "An earlier flash through this probe was interrupted, and tan did not see the data that it "
        "saved on this board. If you miss data here or on another board, the copy is still in "
        f"{folder}.")


def program_not_written(entry: str, created: str, addresses: Sequence[str], folder: str, has_data: bool) -> str:
    data = (" Data beside it may also be erased on the board: that flash then asks whether to put it back."
            if has_data else "")
    return (
        f"The flash of {entry} at {time_text(created)} did not end properly, and this flash did not write its "
        f"program at {', '.join(addresses)} again. That program may be incomplete, so run that flash again too.{data} "
        f"If you do not need that program any more, move {folder} to another place.")


def open_warnings(jlink: Mapping[str, Any]) -> list[str]:
    """After a good write: the older flashes that it did not repair."""
    return [
        program_not_written(
            r["entry"], r["created"], r["programNotWritten"], r["path"], not r["onlyErased"])
        for r in (jlink.get("openBackups") or {}).get("records", ()) if r["programNotWritten"]]


def drop_repaired(entries: Sequence[Mapping[str, Any]], lines: list[str], issues: list[Any]) -> None:
    """At the end of the run: take out what `open_warnings` said at one entry when a later one has closed that
    folder. So a good repeat of an interrupted flash with two entries has no warning."""
    for at, entry in enumerate(entries):
        closed = {r["path"] for later in entries[at + 1:]
                  for r in (later.get("jlink") or {}).get("closedBackups", ())}
        block = (entry.get("jlink") or {}).get("openBackups") or {}
        gone = {f"{entry['id']}: {text}" for r in block.get("records", ()) if r["path"] in closed
                for text in open_warnings({"openBackups": {"records": [r]}})}
        issues[:] = [i for i in issues if i.message not in gone]
        lines[:] = [line for line in lines if line not in gone]


def not_updated(error: str) -> str:
    return (
        f"tan could not update a folder with old data ({error}). The board is not changed by that, "
        "but the next flash can ask about this folder again.")
