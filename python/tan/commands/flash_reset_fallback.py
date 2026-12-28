# SPDX-License-Identifier: Apache-2.0
"""J-Link connected under reset on its own in a Flow D write or in `--raw` (tan-cli#1693). That restarts the
board, so tan says so. This is only a report: it changes no session and no result. `--ram` has its own one."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from tan.commands.flash_sessions import OwnReset, Sessions
from tan.core import flow_d_running as running
from tan.core.flow_d_report import VERIFICATION_READBACK
from tan.envelope import Issue

_ONLY_THIS = "do not write again only because of this."


def notes(entry: Any, sessions: Sessions) -> list[Issue]:
    """Call it once for each entry, also for one that failed: the next entry must not get these resets. Fills
    `jlink.resetFallbacks`, with one name for each session that had one."""
    resets = sessions.take_resets()
    if not resets:
        return []
    names = [r.session for r in resets]
    jlink = entry.extra.setdefault("jlink", {})
    jlink["resetFallbacks"] = {
        **{key: sum(r.counts[key] for r in resets) for key in resets[0].counts}, "sessions": names}
    *some, last = [f"the {name}" for name in dict.fromkeys(names)]
    where = f"{', '.join(some)} and {last}" if some else last
    # A failed write without `written` was called good first, so the board has its data. Without the whole
    # field there was no write session.
    nothing = entry.status != "ok" and jlink.get(
        "haltBeforeWrite", {"written": "nothing"}).get("written") == "nothing"
    during = not nothing and any(r.write_follows for r in resets)
    return [Issue(
        "flash.reset-fallback", "warning",
        f"{entry.id}: J-Link could not connect to the core and reset the board on its own (connect under "
        f"reset, in {where}), so Linux, if it was running, restarted too"
        f"{' and may have been starting during the write' if during else ''}. "
        f"{_next_step(entry, jlink, nothing, resets)}")]


def _next_step(entry: Any, jlink: dict[str, Any], nothing: bool, resets: Sequence[OwnReset]) -> str:
    if nothing:
        return "Nothing was written for this entry: follow its error."
    if entry.status != "ok":
        return "Follow the error of this entry and keep the board switched on."
    fresh = "freshReadback" in jlink  # Flow D always compares in a new session, or says why it could not
    if not (running.compared(entry.extra) if fresh else jlink.get("verification") == VERIFICATION_READBACK):
        return (f"tan could not compare the data with the chip: follow the message about that, and {_ONLY_THIS}"
                if fresh else "tan did not compare the data with the chip: read it with `tan probe dump ADDR "
                f"LENGTH --out FILE` and compare it; {_ONLY_THIS}")
    if any(r.write_follows for r in resets):
        return "tan compared the data with the chip, so no second flash is needed."
    return "The write was finished before that; nothing needs to be done."
