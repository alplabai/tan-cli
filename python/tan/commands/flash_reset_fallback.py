# SPDX-License-Identifier: Apache-2.0
"""J-Link connected under reset on its own in a Flow D write or in `--raw` (tan-cli#1693). That restarts the
board, so tan says so. This is only a report: it changes no session and no result. `--ram` has its own one."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from tan.commands.flash_sessions import OwnReset, Sessions
from tan.core import flow_d_running as running
from tan.core.flash_backup import OPEN
from tan.core.flow_d_report import VERIFICATION_READBACK
from tan.core.other_core_plan import probe_core
from tan.envelope import Issue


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
    # field there was no write session. An open backup: only J-Link says that nothing was written.
    nothing = (entry.status != "ok" and jlink.get("backup", {}).get("state") != OPEN and jlink.get(
        "haltBeforeWrite", {"written": "nothing"}).get("written") == "nothing")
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
        # With all the new data on the board, the error itself can say to switch it off and on.
        there = (jlink.get("failedWrite") or {}).get("state") == "matches"
        return f"Follow the error of this entry{'' if there else ' and keep the board switched on'}."
    if "freshReadback" in jlink:  # Flow D always compares in a new session, or says why it could not
        if not running.compared(entry.extra):
            return ("tan could not compare the data with the chip: follow the message about that, and do not "
                    "write again only because of this.")
    elif jlink.get("verification") != VERIFICATION_READBACK:
        return ("tan did not compare the data with the chip. To compare it without another write, read it with "
                f"`tan probe dump ADDR LENGTH --out FILE{_same_probe(entry.probe or {})}{probe_core(jlink)}`. "
                "If it differs, keep the board switched on and run the same command again.")
    if any(r.write_follows for r in resets):
        return "tan compared the data with the chip, so no second flash is needed."
    return "The write was finished before that, so this reset is no reason to write again."


def _same_probe(used: Mapping[str, Any]) -> str:
    """The option with which this run chose the probe. `tan probe` chooses by the same rules, and refuses
    when there are several probes and no option."""
    if used.get("source") == "cli-usb-path":
        return f" --probe-usb-path {used['usbPath']}"
    return f" --probe-serial {used['serial']}" if used.get("source") == "cli-serial" else ""
