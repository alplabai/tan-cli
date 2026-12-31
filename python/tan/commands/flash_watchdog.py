# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: `tan flash` switches off the watchdog of the old program in its write session
(`tan.core.watchdog`): where the address comes from, the files of the gates, and what the user hears.
Without a known address the write goes on as before, and only `jlink.watchdog.state` says it."""
from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tan.commands.flash_old_records import Refused, may_be_open
from tan.commands.jlink_notes import probe_names
from tan.core import watchdog as core
from tan.core.atoc_table import FLAG_BOOT, OK, AtocTable
from tan.core.core_proof import NAMES, of_device, other_core_warning
from tan.core.flash_plan import FlashPlan, FlashPlanError
from tan.core.flow_d_halt import RESET_NOT_PLANNED, RESET_NOT_SENT, Verdict
from tan.core.flow_d_report import SECTOR_BYTES, VERIFICATION_READBACK
from tan.core.other_core_plan import is_held
from tan.core.ram_run import SUPPORTED_CORE, RamImage
from tan.core.sector_pad import Region, whole_sectors
from tan.envelope import Issue

HP = "m55_hp"


def of_core(ctx: Any, core_id: str | None) -> core.Watchdog | None:
    """The watchdog of `core_id` in the SoC metadata of the SDK in use."""
    return core.from_cores(_cores(ctx), core_id) if core_id else None


def _cores(ctx: Any) -> Any:
    from tan.commands.flash_ram import silicon_for

    parts = (silicon_for(ctx.sdk_root, ctx.sku) or "").split(":")
    if len(parts) != 3:
        return None
    path = os.path.join(ctx.sdk_root, "metadata", "socs", *parts[:2], f"{parts[2]}.json")
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return document.get("cores") if isinstance(document, dict) else None


def _not_known(ctx: Any, core_id: str | None) -> dict[str, Any]:
    """`reason`: the alp-sdk has a block for this core, but tan does not use it."""
    why = core.block_problem(_cores(ctx), core_id) if core_id else None
    return {"state": core.NOT_KNOWN, "core": core_id, **({"reason": why} if why else {})}


def put_files(found: core.Watchdog, folder: str) -> core.Watchdog:
    """`found` with the two files of the gates in `folder`, which only tan uses."""
    for name, data in core.FILES.items():
        Path(folder, name).write_bytes(data)
    return replace(found, folder=folder)


def _halted_core(block: dict[str, Any]) -> str | None:
    """The core that J-Link halts: the one whose size the halt check read, else the one that the
    flash device names."""
    proof = (block.get("haltCheck") or {}).get("coreProof") or {}
    return proof.get("core") or proof.get("expectedCore")


def armed(plan: FlashPlan, ctx: Any, block: dict[str, Any], folder: str) -> FlashPlan:
    """`plan` with the lines of the watchdog, after a good halt check. `block`: `report["jlink"]`."""
    found = of_core(ctx, _halted_core(block))
    if found is None:
        block["watchdog"] = _not_known(ctx, _halted_core(block))
        return plan
    script = core.add_to(plan.jlink_script or "", put_files(found, folder))
    # A second write session: the first one can have switched the watchdog off.
    before = block.get("watchdog") or {}
    block["watchdog"] = {
        "state": core.PLANNED, "core": found.core, "type": core.TYPE, "base": f"0x{found.base:08X}",
        "wasRunning": before.get("wasRunning"), "switchedOff": bool(before.get("switchedOff"))}
    return replace(plan, jlink_script=script)


def previewed(ctx: Any, script: str, folder: str) -> str:
    """The write script of the plan with the lines of the watchdog, before any session: of the core that
    the flash device names. `folder`: a placeholder."""
    device = re.search(r"^device (\S+)", script, re.M)
    found = of_core(ctx, of_device(device and device[1]))
    try:
        return script if found is None else core.add_to(script, replace(found, folder=folder))
    except FlashPlanError:  # the real run refuses it
        return script


def is_off(verdict: Verdict) -> bool | None:
    """Does the watchdog stay off after this session? `None`: the session did not change it; it can have
    been off before."""
    found = verdict.watchdog
    if verdict.reset not in (RESET_NOT_SENT, RESET_NOT_PLANNED) or (found and found.reset):
        return False
    return True if found and found.switched_off and found.was_running is not False else None


def judged(block: dict[str, Any], found: core.Found | None) -> None:
    """After the write session."""
    if found is not None:
        known = block.setdefault("watchdog", {})
        before = dict(known)
        known.update(found.data())
        if before.get("switchedOff"):  # so CTRL = 0 now says nothing about the old program
            known.update(switchedOff=True, wasRunning=found.was_running or before.get("wasRunning"))


def _switched_off(block: dict[str, Any]) -> bool:
    """tan switched off a watchdog that was running, as far as tan knows."""
    known = block.get("watchdog") or {}
    return bool(known.get("switchedOff")) and known.get("wasRunning") is not False


def left_off(block: dict[str, Any], earlier_open: str | None) -> str:
    """Behind the message of an entry that wrote nothing. Nothing after an earlier flash that is still
    open: a reset can then leave the board unable to start."""
    nothing = (block.get("haltBeforeWrite") or {}).get("written") == "nothing"
    return core.LEFT_OFF if nothing and _switched_off(block) and not earlier_open else ""


def may_be_off(block: dict[str, Any]) -> str:
    """Behind the message that the old data changed: only J-Link says that nothing was written."""
    return core.MAY_BE_OFF if _switched_off(block) else ""


@contextlib.contextmanager
def refusal_told(block: dict[str, Any], probe: Any, earlier_open: str | None) -> Iterator[None]:
    """A refusal after the first write session, which had stopped at its check of the old data. The
    text of the probe guard stays as it is: the caller compares it."""
    try:
        yield
    except Refused as err:
        more = left_off(block, earlier_open)
        if not more or (probe is not None and probe.tripped == str(err)):
            raise
        raise Refused(err.code, f"{err}{more}", err.probe_code) from err


# ── the core that nobody halts ──────────────────────────────────────────────


def note_hp(block: dict[str, Any], table: AtocTable, regions: Sequence[Region]) -> None:
    """`jlink.runsFromTheWrite`: the programs in the boot list that the M55-HP runs in place, from
    sectors that this write changes. tan halts only one core."""
    if table.state != OK or _halted_core(block) in (HP, None):
        return
    spans = [whole_sectors(region) for region in regions]
    names = [
        e.name for e in table.entries
        if (e.core or "").lower() == HP and e.load_address_raw is None and e.flags & FLAG_BOOT
        and any(low < _up(e.image_end) and e.image_address < high for low, high in spans)]
    if names:
        block["runsFromTheWrite"] = names


def _up(address: int) -> int:
    return -(-address // SECTOR_BYTES) * SECTOR_BYTES


def _stays_off(entry: Any, jlink: dict[str, Any]) -> list[Issue]:
    """After a good write without a reset. Not when an earlier flash is open: no restart then."""
    if (jlink.get("reset") != "not-sent" or entry.status != "ok"
            or (jlink.get("watchdog") or {}).get("state") != core.OFF or not _switched_off(jlink)
            or any(not r["writeGood"] for r in (jlink.get("openBackups") or {}).get("records", ()))):
        return []
    restart = core.RESTART if jlink.get("verification") == VERIFICATION_READBACK else ""
    return [Issue("flash.watchdog-off", "info", f"{entry.id}: {core.STAYS_OFF}{restart}")]


def notes(entry: Any) -> list[Issue]:
    """What a user must know about the cores during a write that went on, and about the watchdog after it
    (`flash_sector_guard.notes`)."""
    jlink = entry.extra.get("jlink", {})
    out, written = _stays_off(entry, jlink), (jlink.get("haltBeforeWrite") or {}).get("written")
    if said := other_core_warning((jlink.get("haltCheck") or {}).get("coreProof"), written):
        out.append(Issue("flash.other-core-halted", "warning", f"{entry.id}: {said}"))
    if (names := jlink.get("runsFromTheWrite")) and written != "nothing" and not is_held(jlink):
        one = len(names) == 1
        out.append(Issue(
            "flash.hp-runs-from-write", "warning",
            f"{entry.id}: The {NAMES[HP]} runs the program{'' if one else 's'} {', '.join(names)} from the "
            "flash memory that this write changes, and tan does not halt that core, so it can crash or "
            "restart the chip during the write. If the flash fails, keep the board switched on and run "
            "the same command again."))
    return out


# ── `--ram` ─────────────────────────────────────────────────────────────────


def for_ram(ctx: Any, staged: str) -> core.Watchdog | None:
    """The files go into the folder of the `staged` image."""
    found = of_core(ctx, SUPPORTED_CORE.lower())
    return found and put_files(found, os.path.dirname(staged))


def of_ram(ctx: Any, image: RamImage) -> dict[str, Any]:
    """`ram.watchdog` before the load session."""
    found = image.watchdog
    if found is None:
        return _not_known(ctx, SUPPORTED_CORE.lower())
    return {"state": core.PLANNED, "core": found.core, "type": core.TYPE,
            "base": f"0x{found.base:08X}", "wasRunning": None, "switchedOff": False}


def ram_judged(block: dict[str, Any], image: RamImage, stdout: str) -> None:
    """`block`: `ram.watchdog`. `stdout`: of the load session."""
    if image.watchdog is not None and stdout:
        block.update(core.found_in(stdout, image.watchdog.base).data())


def earlier_flash(probe: Any) -> str:
    """The sentence about an earlier MRAM flash of this board that may be incomplete, or `""`: the board
    must stay switched on then. `probe`: the probe guard of the run."""
    return may_be_open(*probe_names(probe))


def ram_left_off(image: RamImage, stdout: str, probe: Any) -> str:
    """Behind the message of a load session that failed between the lines of the watchdog and the first
    change of the core: the old program goes on, without its watchdog."""
    seen = core.found_in(stdout, image.watchdog.base) if image.watchdog else None
    if seen is None or not seen.switched_off or seen.was_running is False or "J-Link>WReg " in stdout:
        return ""
    if f"J-Link>{core.WAIT_LINE}" not in stdout:  # it ended at one of the writes
        return core.MAY_BE_OFF
    return f"{core.LEFT_OFF_ONLY}{earlier}" if (earlier := earlier_flash(probe)) else core.LEFT_OFF


def ram_stop(image: RamImage, stdout: str, probe: Any) -> str | None:
    """Why the load session loaded nothing, when it stopped at the watchdog."""
    seen = core.found_in(stdout, image.watchdog.base) if image.watchdog else None
    if seen is None or seen.stopped is None:
        return None
    # Not `PREVIOUS_HALTED`: tan lets the core run again (`RamSessions.release`), or says that it may not.
    off = core.LEFT_OFF_ONLY if seen.gates else core.MAY_BE_OFF if seen.switched_off else ""
    if seen.was_running is False:
        off = ""
    earlier = earlier_flash(probe)
    then = f"{earlier} After that, run the same command again." if earlier else f" {core.SWITCH_OFF}"
    return f"{seen.why}, so nothing was loaded, and the old program was not changed.{off}{then}"
