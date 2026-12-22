# SPDX-License-Identifier: Apache-2.0
"""Would this write lose a program the board boots today? (tan-cli#1696). Pure: no IO.

`nothing-lost` is a proof, `ask` is everything else. A wrong `ask` costs a question; a wrong
`nothing-lost` costs a program, so each rule here only ever moves towards `ask`.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tan.core.atoc_replacement import DEVICE_ENTRY
from tan.core.atoc_table import (
    CORE_MASK,
    EMPTY,
    FLAG_BOOT,
    FLAG_COMPRESSED,
    FLAG_DEFERRED,
    FLAG_ENCRYPTED,
    FLAG_LOAD,
    OK,
    TYPE_APP,
    TYPE_DEVICE,
    AtocEntry,
    AtocTable,
)
from tan.core.flow_d_report import SECTOR_BYTES
from tan.core.setools_scratch import AtocReport

NOTHING_LOST = "nothing-lost"
ASK = "ask"

#: The single-program entry names tan and the alp-sdk bench scripts sign, with their core.
#: Any other name (MCUBOOT-, BOOTLOAD, A32_APP, HP_APP, HE_APP, ...) can be part of a boot
#: chain tan does not know, so it is never judged.
_KNOWN_APPS = {
    "m55_he": "M55_HE",
    "m55_hp": "M55_HP",
    "ALP-HE": "M55_HE",
    "ALP-HP": "M55_HP",
    "HP-APP": "M55_HP",
}


@dataclass(frozen=True)
class AtocDecision:
    """`lost`: programs that stop starting. `overwritten`: programs whose stored image the
    write erases, so they must be flashed again. `sentence`: one plain sentence."""

    verdict: str
    sentence: str
    lost: tuple[str, ...] = ()
    overwritten: tuple[str, ...] = ()


def decide(
    resident: AtocTable,
    new: AtocTable,
    writes: Sequence[tuple[int, int]],
    new_report: AtocReport,
) -> AtocDecision:
    """`writes` are the `(address, size)` ranges of this run, package included; the loader's
    rounding to 16 KiB sectors is applied here. `new_report` is the new package's own
    `app-package-map.txt`: tan judges nothing unless it reads the same package from the bytes."""
    if any(size <= 0 or address < 0 for address, size in writes):
        writes = ()
    losses: list[tuple[str, str]] = []
    overwritten: tuple[str, ...] = ()
    if resident.state == OK and new.state == OK:
        losses = [(e.name, why) for e in resident.entries if (why := _loss(e, new.entries))]
        overwritten = tuple(
            e.name
            for e in resident.entries
            if _touched(e, writes)
            and (_loss(e, new.entries) or not _rewritten(e, new.entries, writes))
        )

    lost = tuple(name for name, _ in losses)
    doubt = _new_package_doubt(new, writes, new_report)
    if doubt is None and resident.state != EMPTY:
        doubt = _resident_doubt(resident, new, writes)
    if lost:
        gone = "; ".join(f"{name} ({why})" for name, why in losses)
        sentence = f"After this write the board no longer starts what it has now: {gone}."
    elif overwritten:
        sentence = f"This write erases the stored program of: {', '.join(overwritten)}."
    elif doubt:
        sentence = f"tan cannot prove that nothing is lost: {doubt}."
    elif resident.state == EMPTY:
        return AtocDecision(NOTHING_LOST, "The board has no boot list, so nothing is lost.")
    else:
        return AtocDecision(
            NOTHING_LOST, "Every program the board starts now is also in the new boot list."
        )
    return AtocDecision(ASK, sentence, lost, overwritten)


def _loss(entry: AtocEntry, new: Sequence[AtocEntry]) -> str | None:
    """Why `entry` does not survive in `new`, or `None` when it does."""
    same = [e for e in new if e.name == entry.name]
    if not same:
        return "not in the new list"
    other = same[0]
    if (entry.type, entry.core, entry.flags & CORE_MASK) != (
        other.type, other.core, other.flags & CORE_MASK
    ):
        return "the new list starts it on another core"
    # The DEVICE data lives inside the package, so it moves when the package changes size.
    # That is no loss; `_resident_doubt` still asks about it.
    if entry.name != DEVICE_ENTRY and entry.image_address != other.image_address:
        return "the new list has it at another address"
    if (entry.flags, entry.load_address_raw) != (other.flags, other.load_address_raw):
        return "the new list starts it in another way"
    if entry.name == DEVICE_ENTRY and entry.signed_hash != other.signed_hash:
        return "the new device configuration is different"
    return None


def _entry_doubt(entry: AtocEntry) -> str | None:
    """Why tan does not judge this entry, whatever the other list says."""
    name = entry.name
    if entry.key_certificates == 0:
        return f"{name} is not signed with keys"
    if name == DEVICE_ENTRY:
        known = entry.type == TYPE_DEVICE and entry.flags == CORE_MASK
        return None if known else "the DEVICE entry has values tan does not know"
    if name not in _KNOWN_APPS:
        return f"tan does not know what {name} is for"
    if entry.type != TYPE_APP or entry.core != _KNOWN_APPS[name]:
        return f"{name} is not on the core that name stands for"
    for flag, what in (
        (FLAG_ENCRYPTED, "is encrypted"),
        (FLAG_COMPRESSED, "is compressed"),
        (FLAG_LOAD, "is copied to RAM before it starts"),
        (FLAG_DEFERRED, "is started later by another program"),
    ):
        if entry.flags & flag:
            return f"{name} {what}"
    if entry.flags & ~CORE_MASK != FLAG_BOOT:
        return f"{name} has start options tan does not know"
    return None


def _new_package_doubt(
    new: AtocTable, writes: Sequence[tuple[int, int]], report: AtocReport
) -> str | None:
    if new.state != OK or not new.entries or new.package_start is None or not new.package_size:
        return f"the new package could not be read ({new.reason or new.state})"
    try:
        listed = [(name, int(address, 16)) for name, address in report.entries]
    except ValueError:
        listed = []
    if (
        listed != [(e.name, e.object_address) for e in new.entries]
        or report.package_size != new.package_size
    ):
        return "the new package does not match its own app-package-map.txt"
    if len({e.name for e in new.entries}) != len(new.entries):
        return "the new list has the same name twice"
    if any(e.image_matches is False for e in new.entries):
        return "a program in the new package does not have its signed hash"
    if not writes:
        return "the memory ranges of this write are not known"
    if not _covered(new.package_start, new.package_start + new.package_size, writes):
        return "this write does not contain the whole new package"
    spans = sorted(map(_sectors, writes))
    if any(low_end > high for (_, low_end), (high, _) in zip(spans, spans[1:])):
        return "two parts of this write share a 16 KiB sector"
    return None


def _resident_doubt(
    resident: AtocTable, new: AtocTable, writes: Sequence[tuple[int, int]]
) -> str | None:
    if resident.state != OK or not resident.entries:
        return f"the board's boot list could not be read ({resident.reason or resident.state})"
    if len({e.name for e in resident.entries}) != len(resident.entries):
        return "the board's boot list has the same name twice"
    for entry in (*resident.entries, *new.entries):
        if (doubt := _entry_doubt(entry)) is not None:
            return doubt
    cores = [e.core for e in new.entries if e.name != DEVICE_ENTRY]
    if len(set(cores)) != len(cores):
        return "the new list starts two programs on one core"
    before = {e.name: e for e in resident.entries}
    for entry in new.entries:
        old = before.get(entry.name)
        if entry.name == DEVICE_ENTRY and old and old.image_address != entry.image_address:
            return "the new package stores the DEVICE configuration at another address"
        if _covered(entry.image_address, entry.image_end, writes):
            continue
        if old is None or _touched(entry, writes) or (old.signed_hash, old.size) != (
            entry.signed_hash, entry.size
        ):
            return f"this write does not contain the program {entry.name}"
    return None


def _rewritten(
    entry: AtocEntry, new: Sequence[AtocEntry], writes: Sequence[tuple[int, int]]
) -> bool:
    return any(
        e.name == entry.name and _covered(e.image_address, e.image_end, writes) for e in new
    )


def _sectors(write: tuple[int, int]) -> tuple[int, int]:
    address, size = write
    return (
        address - address % SECTOR_BYTES,
        -(-(address + size) // SECTOR_BYTES) * SECTOR_BYTES,
    )


def _touched(entry: AtocEntry, writes: Sequence[tuple[int, int]]) -> bool:
    return any(
        low < entry.image_end and entry.image_address < high for low, high in map(_sectors, writes)
    )


def _covered(start: int, end: int, writes: Sequence[tuple[int, int]]) -> bool:
    """Whether the bytes `[start, end)` are all written (sector padding does not count)."""
    for address, size in sorted(writes):
        if address <= start < address + size:
            start = address + size
    return start >= end
