# SPDX-License-Identifier: Apache-2.0
"""The check in front of a `tan flash --ram` load that a program on the A32 cores does not use
the same memory (tan-cli#1699): the metadata, the read of the boot list and the outcome.
`tan.core.ram_shared_memory` decides. An image that needs only the core's ITCM and DTCM starts
no session here."""
from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from typing import Any

from tan.commands import flash_ram_halt
from tan.commands.boot_list_reader import NotRead, read_boot_list, read_halted_list, som_preset
from tan.commands.flash_ram_sessions import RamSessions, Refusal, transcript_note, unproven_core
from tan.core import jlink_session as js
from tan.core import ram_shared_memory as sm
from tan.core.atoc_region import AtocRegion, AtocRegionError
from tan.core.atoc_table import UNREADABLE, AtocTable
from tan.core.boot_list_read import board_region
from tan.core.boot_list_report import CHECK_AND_REPEAT
from tan.core.dts_shared_regions import DtsRegions, shared_regions
from tan.core.ram_load_check import describe_fallbacks, reset_fallbacks, reset_words
from tan.core.ram_run import (
    CODE_CORE_UNCONFIRMED, Apertures, RamImage, parse_elf,
)
from tan.envelope import Issue

CODE_USED_BY_A32 = "flash.ram-memory-used-by-a32"
_CODE_UNKNOWN = "flash.ram-a32-unknown"
#: A `zephyr.dts` of an AEN build has about 200 KiB.
_DTS_LIMIT = 8 * 1024 * 1024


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


def _devicetree(elf_path: str) -> DtsRegions:
    """What the `zephyr.dts` beside the ELF file names (tan-cli#1734). Without the file there is
    nothing to add."""
    path = os.path.join(os.path.dirname(elf_path), "zephyr.dts")
    try:
        found = os.stat(path)
        # A pipe would block the run.
        if not stat.S_ISREG(found.st_mode) or found.st_size > _DTS_LIMIT:
            return DtsRegions(problem="it is not a file of a usable size")
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        return DtsRegions()
    except OSError as err:
        return DtsRegions(problem=f"it cannot be read ({err.strerror or type(err).__name__})")
    return shared_regions(text)


def plan(
    ctx: Any, core_id: str, silicon: str | None, elf: bytes, image: RamImage, apertures: Apertures,
    elf_path: str,
) -> sm.SharedMemory:
    """What the image uses besides its TCM; starts nothing."""
    return sm.shared_memory(
        parse_elf(elf), elf, image, apertures, _dtcm_global(ctx.sdk_root, silicon, core_id),
        _devicetree(elf_path))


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


def _session_refusal(
    sessions: RamSessions, label: str, res: js.SessionResult, halted: bool = False
) -> Refusal | None:
    """Why nothing may be loaded after the session `label`, or `None`. "tan cannot tell" is only
    for a session that ended well and proves the attached core: after any other one, or a reset,
    the core check in front of it is no proof any more, and Linux may be starting just now. `halted`: the
    load comes next, so the session has to prove as much as the halt check."""
    refusal = sessions.probe_refusal(res)
    if refusal is not None:
        return refusal
    note = transcript_note(sessions.report, label)
    if res.cause is js.Cause.WRONG_CHIP:
        return Refusal(f"{res.message()} Nothing was loaded.{note}")
    resets = list(filter(None, (describe_fallbacks(reset_fallbacks(o.text)) for o in res.outputs)))
    unproven = _unproven(sessions, res) if halted else unproven_core(res.facts)
    if res.ok and unproven is None and not resets:
        return None
    said = res.message()
    if resets:
        if res.cause is js.Cause.CORE_UNREACHABLE:  # its sentence tells the reset once more
            said = "J-Link could not connect to the core either. Run the command again."
        did, told = reset_words(reset_fallbacks("\n".join(o.text for o in res.outputs)))
        why = (f"J-Link {did} the board while it connected ({', '.join(resets)}) to read the boot "
               f"list, so tan no longer knows what the board runs. {told}")
        after = said or "Run the command again."
    else:
        why = "the session that reads the boot list of the board failed"
        found = (halted and unproven) or res.problem or unproven or res.outcome.value
        why += "." if said else f": {found.rstrip('.')}."
        after = said or CHECK_AND_REPEAT
    return Refusal(f"Nothing was loaded: {why} {after}{note}", CODE_CORE_UNCONFIRMED)


def _unproven(sessions: RamSessions, res: js.SessionResult) -> str | None:
    other = "J-Link did not name the core that tan checked" if sessions.astray else None
    return sessions.unproven(res) or other or (None if res.stopped else js.MAY_STILL_RUN)


def _look(
    sessions: RamSessions, ctx: Any, shared: sm.SharedMemory, halted: bool = False
) -> sm.SharedMemory:
    run = sessions.read_halted if halted else sessions.read_memory

    def ask(label: str, script: str, **job: Any) -> js.SessionResult:
        res = run(label, script, **job)
        refusal = _session_refusal(sessions, label, res, halted)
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
        read = read_halted_list if halted else read_boot_list
        return sm.judge_list(shared, *read(ask, sessions.pre, options, region))
    except NotRead as err:
        return sm.judge_list(shared, AtocTable(UNREADABLE, str(err)), err.a32)


def check(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> Refusal | None:
    """Why the image must not be loaded, or `None`. When tan cannot tell, that is a warning, which
    is given only when the image is really loaded. The core runs during this read. While its program
    crashes all the time, single words can read as 0, and `check_halted` reads the list again."""
    return _judge(sessions, ctx, shared, halted=False)


def halt(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> Refusal | None:
    """The halt check, and behind it `check_halted`. The core stays halted."""
    return flash_ram_halt.halt_core(sessions) or check_halted(sessions, ctx, shared)


def check_halted(sessions: RamSessions, ctx: Any, shared: sm.SharedMemory) -> Refusal | None:
    """After the halt check, only when the list that `check` read does not tell: this answer replaces the
    first one, and may still be "tan cannot tell". A good list without an A32 program is not read again,
    because its checksum proves it, and neither is one whose reason is not on the board: the metadata,
    or the ELF file."""
    before = sessions.report["ram"]["sharedMemory"]
    if before["a32"] != sm.UNKNOWN or before["bootListState"] is None:
        return None
    refusal = _judge(sessions, ctx, shared, halted=True)
    return refusal and replace(refusal, tell_released=True)


def _judge(
    sessions: RamSessions, ctx: Any, shared: sm.SharedMemory, halted: bool
) -> Refusal | None:
    sessions.load_notes = [n for n in sessions.load_notes if n.code != _CODE_UNKNOWN]
    try:
        found = _look(sessions, ctx, shared, halted) if shared.ranges else shared
    except _Stopped as err:
        found = sm.unknown(shared, sm.NOT_READABLE, err.refusal.text, UNREADABLE)
        sessions.report["ram"]["sharedMemory"] = found.data()
        return err.refusal
    sessions.report["ram"]["sharedMemory"] = found.data()
    if found.a32 == sm.IN_LIST:
        return Refusal(sm.stop_words(found), CODE_USED_BY_A32)
    if found.a32 == sm.UNKNOWN:
        sessions.load_notes.append(
            Issue(_CODE_UNKNOWN, "warning",
                  sm.unknown_words(found) + _linux_may_start(sessions)))
    return None


def _linux_may_start(sessions: RamSessions) -> str:
    """After a reset in the core check a Linux on the board starts again while tan works."""
    resets = sessions.report["jlink"].get("resetFallbacks") or {}
    if "coreCheck" not in resets.get("sessions", ()):
        return ""
    return (f" J-Link {reset_words(resets)[0]} the board in the core check, so Linux may just be "
            "starting.")
