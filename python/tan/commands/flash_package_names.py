# SPDX-License-Identifier: Apache-2.0
"""Which programs the boot package of a Flow D entry names (tan-cli#1712).

A package that tan signs has the names that tan gives it. A package that the manifest supplies has
its own names, such as `ALP-HE` for the slice `m55_he`, so they are read from the file."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tan.core import atoc_table
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_replacement import (
    DEVICE_ENTRY, replacement_detail, resident_entries, written_entries,
)
from tan.core.flash_plan import FlashPlanError, fa_str, fa_str_checked


def supplied(flash_args: Any, report: dict[str, Any]) -> bool:
    """The manifest supplies the package; tan did not sign it and will not. The block `atoc` is
    there when tan signed, also when the map of the signing tool lists no entry."""
    return "atoc" not in report and any(
        fa_str(flash_args, key) is not None for key in ("atoc", "atoc_map", "atoc_address"))


def own_package(flash_args: Any) -> bool:
    """The manifest brings a boot package, so tan does not sign one. A value that is no text counts as
    absent for `atoc` and `atoc_map`; for `atoc_address` it raises `FlashPlanError`."""
    return (fa_str(flash_args, "atoc") is not None or fa_str(flash_args, "atoc_map") is not None
            or fa_str_checked(flash_args, "atoc_address", True) is not None)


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


def keeps_place(
    flash_args: Any, report: dict[str, Any], entry_id: str, co_ids: Sequence[str],
    device_config: bool, writes: Sequence[dict[str, Any]],
) -> Callable[[str, int, int | None], bool]:
    """`(name, address, size)` of a resident program: must this run leave its place alone? No, when
    the new package names it and does not start a program from there that this run does not write.
    tan signs only programs that the same run writes. Of a supplied package that cannot be read,
    only `DEVICE` is known to be replaced, because it is a part of every package."""
    if not supplied(flash_args, report):
        named = names(flash_args, report, entry_id, co_ids, device_config) or ()
        return lambda name, _address, _size: name not in named
    entries = _entries_in_file(flash_args)
    if entries is None:
        return lambda name, _address, _size: name != DEVICE_ENTRY
    others = _elsewhere(flash_args, writes)

    def keeps(name: str, address: int, size: int | None) -> bool:
        return name not in {e.name for e in entries} or any(
            e.image_address < address + (size or 1) and address < e.image_end for e in others)

    return keeps


def _elsewhere(
    flash_args: Any, writes: Sequence[dict[str, Any]],
) -> list[atoc_table.AtocEntry]:
    """The programs that the supplied package starts and this run does not write. A program inside
    the range of another write is overwritten by it, not written."""
    starts = {int(w["address"], 16) for w in writes if w.get("address")}
    package = int(fa_str_checked(flash_args, "atoc_address", True) or "0", 16)
    return [
        e for e in _entries_in_file(flash_args) or ()
        if e.image_address < package and e.image_address not in starts]


def must_stay(
    flash_args: Any, report: dict[str, Any], writes: Sequence[dict[str, Any]],
) -> list[tuple[str, int, int]]:
    """`(name, address, size)` of such programs. They must be on the board already, so no write may
    share a sector with one. A program completely inside one write is left out: one file can hold
    several programs."""
    if not supplied(flash_args, report):
        return []
    ranges = [(int(w["address"], 16), int(w["address"], 16) + (w.get("size") or 0))
              for w in writes if w.get("address")]
    return [
        (e.name, e.image_address, e.image_end - e.image_address)
        for e in _elsewhere(flash_args, writes)
        if not any(low <= e.image_address and e.image_end <= high for low, high in ranges)]


def _names_in_file(flash_args: Any) -> tuple[str, ...] | None:
    entries = _entries_in_file(flash_args)
    return None if entries is None else tuple(e.name for e in entries)


def _entries_in_file(flash_args: Any) -> tuple[atoc_table.AtocEntry, ...] | None:
    try:
        path = fa_str(flash_args, "atoc")
        address = fa_str_checked(flash_args, "atoc_address", True)
        if path is None or address is None:
            return None
        start, data = int(address, 16), Path(path).read_bytes()
    except (OSError, ValueError, FlashPlanError):
        return None
    table = atoc_table.parse_package(data, AtocRegion(0, start, start + len(data)))
    return table.entries if table.state == atoc_table.OK else None


def detail(
    ctx: Any, flash_args: Any, report: dict[str, Any], entry_id: str, co_ids: Sequence[str],
    read_first: bool = False,
) -> str:
    """What the write does to the boot list, for the refusal and the preview. `read_first`: the real
    run reads the list of the board before it writes."""
    device_config = not ctx.no_device_config
    return replacement_detail(
        names(flash_args, report, entry_id, co_ids, device_config),
        resident_entries(flash_args),
        device_config=device_config,
        left_out=ctx.left_out_slices,
        supplied=supplied(flash_args, report),
        read_first=read_first,
    )
