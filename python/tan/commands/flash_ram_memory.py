# SPDX-License-Identifier: Apache-2.0
"""The check in front of a `tan flash --ram` load that a program on the A32 cores does not use
the same memory (tan-cli#1699): the metadata, the read of the boot list and the outcome.
`tan.core.ram_shared_memory` decides. An image that needs only the core's ITCM and DTCM starts
no session here."""
from __future__ import annotations

import json
import os
from typing import Any

from tan.commands.boot_list_reader import NotRead, read_boot_list, som_preset
from tan.commands.flash_ram_sessions import RamSessions, Refusal
from tan.core import jlink_session as js
from tan.core import ram_shared_memory as sm
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tan.core.atoc_table import UNREADABLE
from tan.core.boot_list_read import board_region
from tan.core.ram_run import Apertures, RamImage, parse_elf
from tan.envelope import Issue

CODE_USED_BY_A32 = "flash.ram-memory-used-by-a32"


def _dtcm_global(sdk_root: str | None, silicon: str | None, core_id: str) -> int | None:
    """`dtcm_global_base` of the core in the SoC metadata; `None` when it is not there."""
    parts = (silicon or "").split(":")
    if not sdk_root or len(parts) != 3:
        return None
    path = os.path.join(sdk_root, "metadata", "socs", parts[0], parts[1], f"{parts[2]}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            cores = json.load(fh)["cores"]
        bases = [c.get("dtcm_global_base") for c in cores if str(c.get("id")).upper() == core_id.upper()]
    except (OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError):
        return None
    return bases[0] if len(bases) == 1 and type(bases[0]) is int else None


def plan(
    ctx: Any, core_id: str, silicon: str | None, elf: bytes, image: RamImage, apertures: Apertures
) -> sm.SharedMemory:
    """What the image uses besides its TCM; starts nothing."""
    return sm.shared_memory(
        parse_elf(elf), elf, image, apertures, _dtcm_global(ctx.sdk_root, silicon, core_id))


def preview(shared: sm.SharedMemory) -> str:
    """For a run that ends before the board is touched."""
    return (f"; the image uses {shared.words()}, so tan reads the board's boot list before it loads"
            if shared.ranges else "")


def _region(ctx: Any) -> AtocRegion:
    path = os.path.join(ctx.sdk_root or "", "metadata", "e1m_modules", f"{ctx.sku}.yaml")
    preset = som_preset(path) if ctx.sdk_root and ctx.sku else None
    if preset is None:
        raise AtocRegionError(f"there is no usable alp-sdk metadata for {ctx.sku or 'this board'}")
    return board_region({ctx.sku: preset.get("memory_map")})


class _Stopped(Exception):
    """The probe or the board is not the one of the checks before: nothing may be loaded."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.text)
        self.refusal = refusal


def _look(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> sm.SharedMemory:
    def ask(label: str, script: str, **job: Any) -> js.SessionResult:
        res = sessions.read_memory(label, script, **job)
        refusal = sessions.probe_refusal(res)
        if refusal is None and res.cause is js.Cause.WRONG_CHIP:
            refusal = Refusal(f"{res.message()} Nothing was loaded.")
        if refusal is not None:
            raise _Stopped(refusal)
        if not res.ok:
            raise NotRead(res.message() or res.problem or res.outcome.value)
        return res

    try:
        region = _region(ctx)
    except AtocRegionError as err:
        return sm.unknown(shared, "the alp-sdk metadata does not say where the board keeps its boot "
                          "list", str(err))
    options = sessions.options[: sessions.options.index("-ExitOnError")]
    try:
        return sm.judge_list(shared, read_boot_list(ask, sessions.pre, options, region))
    except NotRead as err:
        return sm.unknown(shared, sm.NOT_READABLE, str(err), UNREADABLE)


def check(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> Refusal | None:
    """Why the image must not be loaded, or `None`. When tan cannot tell, that is a warning."""
    if not shared.ranges:
        return None
    try:
        found = _look(sessions, ctx, shared)
    except _Stopped as err:
        return err.refusal
    sessions.report["ram"]["sharedMemory"] = found.data()
    if found.a32 == sm.IN_LIST:
        return Refusal(sm.stop_words(found), CODE_USED_BY_A32)
    if found.a32 == sm.UNKNOWN:
        sessions.notes.append(Issue("flash.ram-a32-unknown", "warning", sm.unknown_words(found)))
    return None
