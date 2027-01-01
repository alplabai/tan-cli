# SPDX-License-Identifier: Apache-2.0
"""`tan reset`, `tan flash --ram` and a live `tan model run` or `ab` ask once while an earlier flash of the
board may be incomplete (tan-cli#1731). They can restart the chip, and then it may not start again.

The record of that flash is on this PC, so no J-Link starts before the answer. `JlinkRunner.asks` calls
`OpenFlash` with the lock of the probe, after the refusal for a J-Link that may still write: no flag and
no answer gets around that one. The record is not changed.

The record is compared by the serial number only, as everywhere (`open_flash_record.can_be`): the same probe
can be at another USB port now. A probe or a record without one can be any, so tan asks then, too, and says
that it cannot tell. `tan model ab` loads two times and asks at most once, before the first load
(`model_device_cmd.run_device_ab`): a typed yes counts for the same question of the second load, and another
question stops the command there."""
from __future__ import annotations

from typing import Any

from tan.commands import flash_options
from tan.core import open_flash_question as words
from tan.core.boot_list_question import FLAG, NOT_YES, TERMINAL
from tan.core.open_flash_record import find

class OpenFlash:
    """For one run. `given.incomplete`: `--allow-incomplete-flash`. `report`: gets `earlierFlash`."""

    def __init__(self, command: str, given: flash_options.OldDataAnswer, report: dict[str, Any]) -> None:
        self._command, self._given, self._report = command, given, report
        #: the user typed yes, which can have taken two minutes
        self.typed = False

    def is_open(self, names: tuple[str | None, str | None]) -> bool:
        return find(self._command, *names) is not None

    def __call__(self, names: tuple[str | None, str | None]) -> str | None:
        """The refusal, or `None` to go on. `names`: the serial number and the USB path of the probe."""
        if (found := find(self._command, *names)) is None:
            return None
        what, facts = found
        row = self._report["earlierFlash"] = {**facts, "question": what, "answer": None, "answerFrom": None}
        if self._given.incomplete:
            row.update(answer=words.YES, answerFrom=FLAG)
            return None
        if self._given.typed.get(what) == words.YES:  # the first load of `tan model ab`
            row.update(answer=words.YES, answerFrom=TERMINAL)
            return None
        why = ""
        if self._given.terminal:
            said = self._given.ask(f"{words.ask(self._command, what, flash_options.WAIT_S)} ")
            self.typed = said == words.YES
            row.update(answer=None if said is None else words.YES if self.typed else "no", answerFrom=TERMINAL)
            if self.typed:
                self._given.typed[what] = words.YES
                return None
            why = words.no_answer(flash_options.WAIT_S) if said is None else NOT_YES
        return words.refusal(what, why)


def for_ram(ctx: Any, report: dict[str, Any]) -> OpenFlash | None:
    """`None`: the caller of `flash_cmd._run` gave nothing that can answer."""
    return None if ctx.old_data.incomplete is None else OpenFlash(words.RAM, ctx.old_data, report)
