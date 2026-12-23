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
from tan.commands.flash_ram_sessions import RamSessions, Refusal, transcript_note
from tan.core import jlink_session as js
from tan.core import ram_shared_memory as sm
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tan.core.atoc_table import UNREADABLE, AtocTable
from tan.core.boot_list_read import board_region
from tan.core.boot_list_report import CHECK_AND_REPEAT
from tan.core.jlink_output import JlinkFacts, session_problem
from tan.core.ram_load_check import describe_fallbacks, reset_fallbacks
from tan.core.ram_run import (
    CODE_CORE_UNCONFIRMED, Apertures, RamImage, ap_verdict, parse_elf,
)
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
    """A session failed, so what the checks before it proved may no longer hold: nothing may be
    loaded."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.text)
        self.refusal = refusal


def unproven_core(facts: JlinkFacts) -> str | None:
    """Why the output does not prove that J-Link was attached to the right core to the end, or
    `None`. An exit status of 0 proves nothing: J-Link also gives it without a probe or a core."""
    problem = session_problem(facts)
    if problem is not None:
        return problem
    if facts.core_error or facts.attached is None:
        return "J-Link found no core"
    return "J-Link attached to the M55-HP core" if ap_verdict(facts.attached) == "hp" else None


def _session_refusal(sessions: RamSessions, label: str, res: js.SessionResult) -> Refusal | None:
    """Why nothing may be loaded after the session `label`, or `None`. "tan cannot tell" is only
    for a session that ended well and proves the attached core: after any other one, or a reset,
    the core check in front of it is no proof any more, and Linux may be starting just now."""
    refusal = sessions.probe_refusal(res)
    if refusal is not None:
        return refusal
    note = transcript_note(sessions.report, label)
    if res.cause is js.Cause.WRONG_CHIP:
        return Refusal(f"{res.message()} Nothing was loaded.{note}")
    resets = list(filter(None, (describe_fallbacks(reset_fallbacks(o.text)) for o in res.outputs)))
    unproven = unproven_core(res.facts)
    if res.ok and unproven is None and not resets:
        return None
    said = res.message()
    if resets:
        if res.cause is js.Cause.CORE_UNREACHABLE:  # its sentence tells the reset once more
            said = ("The probe also could not connect to the core. Check the debug cable, switch the "
                    "board off and on and run the command again.")
        why = (f"J-Link reset the board on its own ({', '.join(resets)}) while tan read the boot list, "
               "so tan no longer knows what the board runs.")
        after = said or "Switch the board off and on and run the command again."
    else:
        why = "the session that reads the boot list of the board failed"
        found = res.problem or unproven or res.outcome.value
        why += "." if said else f": {found.rstrip('.')}."
        after = said or CHECK_AND_REPEAT
    return Refusal(f"Nothing was loaded: {why} {after}{note}", CODE_CORE_UNCONFIRMED)


def _look(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> sm.SharedMemory:
    def ask(label: str, script: str, **job: Any) -> js.SessionResult:
        res = sessions.read_memory(label, script, **job)
        refusal = _session_refusal(sessions, label, res)
        if refusal is not None:
            raise _Stopped(refusal)
        return res

    try:
        region = _region(ctx)
    except AtocRegionError as err:
        return sm.unknown(shared, "the alp-sdk metadata does not say where the board keeps its boot "
                          "list", str(err))
    options = sessions.options[: sessions.options.index("-ExitOnError")]
    try:
        return sm.judge_list(shared, *read_boot_list(ask, sessions.pre, options, region))
    except NotRead as err:
        return sm.judge_list(shared, AtocTable(UNREADABLE, str(err)), err.a32)


def check(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> Refusal | None:
    """Why the image must not be loaded, or `None`. When tan cannot tell, that is a warning, which
    is given only when the image is really loaded."""
    try:
        found = _look(sessions, ctx, shared) if shared.ranges else shared
    except _Stopped as err:
        found = sm.unknown(shared, sm.NOT_READABLE, err.refusal.text, UNREADABLE)
        sessions.report["ram"]["sharedMemory"] = found.data()
        return err.refusal
    sessions.report["ram"]["sharedMemory"] = found.data()
    if found.a32 == sm.IN_LIST:
        return Refusal(sm.stop_words(found), CODE_USED_BY_A32)
    if found.a32 == sm.UNKNOWN:
        sessions.load_notes.append(
            Issue("flash.ram-a32-unknown", "warning", sm.unknown_words(found)))
    return None
