# SPDX-License-Identifier: Apache-2.0
"""What a later flash does with the saved data of a write that did not end well (tan-cli#1712).
Pure. Used by `tan.commands.flash_old_records`.

A partly covered sector is judged in blocks of 16 bytes, cut at every border of the new and the
old images. Only blocks beside the new images count, and from a record only blocks beside its own
images: under an image it holds a program that was to be replaced.

- The board wins when a block there is not all 0xFF, or when no record has data for it.
- A block is MISSING when it is all 0xFF on the board but not in a record, or when the board still
  has exactly the other data there that a failed write left (`Record.changed`). A program can have
  written any other value.
- For a missing block, the newest record with data wins: it saw the board last. A record that saw
  only 0xFF, or the data that an earlier failed write left, has no data for that block.
- When the sector has newer data than the saved copy, the two must not be mixed (`has_newer`).

tan cannot know whether a program erased its own storage or an interrupted flash did it, nor
whether the same board is connected. So the caller asks before it puts data back."""
from __future__ import annotations

import hashlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from tan.core.flash_backup import DONE, KEPT, OPEN, Record, SavedSector
from tan.core.flow_d_report import SECTOR_BYTES
from tan.core.sector_pad import ERASE_BLOCK_BYTES, Region, whole_sectors


@dataclass(frozen=True)
class Missing:
    """`data` of `record` belongs at `address`. `others`: the other records with data there."""

    address: int
    data: bytes
    record: Record
    others: tuple[Record, ...]


def _erased(data: bytes) -> bool:
    return data.count(0xFF) == len(data)


def _sector(record: Record, base: int) -> SavedSector | None:
    return next((s for s in record.sectors if s.address == base and s.state == OPEN), None)


def _inside(regions: Sequence[Region], address: int) -> bool:
    return any(r.address <= address < r.end for r in regions)


def _blocks(base: int, borders: set[int]) -> Iterator[tuple[int, int]]:
    end = base + SECTOR_BYTES
    cuts = sorted({*range(base, end + 1, ERASE_BLOCK_BYTES), *(b for b in borders if base < b < end)})
    return zip(cuts, cuts[1:])


def _borders(regions: Sequence[Region], records: Sequence[Record]) -> set[int]:
    spans = [(r.address, r.end) for r in (*regions, *(i for r in records for i in r.images))]
    spans += [(at, at + len(data)) for r in records for at, data in r.changed]
    return {edge for span in spans for edge in span}


def _left(record: Record, lo: int, hi: int) -> set[bytes]:
    """What the failed write of `record` left in this block."""
    return {data[lo - at : hi - at] for at, data in record.changed if at <= lo < at + len(data)}


def find_missing(
    base: int, board: bytes, regions: Sequence[Region], records: Sequence[Record],
) -> list[Missing]:
    """The missing blocks of the sector at `base`. `regions` are the new images; `records` are the
    `open` ones, the oldest first."""
    mine = [(r, s) for r in records if (s := _sector(r, base)) is not None]
    out = []
    for lo, hi in _blocks(base, _borders(regions, [r for r, _ in mine])) if mine else ():
        if _inside(regions, lo):
            continue
        now, copies = board[lo - base : hi - base], []
        damage: set[bytes] = set()
        for record, sector in mine:
            data = sector.old[lo - base : hi - base]
            if not (_inside(record.images, lo) or _erased(data) or data in damage):
                copies.append((record, data))
            damage |= _left(record, lo, hi)
        if copies and now not in [data for _r, data in copies] and (_erased(now) or now in damage):
            record, data = copies[-1]
            out.append(Missing(lo, data, record, tuple(r for r, _d in copies[:-1])))
    return out


def has_newer(
    base: int, board: bytes, regions: Sequence[Region], records: Sequence[Record],
    missing: Sequence[Missing],
) -> bool:
    """With `missing` back in the sector, does it hold other data than a record that a part of
    `missing` comes from? Then a program wrote there after that record, and its storage would be a
    mix of two times. What a failed write left does not count."""
    filled = fill(base, board, missing)
    sources = {m.record.path: m.record for m in missing}.values()
    for lo, hi in _blocks(base, _borders(regions, records)):
        now = filled[lo - base : hi - base]
        if _inside(regions, lo) or _erased(now) or any(now in _left(r, lo, hi) for r in records):
            continue
        for record in sources:
            sector = _sector(record, base)
            if sector and not _inside(record.images, lo) and (
                    sector.old[lo - base : hi - base] != now):
                return True
    return False


def fill(base: int, board: bytes, missing: Sequence[Missing]) -> bytes:
    """`board` with the missing data in it."""
    out = bytearray(board)
    for block in missing:
        out[block.address - base : block.address - base + len(block.data)] = block.data
    return bytes(out)


def judge_sector(record: Record, base: int, board: bytes, regions: Sequence[Region]) -> str:
    """The new state of one saved sector, from what a new J-Link session read after the write.
    `DONE`: all its data is there. `KEPT`: a new image covers a part of its data. `OPEN`: data of
    it is not on the board."""
    sector = _sector(record, base)
    if sector is None or hashlib.sha256(board).hexdigest() == sector.planned_sha256:
        return DONE
    covered = False
    for lo, hi in _blocks(base, _borders(regions, [record])):
        data = sector.old[lo - base : hi - base]
        if _inside(record.images, lo) or _erased(data) or data == board[lo - base : hi - base]:
            continue
        if not _inside(regions, lo):
            return OPEN
        covered = True
    return KEPT if covered else DONE


def sectors_of(regions: Sequence[Region]) -> set[int]:
    """The base address of every sector that a write of `regions` touches."""
    return {base for r in regions for base in range(*whole_sectors(r), SECTOR_BYTES)}


def data_beside(record: Record, regions: Sequence[Region]) -> set[int]:
    """For a preview: the addresses of the saved bytes of `record` that are beside `regions` in the
    same sectors. Without 0xFF blocks."""
    out: set[int] = set()
    for base in sectors_of(regions):
        sector = _sector(record, base)
        for lo, hi in _blocks(base, _borders(regions, [record])) if sector else ():
            data = sector.old[lo - base : hi - base]
            if not (_inside(regions, lo) or _inside(record.images, lo) or _erased(data)):
                out.update(range(lo, hi))
    return out


def changed_ranges(
    planned: bytes, board: bytes, base: int, region: Region,
) -> list[tuple[int, bytes]]:
    """`(address, data)` of the blocks beside `region` that have other data than planned, over
    all sectors from `base`. Blocks that follow each other are one range. Not the blocks that are
    all 0xFF: these show themselves, and a program can write new data there later."""
    out: list[tuple[int, bytes]] = []
    for sector in range(base, base + len(planned), SECTOR_BYTES):
        for lo, hi in _blocks(sector, {region.address, region.end}):
            now = board[lo - base : hi - base]
            if _inside([region], lo) or _erased(now) or planned[lo - base : hi - base] == now:
                continue
            if out and out[-1][0] + len(out[-1][1]) == lo:
                out[-1] = (out[-1][0], out[-1][1] + now)
            else:
                out.append((lo, now))
    return out
