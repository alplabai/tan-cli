# SPDX-License-Identifier: Apache-2.0
"""Pure functions that keep the bytes beside an image in its flash sectors (tan-cli#1712).

J-Link's MRAM loader rewrites whole 16 KiB sectors and fills the bytes that a file does not
supply with 0xFF. So the partly covered ("edge") sectors are read first, and each image is
written as whole sectors: the old bytes, with the image on top. Used by
`tan.commands.flash_sector_guard`.

"Padding" is every byte of a written sector that is not an image byte.

**When padding looks erased.** Padding is judged in blocks of 16 bytes, aligned to the address.
A block looks erased when it is all 0xFF now and was not all 0xFF before. Where an image starts
or ends inside a block, only the padding bytes of that block are judged, even if it is a single
byte: a short piece can be the only data the loader could destroy in that sector, so skipping it
could hide a real loss. The price is a possible false alarm when a program itself writes 0xFF
there.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass

from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import (
    SECTOR_BYTES, SectorOverlapError, find_overlaps, hex_addr, sector_span,
)
from tan.core.raw_write import RawError, RawSpec, validate_ranges

#: The aligned block that decides whether padding looks erased.
ERASE_BLOCK_BYTES = 16

SAME = "same"
LOOKS_ERASED = "looks-erased"
DIFFERENT = "different"

_ADDRESS_LIMIT = 1 << 32


class SectorPadError(FlashPlanError):
    """Input from which no safe whole-sector write can be built."""


@dataclass(frozen=True)
class Region:
    """Where one image goes."""

    name: str
    address: int
    size: int

    @property
    def end(self) -> int:
        return self.address + self.size


@dataclass(frozen=True)
class SectorImage:
    """One image as whole sectors: `data` starts at the sector boundary `address`."""

    region: Region
    address: int
    data: bytes


@dataclass(frozen=True)
class Difference:
    """How many bytes differ, and the address of the first one."""

    count: int = 0
    first: int | None = None

    def __add__(self, other: Difference) -> Difference:
        firsts = [d.first for d in (self, other) if d.first is not None]
        return Difference(self.count + other.count, min(firsts, default=None))


@dataclass(frozen=True)
class SectorCompare:
    """The compare after a write. `other` is information only."""

    image: Difference
    erased: Difference
    other: Difference

    @property
    def ok(self) -> bool:
        return not self.image.count and not self.erased.count


def whole_sectors(region: Region) -> tuple[int, int]:
    """`[first, end)` of the sectors that a write of `region` touches."""
    span = sector_span(region.address, region.size)
    return int(span["first"], 16), int(span["end"], 16)


def edge_sectors(regions: Sequence[Region], mram: tuple[int, int] | None = None) -> list[int]:
    """The sorted base addresses of all partly covered sectors. Refuses an empty image, one
    outside the 32-bit address space or outside `mram` (`(base, size)`, when it is known), and
    images that share a sector."""
    for r in regions:
        if r.size <= 0:
            raise SectorPadError(f"the {r.name} image is empty")
        if r.address < 0 or r.end > _ADDRESS_LIMIT:
            raise SectorPadError(f"the {r.name} image does not fit in the 32-bit address space")
    overlaps = find_overlaps(
        [{"name": r.name, "address": hex_addr(r.address), "size": r.size} for r in regions]
    )
    if overlaps:
        raise SectorOverlapError("; ".join(overlaps))
    spans = [(r, *whole_sectors(r)) for r in regions]
    if mram is not None and spans:
        base, size = mram
        try:
            validate_ranges([RawSpec(r.name, lo, hi - lo) for r, lo, hi in spans], size, base)
        except RawError as err:
            raise SectorPadError(str(err)) from None
    edges: set[int] = set()
    for r, lo, hi in spans:
        if r.address != lo:
            edges.add(lo)
        if r.end != hi:
            edges.add(hi - SECTOR_BYTES)
    return sorted(edges)


def build_sector_image(region: Region, data: bytes, old: Mapping[int, bytes]) -> SectorImage:
    """`data` as whole sectors, on top of the `old` bytes of its edge sectors (by base
    address). Refuses a missing or incomplete old sector: it is never replaced by a guess."""
    edges = edge_sectors([region])
    if len(data) != region.size:
        raise SectorPadError(
            f"the {region.name} image has {len(data)} bytes, but {region.size} were planned"
        )
    lo, hi = whole_sectors(region)
    out = bytearray(hi - lo)
    for base in edges:
        sector = old.get(base)
        if sector is None:
            raise SectorPadError(f"the old bytes of the sector at {hex_addr(base)} are missing")
        if len(sector) != SECTOR_BYTES:
            raise SectorPadError(
                f"the old bytes of the sector at {hex_addr(base)} have the wrong length: "
                f"{len(sector)} instead of {SECTOR_BYTES}"
            )
        out[base - lo : base - lo + SECTOR_BYTES] = sector
    out[region.address - lo : region.end - lo] = data
    return SectorImage(region, lo, bytes(out))


def compare_sectors(planned: SectorImage, board: bytes) -> SectorCompare:
    """Compare what was written with what the board holds now, over the whole sectors."""
    _same_length(planned.data, board, planned.address)
    lo = planned.region.address - planned.address
    hi = planned.region.end - planned.address
    erased, other = _padding_changes(planned.data, board, planned.address, planned.region)
    return SectorCompare(
        image=_difference(planned.data[lo:hi], board[lo:hi], planned.region.address),
        erased=erased,
        other=other,
    )


def judge_saved_sector(address: int, saved: bytes, board: bytes, region: Region) -> str:
    """For a later run: the padding of one saved sector against the board, as `SAME`,
    `LOOKS_ERASED` or `DIFFERENT`. `region` is the image of the SAVED record, because it decides
    which bytes are padding. One erased block is enough for `LOOKS_ERASED`, whatever else
    differs."""
    _same_length(saved, board, address)
    erased, other = _padding_changes(saved, board, address, region)
    if erased.count:
        return LOOKS_ERASED
    return DIFFERENT if other.count else SAME


def _same_length(expected: bytes, board: bytes, address: int) -> None:
    if len(expected) != len(board):
        raise SectorPadError(
            f"the read at {hex_addr(address)} has {len(board)} bytes instead of {len(expected)}"
        )


def _difference(before: bytes, now: bytes, address: int) -> Difference:
    if before == now:
        return Difference()
    offsets = [i for i, (a, b) in enumerate(zip(before, now)) if a != b]
    return Difference(len(offsets), address + offsets[0])


def _padding_changes(
    before: bytes, now: bytes, address: int, region: Region
) -> tuple[Difference, Difference]:
    """`(erased, other)` over the padding bytes of the data at `address`."""
    erased = other = Difference()
    end = address + len(before)
    for start, stop in ((address, min(region.address, end)), (max(region.end, address), end)):
        for lo, hi in _blocks(start, stop):
            was, is_now = before[lo - address : hi - address], now[lo - address : hi - address]
            changed = _difference(was, is_now, lo)
            if is_now.count(0xFF) == len(is_now):
                erased += changed
            else:
                other += changed
    return erased, other


def _blocks(start: int, stop: int) -> Iterator[tuple[int, int]]:
    """`[start, stop)` cut at every aligned `ERASE_BLOCK_BYTES` boundary."""
    while start < stop:
        cut = min(stop, start - start % ERASE_BLOCK_BYTES + ERASE_BLOCK_BYTES)
        yield start, cut
        start = cut
