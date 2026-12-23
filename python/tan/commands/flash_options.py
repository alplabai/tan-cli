# SPDX-License-Identifier: Apache-2.0
"""Options of `tan flash` that belong to the write of an MRAM image, and the answers to the questions
about the saved data of an earlier flash (tan-cli#1712)."""
from __future__ import annotations

import contextlib
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import typer

from tan.core.consent import can_prompt
from tan.core.old_data_question import ANSWERS, WAIT_S, Question


NO_RESET: Any = typer.Option(
    False,
    "--no-reset",
    help="Flow D (tan-cli#1445): send NO reset/run commands after the write, verify and "
    "(with --readback) read-back, so the new image is not started by tan and a console can be "
    "attached first. HONEST LIMIT: J-Link's `exit` has been seen to resume the core on its own "
    "(bench), and the board is not held in reset: the new program may already run, or a mix of "
    "the old and the new one, until you switch the board's power off and on. The envelope "
    "says `jlink.reset: not-sent`. Not valid with --ram or --raw.",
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
    "for example `--old-data restore:1a2b3c4d`. The ID counts only for that question.",
)
OLD_DATA_UNUSED = (
    "--old-data only applies to a Flow D (alif_mram_jlink) or --raw write, but no entry of this run "
    "uses one. Drop --old-data.")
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
    """`option`: the text of `--old-data`. `typed`: what the user typed, by the ID of the question.
    Each answer counts only for the question with its ID."""

    option: str | None = None
    may_ask: bool = False
    typed: dict[str, str] = field(default_factory=dict)

    def get(self, question: Question) -> str | None:
        """`None`: there is no answer, so nothing may be written."""
        if self.option is not None:
            said, _, given = self.option.partition(":")
            return said if given == question.id and said in question.offers else None
        if self.may_ask and question.id not in self.typed:
            print(question.ask(), file=sys.stderr)
            print("Your answer: ", end="", file=sys.stderr, flush=True)
            line = read_line(WAIT_S)
            if line is None:  # that read still waits, so there can be no second one
                self.may_ask = False
                print(f"\nNo answer in {WAIT_S} seconds.", file=sys.stderr)
            self.typed[question.id] = (line or "").strip().lower()
        said = self.typed.get(question.id)
        return said if said in question.offers else None

    @property
    def source(self) -> str:
        return "question" if self.option is None else "option"


def old_data_answer(
    old_data: Any, non_interactive: Any, ci: Any, json_mode: bool, ram: Any,
) -> OldDataAnswer:
    """A direct call of `flash` leaves an option that was not given as typer's own object."""
    given = old_data if isinstance(old_data, str) else None
    if given is not None and ram is True:
        raise typer.BadParameter("--ram never writes MRAM, so --old-data means nothing with it")
    if given is not None and not re.fullmatch(rf"({'|'.join(ANSWERS)})(:[0-9a-f]{{8}})?", given):
        raise typer.BadParameter(
            f"--old-data takes {', '.join(ANSWERS[:-1])} or {ANSWERS[-1]}, and the ID that the "
            "stopped run printed, for example restore:1a2b3c4d")
    return OldDataAnswer(given, given is None and can_prompt(
        non_interactive=non_interactive is True, ci=ci is True, json_mode=json_mode))
