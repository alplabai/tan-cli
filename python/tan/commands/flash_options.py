# SPDX-License-Identifier: Apache-2.0
"""Options of `tan flash` that belong to the write of an MRAM image, and the one question about the
saved data of an earlier flash (tan-cli#1712)."""
from __future__ import annotations

import enum
import sys
from dataclasses import dataclass
from typing import Any

import typer

from tan.core.consent import can_prompt


class OldData(str, enum.Enum):
    RESTORE = "restore"
    KEEP = "keep"
    OTHER_BOARD = "other-board"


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
    help="After an interrupted Flow D flash (tan-cli#1712): what to do with the data beside the "
    "program that tan saved before it. `restore` puts it back where the board has lost it, `keep` "
    "keeps what is on the board, and `other-board` says that the data is of another board. Each "
    "answer also says that no J-Link of an earlier flash runs any more, for example behind a "
    "wrapper. Without this option, tan asks when it cannot know, or stops when it cannot ask.",
)
NON_INTERACTIVE: Any = typer.Option(
    False, "--non-interactive", help="Never ask; stop when an answer is needed.")
CI: Any = typer.Option(False, "--ci", help="CI mode: implies --non-interactive.")


@dataclass
class OldDataAnswer:
    """The answer to the one question of a run. `probe`: the J-Link probe it was given for;
    `None` for `--old-data`, which counts for all of them."""

    value: str | None = None
    may_ask: bool = False
    probe: tuple[str, str] | None = None

    def get(self, probe: tuple[str, str], question: str) -> str | None:
        """`None`: there is no answer, so nothing may be written. Asks only one time per run."""
        if self.value is not None:
            return self.value if self.probe in (None, probe) else None
        if not self.may_ask:
            return None
        self.may_ask = False
        print(question, file=sys.stderr)
        print("Your answer: ", end="", file=sys.stderr, flush=True)
        said = sys.stdin.readline().strip().lower()
        if said in [o.value for o in OldData]:
            self.value, self.probe = said, probe
        return self.value

    @property
    def source(self) -> str:
        return "option" if self.probe is None else "question"


def old_data_answer(
    old_data: Any, non_interactive: Any, ci: Any, json_mode: bool, ram: Any,
) -> OldDataAnswer:
    """A direct call of `flash` leaves an option that was not given as typer's own object."""
    given = old_data.value if isinstance(old_data, OldData) else None
    if given is not None and ram is True:
        raise typer.BadParameter("--ram never writes MRAM, so --old-data means nothing with it")
    return OldDataAnswer(given, given is None and can_prompt(
        non_interactive=non_interactive is True, ci=ci is True, json_mode=json_mode))
