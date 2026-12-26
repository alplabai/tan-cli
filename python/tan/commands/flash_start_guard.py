# SPDX-License-Identifier: Apache-2.0
"""Refuses a program that the module cannot start, before J-Link or SETOOLS starts (tan-cli#1696).
`tan.core.start_table` and `tan.core.mram_link` decide; this reads the files.

**What is checked.** Only the direct start: tan signs the boot list itself, and its entry starts the
M55 core at `slot0_load_address`. This is so for one slice and for each slice of a shared list.

**What is not.** With a boot list that the user supplies (`atoc`, `atoc_map`, `atoc_address`) another
program can be the one that starts, for example MCUboot, and then a signed image in slot0 is right.
The same holds for a core that is no M55, `--raw`, `--ram` (own checks) and the other methods.

No option switches this off."""
from __future__ import annotations

import os
import re
from typing import Any

from tan.commands.flash_mram_guard import mram_link_guard, slot0_address
from tan.commands.flash_package_names import own_package
from tan.core.flash_plan import (
    FLOW_D_METHOD, FlashPlanError, FlashTarget, resolve_artefact_path, resolve_slot0_binary,
)
from tan.core.mram_link import CODE_NOT_MRAM_LINKED
from tan.core.start_table import (
    BUILD_REFUSAL, CODE_CANNOT_START, HEAD_BYTES, PROJECT_REFUSAL, Memory, refusal, selects_mcuboot,
)

#: What `tan build` writes beside the manifest for a project with a `boot:` block.
_BUILT_FOR_MCUBOOT = re.compile(r"^SB_CONFIG_BOOTLOADER_MCUBOOT=y\s*$", re.M)


def _tan_signs(flash_args: Any) -> bool:
    """The condition of the signing itself. A value that it refuses is no boot list either."""
    try:
        return not own_package(flash_args)
    except FlashPlanError:
        return True


def _text(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, ValueError):
        return ""


def _for_mcuboot(ctx: Any, *, built: bool) -> str | None:
    """What to say when the project is for MCUboot. `built`: the manifest names an output file.
    Without one the build itself says which method it used, also when board.yaml has changed since."""
    from tan.core.system_manifest import SystemManifestError, load_yaml_document

    path = ctx.board_yaml or os.path.join(ctx.project_dir or "", "board.yaml")
    try:
        if selects_mcuboot(load_yaml_document(_text(path))):
            return PROJECT_REFUSAL
    except SystemManifestError:
        pass
    conf = "" if built else _text(os.path.join(ctx.build_root, "alp_sysbuild.conf"))
    return BUILD_REFUSAL if _BUILT_FOR_MCUBOOT.search(conf) else None


def project_refusal(target: FlashTarget, method: str, ctx: Any) -> tuple[str, str | None] | None:
    """`(message, issue code)` for a project with the boot method `mcuboot`. Code `None`: an entry
    without an output file has always failed with `flash.entry-failed`."""
    built = bool(target.output_artefact)
    if target.kind != "slice" or not target.id.lower().startswith("m55_"):
        return None
    if method == FLOW_D_METHOD:
        ours = not built or _tan_signs(target.flash_args)
    else:
        ours = not built and method == "zephyr_west_flash" and (ctx.silicon or "").startswith("alif:")
    if not ours or (why := _for_mcuboot(ctx, built=built)) is None:
        return None
    return f"{method}[{target.id}]: refusing -- {why}", CODE_CANNOT_START if built else None


def _memory(ctx: Any, core_id: str) -> Memory:
    from tan.commands import core_sizes, flash_placement

    sizes = {core.lower(): int(kb * 1024)
             for core, kb in core_sizes.from_sdk(ctx.sdk_root, ctx.sku).items()}
    return Memory(flash_placement.mram_window(ctx), sizes.get(core_id.lower()),
                  max(sizes.values(), default=None))


def _start_refusal(ctx: Any, target: FlashTarget, artefact_path: str, slot0: int) -> str | None:
    path = resolve_slot0_binary(artefact_path, os.path.isfile)
    if path is None or not target.id.lower().startswith("m55_") or not _tan_signs(target.flash_args):
        return None
    try:
        with open(path, "rb") as handle:
            size, head = os.path.getsize(path), handle.read(HEAD_BYTES)
    except OSError:
        return None  # refused later, with a message about the file
    message = refusal(head, size, slot0, _memory(ctx, target.id))
    return message and f"{FLOW_D_METHOD}[{target.id}]: refusing -- {message}"


def image_refusal(target: FlashTarget, artefact_path: str, ctx: Any) -> tuple[str, str] | None:
    """`(message, issue code)` for an image of this entry that is linked for another place
    (tan-cli#1371) or cannot start. Nothing has started then: not the listing of the probes, not
    SETOOLS, not J-Link. Only a shape with `slot0_load_address` is checked. Flow A (`west flash`)
    is not: its runner refuses a bad reset vector itself and supports images for the ITCM."""
    images = [(target, artefact_path)] + [
        (co, resolve_artefact_path(co.output_artefact or "", ctx.build_root, ctx.sdk_root, os.path.isfile))
        for co in target.co_slices]
    for one, path in images:
        slot0 = slot0_address(one.flash_args)
        if slot0 is None:
            continue
        if unlinked := mram_link_guard(path, one.id, slot0=slot0):
            return unlinked, CODE_NOT_MRAM_LINKED
        if cannot := _start_refusal(ctx, one, path, slot0):
            return cannot, CODE_CANNOT_START
    return None
