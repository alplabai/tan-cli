# SPDX-License-Identifier: Apache-2.0
"""Which access port `tan flash --ram` gives J-Link for the M55-HE, or why it refuses (tan-cli#1753)."""
from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

from tan.core import probe_plan, ram_port
from tan.core.link_refusal import RAM_RUN_ONLY_METHOD
from tan.core.size import resolve_variant

#: `flash_cmd.NO_FLASH_METHOD`: only `tan build --board` writes it, for a board target without a module.
_BOARD_BUILD_WITHOUT_MODULE = "none"


def he_ap_for(silicon: str | None) -> int | None:
    """The proven access port of the M55-HE of this part, by the rule of `tan probe`, or `None`."""
    return probe_plan.ap_pin("m55_he", silicon, manifest_present=True)[0]


def _part(ctx: Any) -> tuple[str | None, Any]:
    """`(part, what the alp-sdk metadata has for the SKU)`. Raises `PartConflict`."""
    from tan.commands.build_output import read_sdk_som_and_soc

    metadata = os.path.join(ctx.sdk_root, "metadata") if ctx.sdk_root else ""
    walked = None
    if metadata and ctx.sku and os.path.isdir(metadata):
        walked = read_sdk_som_and_soc(metadata, ctx.sku)
    return probe_plan.manifest_part(ctx.sku, walked[0] if walked else None, ctx.silicon), walked


def _unproven(ctx: Any, target: Any, silicon: str, walked: Any) -> str:
    variant = resolve_variant(walked[1], ctx.sku, walked[2]) if walked else None
    # A key without a value: alp-sdk knows that J-Link has no flash device for this part.
    known = [args["jlink_flash_device"] for args in (target.flash_args, (variant or {}).get("debug"))
             if isinstance(args, dict) and "jlink_flash_device" in args]
    return ram_port.unproven(ctx.sku, silicon, all(known), target.flash_method == RAM_RUN_ONLY_METHOD)


def find(ctx: Any, target: Any) -> tuple[int | None, str | None]:
    """`(port, None)` or `(None, why the run is refused)`. Reads only files."""
    from tan.commands.build_output import _unsupported_preset_note

    try:
        silicon, walked = _part(ctx)
    except probe_plan.PartConflict as err:
        return None, f"{err}."
    if silicon is None and not ctx.sku:
        return None, ram_port.no_module(target.flash_method == _BOARD_BUILD_WITHOUT_MODULE)
    if silicon is None:
        metadata = os.path.join(ctx.sdk_root or "", "metadata")
        preset = os.path.join(metadata, "e1m_modules", f"{ctx.sku}.yaml")
        return None, ram_port.unknown_part(ctx.sku, metadata, _unsupported_preset_note(preset))
    port = he_ap_for(silicon)
    return (port, None) if port is not None else (None, _unproven(ctx, target, silicon, walked))


def instead_of_ram(sdk_root: str | None, manifest: Any) -> str | None:
    """For `tan flash` without --ram: what to do with a program for the RAM when `--ram` refuses the part
    too, else `None`. Without it the two commands send the user to each other."""
    ram_only = next((s for s in manifest.slices if s.flash_method == RAM_RUN_ONLY_METHOD), None)
    if ram_only is None:
        return None
    ctx = SimpleNamespace(sdk_root=sdk_root, sku=manifest.sku, silicon=manifest.silicon)
    try:
        silicon, walked = _part(ctx)
    except probe_plan.PartConflict:
        return None
    if silicon is None or he_ap_for(silicon) is not None:
        return None
    return _unproven(ctx, ram_only, silicon, walked)
