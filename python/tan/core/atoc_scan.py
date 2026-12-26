# SPDX-License-Identifier: Apache-2.0
"""The A32 programs in a boot list that `tan.core.atoc_table` refuses (tan-cli#1699). Pure: no
IO; never raises on arbitrary bytes.

The parser drops every entry when one bit of the list is wrong, which is right for a report.
`tan flash --ram` asks something else: can Linux be running? For that an entry that is plainly
there counts, whatever else is wrong. So nothing here is proven: use it only to refuse."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from tan.core.atoc_table import (
    _CORES,
    _ENTRY_LEN,
    _HEADER_LEN,
    _MAX_ENTRIES,
    _SIGNATURE_STEM,
    _TRAILER_LEN,
    CORE_MASK,
    TYPE_APP,
)


@dataclass(frozen=True)
class RawEntry:
    """The fields of `AtocEntry` that the entry itself has."""

    name: str
    type: int
    flags: int
    core: str


def _header(data: bytes) -> int | None:
    """The offset of the list's header. The entries end at the trailer, so the header is a whole
    number of entries before it. That also finds it when the trailer is what is wrong."""
    end = len(data) - _TRAILER_LEN
    for count in range(1, _MAX_ENTRIES + 1):
        at = end - _HEADER_LEN - count * _ENTRY_LEN
        if at < 0:
            break
        if data.startswith(_SIGNATURE_STEM, at):
            return at
    return None


def a32_entries(data: bytes) -> tuple[RawEntry, ...]:
    """The program entries for an A32 core. `data` ends with the region of the boot list. The
    entry count of the header is not used, because it can be wrong too."""
    header = _header(data)
    if header is None:
        return ()
    found = []
    for at in range(header + _HEADER_LEN, len(data) - _TRAILER_LEN, _ENTRY_LEN):
        _obj, _size, kind, flags, _version, raw = struct.unpack_from("<5I8s", data, at)
        core = _CORES.get(flags & CORE_MASK, "")
        if kind == TYPE_APP and core.startswith("A32"):
            text = raw.rstrip(b"\0")
            name = "".join(chr(b) if 0x21 <= b <= 0x7E else "?" for b in text) or "no name"
            found.append(RawEntry(name, kind, flags, core))
    return tuple(found)
