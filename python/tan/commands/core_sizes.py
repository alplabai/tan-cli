# SPDX-License-Identifier: Apache-2.0
"""Where the sizes for `tan.core.core_proof` come from (tan-cli#1756): the SDK metadata of the SKU.
Only without a manifest, or for an E8 that the SDK does not describe, the values that were measured
on an E8 (`probe_plan.AEN_DTCMCR`)."""
from __future__ import annotations

import os
from typing import Any

from tan.core import core_proof, dhcsr
from tan.core import probe_plan as pp
from tan.core.jlink_crash import last_start
from tan.core.ram_run import E8_SILICON
from tan.core.size import resolve_variant, sram_banks


def from_sdk(sdk_root: str | None, sku: str | None) -> dict[str, float]:
    """Empty when the SDK does not say them: then nothing can be proven."""
    from tan.commands.build_output import read_sdk_som_and_soc

    metadata = os.path.join(sdk_root, "metadata") if sdk_root else ""
    if not (sku and os.path.isdir(metadata)):
        return {}
    walked = read_sdk_som_and_soc(metadata, sku)
    variant = resolve_variant(walked[1], sku, walked[2]) if walked else None
    return core_proof.sizes(sram_banks(variant)) if variant else {}


def for_probe(run: Any) -> dict[str, float]:
    """`run`: `probe_cmd._Run`."""
    from tan.commands.build_output import resolve_metadata_sdk_root

    if run.report["manifestPresent"]:
        root = resolve_metadata_sdk_root(run.where[1], run.where[0])
        found = from_sdk(str(root) if root else None, run.part[0])
        if found or (run.report.get("apPin") or {}).get("silicon") != E8_SILICON:
            return found
    return {core: core_proof.size_kb(word) for core, word in pp.AEN_DTCMCR.items()}


def of_probe(run: Any, out: Any, claim: str | None) -> tuple[dict[str, Any], str | None]:
    """`(coreProof, why tan returns no registers)` for the halt session `out` of `tan probe regs`."""
    text = last_start(out.stdout, out.stderr)
    halted = dhcsr.proves_halt(next(iter(dhcsr.samples(text)), None))
    known = for_probe(run)
    found = core_proof.proof(text if halted else "", claim, known)
    why = core_proof.other_core(found, known)
    what = "the project is" if run.taken.core else "--core and the project are"
    return found, why and (
        f"{why}, so tan returns no registers. Check that {what} for the connected module")


def in_halt_check(outcome: Any, halted: bool, ctx: Any, device: str | None) -> dict[str, Any]:
    """`coreProof` of the halt check before an MRAM write. It is only reported. `device`: the J-Link
    flash device, which decides the core that J-Link halts; the slice does not."""
    text = f"{outcome.stdout}\n{outcome.stderr}" if halted else ""
    return core_proof.proof(text, core_proof.of_device(device), from_sdk(ctx.sdk_root, ctx.sku))
