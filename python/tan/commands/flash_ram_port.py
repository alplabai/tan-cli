# SPDX-License-Identifier: Apache-2.0
"""Which access port `tan flash --ram` gives J-Link for the M55-HE, or why it refuses (tan-cli#1753)."""
from __future__ import annotations

import os
from typing import Any

from tan.core import probe_plan, ram_port
from tan.core.size import resolve_variant


def he_ap_for(silicon: str | None) -> int | None:
    """The proven access port of the M55-HE of this part, by the rule of `tan probe`, or `None`."""
    return probe_plan.ap_pin("m55_he", silicon, manifest_present=True)[0]


def find(ctx: Any, flash_args: Any) -> tuple[int | None, str | None]:
    """`(port, None)` or `(None, why the run is refused)`. Reads only files."""
    from tan.commands.build_output import read_sdk_som_and_soc

    metadata = os.path.join(ctx.sdk_root, "metadata") if ctx.sdk_root else None
    notes: list[str] = []
    walked = None
    if metadata and ctx.sku and os.path.isdir(metadata):
        walked = read_sdk_som_and_soc(metadata, ctx.sku, skipped=notes, explain_unsupported=True)
    try:
        silicon = probe_plan.manifest_part(ctx.sku, walked[0] if walked else None, ctx.silicon)
    except probe_plan.PartConflict as err:
        return None, f"{err}."
    if silicon is None:
        return None, ram_port.unknown_part(ctx.sku, metadata, notes)
    port = he_ap_for(silicon)
    if port is not None:
        return port, None
    variant = resolve_variant(walked[1], ctx.sku, walked[2]) if walked else None
    # A key without a value: alp-sdk knows that J-Link has no flash device for this part.
    known = [args["jlink_flash_device"] for args in (flash_args, (variant or {}).get("debug"))
             if isinstance(args, dict) and "jlink_flash_device" in args]
    return None, ram_port.unproven(ctx.sku, silicon, all(known))
