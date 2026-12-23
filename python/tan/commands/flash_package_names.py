# SPDX-License-Identifier: Apache-2.0
"""Which programs the boot package of a Flow D entry names (tan-cli#1712).

A package that tan signs has the names that tan gives it. A package that the manifest supplies has
its own names, such as `ALP-HE` for the slice `m55_he`, so they are read from the file."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tan.core import atoc_table
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_replacement import replacement_detail, resident_entries, written_entries
from tan.core.flash_plan import FlashPlanError, fa_str, fa_str_checked


def supplied(flash_args: Any, report: dict[str, Any]) -> bool:
    """The manifest supplies the package; tan did not sign it and will not. The block `atoc` is
    there when tan signed, also when the map of the signing tool lists no entry."""
    return "atoc" not in report and any(
        fa_str(flash_args, key) is not None for key in ("atoc", "atoc_map", "atoc_address"))


def _signed(report: dict[str, Any]) -> tuple[str, ...]:
    return tuple(e["name"] for e in report.get("atoc", {}).get("entries", ()))


def names(
    flash_args: Any, report: dict[str, Any], entry_id: str, co_ids: Sequence[str],
    device_config: bool,
) -> tuple[str, ...] | None:
    """`None` when the supplied package cannot be read: then no name is known."""
    if supplied(flash_args, report):
        return _names_in_file(flash_args)
    return _signed(report) or written_entries(entry_id, *co_ids, device_config=device_config)


def _names_in_file(flash_args: Any) -> tuple[str, ...] | None:
    try:
        path = fa_str(flash_args, "atoc")
        address = fa_str_checked(flash_args, "atoc_address", True)
        if path is None or address is None:
            return None
        start, data = int(address, 16), Path(path).read_bytes()
    except (OSError, ValueError, FlashPlanError):
        return None
    table = atoc_table.parse_package(data, AtocRegion(0, start, start + len(data)))
    return tuple(e.name for e in table.entries) if table.state == atoc_table.OK else None


def detail(
    ctx: Any, flash_args: Any, report: dict[str, Any], entry_id: str, co_ids: Sequence[str],
) -> str:
    """What the write does to the boot list, for the refusal and the preview."""
    device_config = not ctx.no_device_config
    return replacement_detail(
        names(flash_args, report, entry_id, co_ids, device_config),
        resident_entries(flash_args),
        device_config=device_config,
        left_out=ctx.left_out_slices,
        supplied=supplied(flash_args, report),
    )
