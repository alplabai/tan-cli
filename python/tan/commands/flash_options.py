# SPDX-License-Identifier: Apache-2.0
"""Options of `tan flash` that belong to the write of an MRAM image, and the answers to the questions
of a write (tan-cli#1712): about the saved data of an earlier flash, and about the programs of the
board (`flash_boot_question`)."""
from __future__ import annotations

import contextlib
import os
import re
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import typer

from tan.core.consent import can_prompt
from tan.core.flash_plan import SLICE, FlashTarget, helper_flash_gate
from tan.core.open_flash_question import ALLOW_FLAG
from tan.core.old_data_question import ANSWERS, WAIT_S, Question


NO_RESET: Any = typer.Option(
    False,
    "--no-reset",
    help="Flow D (tan-cli#1445): send NO reset/run commands after the write, verify and "
    "(with --readback) read-back, so the new image is not started by tan and a console can be "
    "attached first. HONEST LIMIT: J-Link's `exit` has been seen to resume the core on its own "
    "(bench), and the board is not held in reset: the new program may already run, or a mix of "
    "the old and the new one, until you switch the board's power off and on. On an Ensemble E8 the "
    "OTHER Cortex-M55 is halted and stays halted: restart the board with `tan reset`, or switch "
    "its power off and on. The envelope says `jlink.reset: not-sent`. Not valid with --ram or --raw.",
)
READBACK: Any = typer.Option(
    False,
    "--readback",
    help="Also read every written region back and compare its sha256 (tan-cli#1321): a Flow D "
    "(alif_mram_jlink) write reads inside the write session and again in a new J-Link "
    "session. The write's own `verifybin` compares with J-Link's flash cache, not with the "
    "chip (`cache-verified`); a match in the new session is `readback-verified`. Other data "
    "in either session fails the entry (flash.readback-mismatch). Without this option, a Flow "
    "D write still compares in the new session. --raw reads only "
    "in a new session, and other data there fails the entry. Goes through the same "
    "probe-selection guard as the write. Weaker than reading after a cold power cycle.",
)
OLD_DATA: Any = typer.Option(
    None,
    "--old-data",
    metavar="ANSWER:ID",
    help="The answer to a question of an earlier `tan flash` that stopped (tan-cli#1712). When an "
    "earlier Flow D flash did not end well, tan asks what to do with the data beside the program "
    "that it saved then: `restore` puts it back, `keep` keeps what is on the board, `other-board` "
    "says that it is of another board. A run that cannot ask stops and prints the options to use, "
    "for example `--old-data restore:1a2b3c4d`; give the option once for each question. The ID counts "
    "only for this folder, place and probe. tan cannot see that you have changed the board, so use "
    "the option for one run and not in a fixed script.",
)
OLD_DATA_UNUSED = (
    "--old-data only applies to a Flow D (alif_mram_jlink) or --raw write, but no entry of this run "
    "uses one. Drop --old-data.")
ALLOW_INCOMPLETE: Any = typer.Option(
    False,
    ALLOW_FLAG,
    help="For `--ram`, `tan reset` and a live `tan model --device` (tan-cli#1731): go on although an "
    "earlier flash of this board did not end well. Without it tan asks once, or stops when it cannot "
    "ask, because the board may not start again "
    "after a restart of the chip. Run that `tan flash` again first. It changes nothing while a J-Link may "
    "still write the flash. Use it for one run and not in a fixed script.",
)
NON_INTERACTIVE: Any = typer.Option(
    False, "--non-interactive", help="Never ask; stop when an answer is needed.")
CI: Any = typer.Option(False, "--ci", help="CI mode: implies --non-interactive.")


def _read_stdin() -> str:
    """Without the lock of `sys.stdin`, which a thread that still waits must not hold when Python
    ends."""
    try:
        fd = sys.stdin.fileno()
    except (OSError, ValueError):  # not a real file
        return sys.stdin.readline()
    return os.read(fd, 1024).decode("utf-8", "replace")


def read_line(seconds: float) -> str | None:
    """One line of the user, or `None` after `seconds`."""
    got: list[str] = []

    def read() -> None:
        with contextlib.suppress(OSError, ValueError):
            got.append(_read_stdin())

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    end = time.monotonic() + seconds
    while thread.is_alive() and time.monotonic() < end:
        thread.join(0.2)  # short, so that Ctrl-C works on Windows too
    return got[0] if got else None if thread.is_alive() else ""


@dataclass
class OldDataAnswer:
    """`options`: the texts of `--old-data`. `typed`: what the user typed, by the ID of the question.
    Each answer counts only for the question with its ID. `open`: the entries of the run that are not
    flashed, in their order. `wrote`: the run has written an entry. `terminal`: a person can answer
    here, also when `--old-data` was given: that says nothing about the programs of the board.
    `incomplete`: `--allow-incomplete-flash`; `None` where no such question is asked (`open_flash`)."""

    options: tuple[str, ...] = ()
    may_ask: bool = False
    typed: dict[str, str] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)
    open: list[FlashTarget] = field(default_factory=list)
    wrote: bool = False
    terminal: bool = False
    incomplete: bool | None = None

    def of_run(self, targets: Sequence[FlashTarget]) -> OldDataAnswer:
        self.open = list(targets)
        return self

    def ended(self, target: FlashTarget, rc: int, status: str) -> None:
        """An entry ended. One that failed, was skipped or was only planned stays open."""
        if rc == 0 and status != "planned":
            self.open = [t for t in self.open if t is not target]
            self.wrote = self.wrote or status == "ok"

    def left(self, entry_id: str) -> list[str] | None:
        """For `Question.refusal`. Not the helpers that a run never flashes without their name."""
        if not self.wrote:
            return None
        if any(t.co_slices for t in self.open):  # one write for several cores: `--core` breaks it up
            return []
        todo = [t for t in self.open if helper_flash_gate(t) is None and (
            t.flash_method or not t.update_channel)]
        return [
            f"--{'core' if t.kind == SLICE else 'helper'} {t.id}"
            for t in sorted(todo, key=lambda t: t.id != entry_id)]

    def get(self, question: Question) -> str | None:
        """`None`: there is no answer, so nothing may be written."""
        for option in self.options:
            said, _, given = option.partition(":")
            if given == question.id and said in question.offers:
                self.used.add(option)
                return said
        if self.may_ask and question.id not in self.typed:
            self.typed[question.id] = self.ask(f"{question.ask()}\nYour answer: ") or ""
        said = self.typed.get(question.id)
        return said if said in question.offers else None

    def ask(self, text: str) -> str | None:
        """What the user typed, in small letters. `None`: no answer in time."""
        try:
            print(text, end="", file=sys.stderr, flush=True)
            line = read_line(WAIT_S)
        except KeyboardInterrupt:
            with contextlib.suppress(OSError, ValueError):  # the terminal can be gone
                print(file=sys.stderr)  # it has put `^C` on this line
            raise
        if line is None:  # that read still waits, so there can be no second one
            self.may_ask = self.terminal = False
            print(f"\nNo answer in {WAIT_S} seconds.", file=sys.stderr)
            return None
        return line.strip().lower()

    def unused(self) -> list[str]:
        return [o for o in self.options if o not in self.used]

    @property
    def source(self) -> str:
        return "option" if self.options else "question"


def old_data_answer(
    old_data: Any, non_interactive: Any, ci: Any, json_mode: bool, ram: Any, incomplete: Any = False,
) -> OldDataAnswer:
    """A direct call of `flash` leaves an option that was not given as typer's own object."""
    given = tuple(dict.fromkeys(old_data)) if isinstance(old_data, list) else ()
    if given and ram is True:
        raise typer.BadParameter("--ram never writes MRAM, so --old-data means nothing with it")
    if incomplete is True and ram is not True:
        raise typer.BadParameter(f"{ALLOW_FLAG} only means something with --ram")
    if not all(re.fullmatch(rf"({'|'.join(ANSWERS)})(:[0-9a-f]{{8}})?", one) for one in given):
        raise typer.BadParameter(
            f"--old-data takes {', '.join(ANSWERS[:-1])} or {ANSWERS[-1]}, and the ID that the "
            "stopped run printed, for example restore:1a2b3c4d")
    if len({one.partition(":")[2] for one in given}) != len(given):
        raise typer.BadParameter("--old-data has two answers for the same question")
    person = can_prompt(non_interactive=non_interactive is True, ci=ci is True, json_mode=json_mode)
    return OldDataAnswer(given, not given and person, terminal=person,
                         incomplete=incomplete is True if ram is True else None)
