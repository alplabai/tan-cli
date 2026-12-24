# SPDX-License-Identifier: Apache-2.0
"""The end of a board boot list test (tan-cli#1712): the way back, the note about a run that is
still open, and `--compare`, which closes it. `board_boot_list_test.py` is the program.

What the way back writes is fixed before the first write. Nothing that is read from the board
changes it, because a read can have wrong words. It runs only when every write before was good."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import board_repeat_test as brt
from board_boot_list_judge import Memory
from board_repeat_judge import Image
from board_repeat_test import CannotRun, say
from tan.core.flash_backup import StoreError, default_store
from tan.core.flash_boot_list import ranges_of, sectors_in

HE, HP = "m55_he", "m55_hp"
#: Every write was good and the old content is back, but the last compare is missing.
EXIT_OPEN = 4
LEAVE = "Leave the board switched on, do not reset it, and start no other flash."


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def notes() -> list[tuple[Path, dict[str, Any]]]:
    """The runs that wrote to a board and that no good `--compare` has closed, one file each in
    tan's own state folder. `{}` for a file that cannot be read."""
    out = []
    for path in sorted(notes_folder().glob("*.json")):
        try:
            note = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            note = None
        out.append((path, note if isinstance(note, dict) else {}))
    return out


def notes_folder() -> Path:
    try:
        return default_store(os.environ).parent / "board-boot-list-tests"
    except StoreError as err:
        raise CannotRun("tan has no folder for its state", str(err)) from None


class End(brt.Test):
    """The fields are those of `Test` in board_boot_list_test.py."""

    def _known_probe(self) -> dict[str, str | None]:
        serial = self.serial or (self.args.probe_serial or "").strip().lstrip("0")
        return {"serial": serial or None,
                "usbPath": self.board.get("usbPath") or self.args.probe_usb_path}

    def check_open(self) -> None:
        """Refuse while a run on this probe is open. Only a probe that is certainly another one
        does not count, so without a probe option every open run counts."""
        mine = self._known_probe()
        for path, note in notes():
            key = "serial" if mine["serial"] and note.get("serial") else "usbPath"
            if mine[key] and note.get(key) and mine[key] != note[key]:
                continue
            text = "an earlier run on this probe is not closed by a good --compare"
            where = f"its results: {note.get('results', 'not known')}, the note: {path}"
            if not any(mine.values()):
                where += ". If your probe is another one, name it with --probe-serial"
            if not self.args.despite_open_run:
                raise CannotRun(text, where)
            say(f"You start although {text}, so nobody knows whether the board holds its old "
                f"content ({where}).")

    def open_note(self) -> None:
        """Before the first write. Without the note there is no write."""
        folder = notes_folder()
        folder.mkdir(parents=True, exist_ok=True)
        note = {**self._known_probe(), "results": str(self.output), "time": self.started,
                "oldContent": sha256(self.before), "gate": self.is_gate()}
        path = folder / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{time.time_ns()}.json"
        with path.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(note, indent=1) + "\n")
        self.note = path

    # -- the way back --

    def plan_way_back(self) -> None:
        """All of it, in order, before the first write: every sector that a group may write, the
        programs first and the list last. The program of m55_he comes in the last session together
        with the list, so that no session has to stop a core whose program is already gone."""
        self.back: dict[Path, list[Image]] = {}
        if self.area:
            self.back[self.copy] = self.flashes_of(
                "back-area", self.before, self.area_parts, self.copy)
        if self.real:
            places = {p for image in self.real.values() for p in image.sizes.items()}
            ends = [(at, at + size) for at, size in places]
            lists = sectors_in([e for e in ends if e[1] == self.region.end])
            if not lists:
                raise CannotRun("a project does not write the boot list to its place")
            programs = ranges_of(set(sectors_in(ends)) - set(lists))
            programs.sort(key=lambda p: self.he_at is not None and p[0] <= self.he_at < sum(p))
            self.back[self.sdk] = self.flashes_of(
                "back", self.before, [*programs, *ranges_of(lists)], self.sdk)

    def flashes_of(self, name: str, content: bytes, parts: list[tuple[int, int]],
                   sdk: Path) -> list[Image]:
        """The flashes that write these parts of `content`: one part each, and the last two parts
        together."""
        blobs = [(at, content[at - self.region.mram_start :][:size]) for at, size in parts]
        low, high = ((self.region.mram_start, self.region.end) if sdk == self.sdk
                     else (self.low, self.high))
        return [self._image(self._project(f"{name}-{n}", step[:-1], *step[-1]), sdk, low, high)
                for n, step in enumerate([*([b] for b in blobs[:-2]), blobs[-2:]], 1)]

    def way_back(self, sdk: Path) -> None:
        """tan reads each write back with the core halted. After B2 m55_he comes first, alone and
        with a reset, so that nothing runs from the memory of m55_hp when that is written. After
        that there is no reset: it could start Linux before the last write."""
        if sdk == self.sdk and "B2" in self.args.group:
            self.flash_once("way back, m55_hp off", 1, self.real[0, HE], sdk, resets=True)
        for n, image in enumerate(self.back[sdk], 1):
            self.flash_once("way back", n, image, sdk)
        self.is_back = True

    def run(self) -> int:
        code = super().run()
        if self.args.compare or self.note is None:
            return code
        if self.is_back:
            say("The old content is written back, and tan has read every write back." + (
                " Its programs may have crashed when they were replaced. Switch the board off, "
                "wait 10 seconds and switch it on again. Use Linux on the board only after that."
                if self.real else "")
                + " Then compare the whole flash memory; this only reads:\n  "
                + self.compare_command())
        else:
            say(f"THE TEST STOPPED, AND THE OLD CONTENT IS NOT BACK. {LEAVE} This script writes "
                f"nothing more. The old content is in {self.old_file}")
        return code

    def compare_command(self) -> str:
        args = self.args
        argv = [sys.executable, str(Path(__file__).resolve().with_name("board_boot_list_test.py")),
                "--compare", "--reference", str(self.old_file), "--results", str(self.output),
                "--project", args.project[0], "--sdk-root", str(self.sdk), "--tan", self.tan,
                *(self._probe() or ["--probe-serial", self.serial or "NUMBER"])]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)

    # -- `--compare` --

    def compare_with_run(self) -> None:
        """Only reads. A good compare closes the run whose results folder is given."""
        folder = Path(self.args.results).resolve()
        path, note = next(((p, n) for p, n in notes() if n.get("results") == str(folder)),
                          (None, {}))
        if path is None:
            raise CannotRun("the run of --results is closed already, or it never wrote to a board")
        if sha256(self.reference) != note.get("oldContent"):
            raise CannotRun("the reference file is not the old content that this run has saved")
        try:
            saved = json.loads((folder / "results.json").read_text(encoding="utf-8"))
            code, reasons = int(saved["exitCode"]), [str(r) for r in saved["reasons"]]
            summary = folder / "summary.md"  # none when that run was killed
            text = summary.read_text(encoding="utf-8") if summary.is_file() else ""
        except (OSError, ValueError, KeyError, TypeError) as err:
            raise CannotRun("the results of that run cannot be read", str(err)) from None
        self.memory = Memory(self.region.mram_start, bytearray(self.reference), [])
        wrong = self.differing(self.read_all())[1]
        if self.serial != note.get("serial"):
            raise CannotRun("this is not the probe of that run, or the probe is not known")
        if wrong:
            named = ", ".join(f"0x{at:08X}-0x{at + size:08X}" for at, size in ranges_of(wrong))
            self.failures.append(
                f"{len(wrong)} sectors differ from the reference file in two reads: {named}. "
                "A read can be wrong while a program starts again: wait a minute and compare once "
                "more")
            return
        path.unlink()
        say("The whole flash memory is equal to the reference file.")
        self.closed = (code, reasons, note.get("gate") is True, text)
        self.report.finished = True
