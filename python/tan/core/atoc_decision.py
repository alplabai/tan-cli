# SPDX-License-Identifier: Apache-2.0
"""Would this write lose a program the board boots today? (tan-cli#1696). Pure: no IO.

`nothing-lost` is a proof, `ask` is everything else. A wrong `ask` costs a question; a wrong
`nothing-lost` costs a program, so a case that is not covered here is `ask`.

An entry of the board's list is kept in two cases:

* **Identical:** the new list has the same entry, and its stored bytes stay the same. Then tan
  does not need to know what it is for.
* **Written again:** same name, core and keys, and this run writes it as it was signed. Only for
  the names tan knows. Its place and start flags may change (`_replaces`): the user flashes this
  very program, and the question is only about other ones. But the same build that is to run
  at another address is not judged.

tan compares what two lists say and the hashes of the bytes. It verifies the signatures of the new
package only, and it cannot see which key the board accepts. It never reads memory that no entry
names; it only says when a write covers such memory.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from tan.core.atoc_region import AtocRegion
from tan.core.atoc_replacement import DEVICE_ENTRY
from tan.core.atoc_signature import VALID, check_certificates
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
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.setools_scratch import AtocReport

NOTHING_LOST = "nothing-lost"
ASK = "ask"

#: `AtocDecision.because`: why tan asks. The first one that applies.
LOST = "lost"
NOT_READABLE = "not-readable"
NOT_JUDGED = "not-judged"

#: The single-program entry names tan and the alp-sdk bench scripts sign, with their core.
#: Any other name (MCUBOOT-, BOOTLOAD, A32_APP, HP_APP, HE_APP, ...) can be part of a boot
#: chain tan does not know, so it is only ever kept as an identical entry.
_KNOWN_APPS = {
    "m55_he": "M55_HE",
    "m55_hp": "M55_HP",
    "ALP-HE": "M55_HE",
    "ALP-HP": "M55_HP",
    "HP-APP": "M55_HP",
}
#: The bench scripts' name for a core's slot, and tan's name for the same slot.
_RENAMED = {"ALP-HE": "m55_he", "ALP-HP": "m55_hp"}

_BLANK_LIST = (
    "The boot list area reads as blank, and tan cannot tell an empty board from a failed read."
)

Span = tuple[int, int]


@dataclass(frozen=True)
class PlannedWrite:
    """One file this run writes: its exact address and size, NOT rounded to sectors, and the
    SHA-256 (hex) of exactly those bytes."""

    address: int
    size: int
    sha256: str | None = None


@dataclass(frozen=True)
class AtocDecision:
    """`because`: `None` for `nothing-lost`, otherwise `LOST`, `NOT_READABLE` (the board's list)
    or `NOT_JUDGED`. With `LOST`, `not_judged` can have names too.

    `lost`: entries that stop starting. `overwritten`: entries whose stored bytes the write
    covers and does not put back, so they must be flashed again; most are in `lost` too.
    `not_judged`: other entries of either list that tan cannot judge; empty when the reason is
    the write, the new package or the order of the list. `replaced`: `(old name, new name)` of a
    normal re-flash that changes the name. `sentence` says all of it in plain words.

    `unnamed`: `(start, end)` of the 16 KiB sectors in which this run writes memory that no entry
    names, without the named parts: a kept boot loader could start a program from there
    (`_unnamed`). Only filled when this is the ONLY reason to ask. When ALL of these bytes are
    read and are 0x00, no program was found there, and the question can be dropped. That is no
    proof: a program can have a blank area of a whole sector.

    `doubts`: what tan could not judge, each in its own words, without what `lost` says."""

    verdict: str
    sentence: str
    lost: tuple[str, ...] = ()
    overwritten: tuple[str, ...] = ()
    replaced: tuple[tuple[str, str], ...] = ()
    because: str | None = None
    not_judged: tuple[str, ...] = ()
    unnamed: tuple[Span, ...] = ()
    doubts: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Case:
    resident: AtocTable
    new: AtocTable
    writes: Sequence[PlannedWrite]
    region: AtocRegion
    slots: Mapping[str, Span]
    exact: bool
    package: bytes


def decide(
    resident: AtocTable,
    new: AtocTable,
    writes: Sequence[PlannedWrite],
    new_report: AtocReport,
    region: AtocRegion,
    slots: Mapping[str, Span],
    *,
    new_package: bytes,
    sector_size_measured: bool = False,
) -> AtocDecision:
    """Never raises; an argument of a wrong type gives `ask`.

    `resident` comes from `parse_atoc`, `new` from `parse_package`, both with `region`.
    `new_package` is the bytes `new` was decoded from: their certificates are checked here.
    `new_report` is the new package's own `app-package-map.txt`. `region` and `slots` come
    from `atoc_region()` and `app_slots()`. `sector_size_measured`: the 16 KiB sector size was
    measured on this chip, so the write keeps the bytes beside each file. Otherwise J-Link may
    erase more than tan knows: an entry in a touched 16 KiB sector counts as erased, and tan asks
    about every other kept entry outside the package that this run does not write again, and
    always when the board's list has a name that tan does not know.

    The caller must make sure of these; tan cannot see them from the arguments:

    * The boot list was read from the SAME board that is written, after the check of the chip
      ID, and the write starts only if the list still has the same bytes.
    * A failed read is never filled with zeros.
    * The new package and `new_report` come from the same signing run.
    * `writes` names everything that is written, package included, with the exact ranges (not
      rounded) and the SHA-256 of exactly those bytes.
    * `region` and `slots` are those of the SKU that is really connected."""
    try:
        if not _well_typed(writes, slots):
            raise TypeError
        exact = sector_size_measured is True
        case = _Case(resident, new, writes, region, slots, exact, new_package)
        return _judge(case, new_report)
    except Exception:  # noqa: BLE001 -- the contract: no input may turn into anything but `ask`
        return AtocDecision(
            ASK,
            "tan cannot prove that nothing is lost: it could not compare the boot lists.",
            because=NOT_JUDGED,
        )


def _judge(case: _Case, report: AtocReport) -> AtocDecision:
    resident, new = case.resident, case.new
    if resident.state == EMPTY:
        return AtocDecision(ASK, _BLANK_LIST, because=NOT_READABLE)
    if resident.state != OK or not resident.entries:
        why = resident.reason or resident.state
        return AtocDecision(
            ASK,
            "tan cannot prove that nothing is lost: the board's boot list could not be read "
            f"({why}).",
            because=NOT_READABLE,
        )
    doubt = (
        _range_doubt(case)
        or _slot_doubt(case)
        or _new_package_doubt(case, report)
        or _lists_doubt(case)
        or _stray_doubt(case)
    )
    found = _compare(case) if new.state == OK else _Found()
    return _result(found, doubt)


@dataclass(frozen=True)
class _Found:
    """What the two lists say. `lost` and `not_judged` are `(name, why)`."""

    lost: tuple[tuple[str, str], ...] = ()
    overwritten: tuple[str, ...] = ()
    not_judged: tuple[tuple[str, str], ...] = ()
    replaced: tuple[tuple[str, str], ...] = ()
    order: str | None = None
    unnamed: tuple[Span, ...] = ()


def _result(found: _Found, doubt: str | None) -> AtocDecision:
    said = []
    if found.lost:
        gone = "; ".join(f"{name} ({why})" for name, why in found.lost)
        said.append(f"After this write the board no longer starts what it has now: {gone}.")
    if found.overwritten:
        said.append(f"This write erases the stored program of: {', '.join(found.overwritten)}.")
    doubts = [why for why in (doubt, found.order) if why]
    doubts += dict.fromkeys(why for _, why in found.not_judged)
    only_unnamed = not said and not doubts
    if found.unnamed:
        parts = ", ".join(f"{hex_addr(low)}-{hex_addr(high)}" for low, high in found.unnamed)
        doubts.append("this write covers memory that the board's list does not name (in the "
                      f"sectors at {parts}), and a program that tan does not know could use it")
    if doubts:
        more = "nothing else" if said else "nothing"
        said.append(f"tan cannot prove that {more} is lost: {'; '.join(doubts)}.")
    if said:
        return AtocDecision(
            ASK,
            " ".join(said),
            tuple(name for name, _ in found.lost),
            found.overwritten,
            found.replaced,
            LOST if found.lost or found.overwritten else NOT_JUDGED,
            tuple(dict.fromkeys(name for name, _ in found.not_judged)),
            found.unnamed if only_unnamed else (),
            tuple(doubts),
        )
    sentence = "Every program the board starts now is also in the new boot list."
    if found.replaced:
        swaps = ", ".join(f"{then} replaces {now}" for now, then in found.replaced)
        sentence = f"{swaps} in the same place, and every other program stays in the list."
    return AtocDecision(NOTHING_LOST, sentence, replaced=found.replaced)


# ── the write and the package as a whole ────────────────────────────────────


def _well_typed(writes: object, slots: object) -> bool:
    return (
        isinstance(writes, (list, tuple))
        and all(
            isinstance(w, PlannedWrite)
            and type(w.address) is int
            and type(w.size) is int
            and (w.sha256 is None or isinstance(w.sha256, str))
            for w in writes
        )
        and isinstance(slots, Mapping)
        and all(
            isinstance(core, str) and type(start) is int and type(end) is int
            for core, (start, end) in slots.items()
        )
    )


def _range_doubt(case: _Case) -> str | None:
    for w in case.writes:
        if w.size <= 0:
            return "a part of this write is empty"
        if w.address < case.region.mram_start or w.address + w.size > case.region.end:
            return f"the part of this write at {hex_addr(w.address)} is outside this MRAM"
    return None


def _slot_doubt(case: _Case) -> str | None:
    at = case.region.mram_start
    for low, high in sorted(case.slots.values()):
        if not at <= low < high <= case.region.atoc_start:
            return "the program slots in the metadata overlap or are outside this MRAM"
        at = high
    return None


def _new_package_doubt(case: _Case, report: AtocReport) -> str | None:
    new = case.new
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
        return (
            "the new package does not match its own app-package-map.txt. Run `tan flash` again "
            "to sign it once more. If the message stays, report it with your SETOOLS version: "
            "tan may not know the format of that version"
        )
    if any(e.image_matches is False for e in new.entries):
        return "a program in the new package does not have its signed hash"
    if hashlib.sha256(case.package).hexdigest() != new.package_sha256:
        return "the bytes of the new package are not the ones that were decoded"
    for e in new.entries:  # the checksum of the list does not cover the certificates
        status, why = check_certificates(
            case.package[e.object_address - new.package_start :], e.key_certificates)
        if status != VALID:
            return f"the certificates of {e.name} in the new package are not good ({why})"
    if not case.writes:
        return "the memory ranges of this write are not known"
    if not _package_written(case):
        return "this write does not contain exactly the new package"
    spans = sorted(map(_sectors, case.writes))
    if any(low_end > high for (_, low_end), (high, _) in zip(spans, spans[1:])):
        return "two parts of this write share a 16 KiB sector"
    return None


def _lists_doubt(case: _Case) -> str | None:
    if not case.resident.region == case.new.region == case.region:
        return "the boot lists were not read for the same memory region"
    if case.resident.header_text != case.new.header_text:
        return "the board's boot list and the new one are made for another part"
    return None


def _stray_doubt(case: _Case) -> str | None:
    """Without this, a program that only a boot loader knows could be replaced unseen."""
    places = {(e.image_address, e.size) for e in case.new.entries}
    for w in case.writes:
        if not _is_package(w, case) and (w.address, w.size) not in places:
            at = hex_addr(w.address)
            return f"the new list has no program for the part of this write at {at}"
    return None


# ── entry by entry ──────────────────────────────────────────────────────────


def _compare(case: _Case) -> _Found:
    before, after = list(case.resident.entries), list(case.new.entries)
    kept: list[tuple[AtocEntry, AtocEntry]] = []
    for old in case.resident.entries:
        same = next((e for e in after if _same_entry(old, e, case)), None)
        if same is not None and _bytes_stay(old, same, case):
            before.remove(old)
            after.remove(same)
            kept.append((old, same))
    unnamed = _unnamed([old for old, _ in kept], case)

    lost, overwritten, replaced = [], [], []
    not_judged: list[tuple[str, str]] = []
    for old in before:
        new = _renamed(old, case) or next((e for e in after if e.name == old.name), None)
        why = "not in the new list" if new is None else _loss(old, new, case)
        renewed = new is not None and not why and (
            _written(new, case)
            # What is in this file cannot be checked against the signed hash: `_entry_doubt`.
            or not _plain(new) and _file_of(new, case) is not None
        )
        if _touched(old, case) and not renewed:
            overwritten.append(old.name)
        elif new is not None and not why and not renewed:
            if (old.size, old.signed_hash) != (new.size, new.signed_hash):
                why = f"this write does not contain the program {new.name} as it was signed"
            elif old.image_matches is not True:
                not_judged.append((old.name, f"the stored {old.name} is not proven to be the "
                                             "program that the list signs"))
        if new is None or why:
            lost.append((old.name, why or ""))
            continue
        kept.append((old, new))
        if new.name != old.name:
            replaced.append((old.name, new.name))
        if doubt := _entry_doubt(old) or _pair_doubt(old, new, case):
            not_judged.append((old.name, doubt))
    not_judged += _new_doubts(before, after, case) + _sector_doubts(kept, case)
    gone = {*overwritten, *(name for name, _ in lost)}
    others = tuple(item for item in not_judged if item[0] not in gone)
    order = _order_doubt(kept, case)
    return _Found(tuple(lost), tuple(overwritten), others, tuple(replaced), order, unnamed)


def _order_doubt(kept: Sequence[tuple[AtocEntry, AtocEntry]], case: _Case) -> str | None:
    """tan does not know whether the chip handles the entries in the order of the list."""
    before, after = case.resident.entries, case.new.entries
    places = [after.index(new) for _, new in sorted(kept, key=lambda p: before.index(p[0]))]
    if places == sorted(places):
        return None
    return "the new list has the programs in another order"


def _sector_doubts(
    kept: Sequence[tuple[AtocEntry, AtocEntry]], case: _Case
) -> list[tuple[str, str]]:
    """Every entry that tan does not know, because it can start a program in a sector that is
    erased unseen. And the kept entries that this run does not write again, here or at another
    place: one that it touches is written again, or it is already in `overwritten`."""
    if case.exact:
        return []
    unknown = [e.name for e in case.resident.entries if not _known(e)]
    if unknown:
        why = ("the flash sector size of this chip was not measured, so this write could also "
               "erase a program that the list does not name and that one of these starts: "
               f"{', '.join(unknown)}")
        return [(name, why) for name in unknown]
    names = [
        old.name
        for old, new in kept
        if not _in_package(new, case.new) and not _touched(old, case) and not _written(new, case)
    ]
    why = ("the flash sector size of this chip was not measured, so this write could also erase "
           f"programs that it does not write again ({', '.join(names)})")
    return [(name, why) for name in names]


def _unnamed(identical: Sequence[AtocEntry], case: _Case) -> tuple[Span, ...]:
    """Where this run writes outside everything the board's list names, when an entry stays that
    tan does not know: it can be a boot loader that starts a program from there. Each range is
    whole sectors without the named parts, because a few blank bytes say nothing. Only for a
    measured sector size; `_sector_doubts` has the other chips.

    Three cases stay unseen: such a program that starts in the last sector of a named one, or in
    the first sector of the old package below it, and a program with a known name, such as
    m55_he, that itself starts a program no entry names."""
    if not case.exact or all(map(_known, identical)):
        return ()
    old = case.resident
    named = [(e.image_address, _sector_end(e.image_end)) for e in old.entries]
    named += [(case.region.atoc_start, case.region.end)]
    if old.package_start is not None:
        named.append((_sector_start(old.package_start), case.region.end))
    return tuple(
        part
        for span in sorted(_spans(case))
        for low, high in _outside(span, named)
        for part in _outside((_sector_start(low), _sector_end(high)), named)
    )


def _known(entry: AtocEntry) -> bool:
    return entry.name == DEVICE_ENTRY or entry.name in _KNOWN_APPS


def _new_doubts(
    before: Sequence[AtocEntry], after: Sequence[AtocEntry], case: _Case
) -> list[tuple[str, str]]:
    """`before` and `after` are the entries of both lists that are not kept as identical."""
    not_judged: list[tuple[str, str]] = []
    known = {old.name for old in case.resident.entries}
    for new in after:
        doubt = _entry_doubt(new) or _new_entry_doubt(new, case)
        if doubt is None and new.name not in known:
            if new.name == DEVICE_ENTRY:
                doubt = "the board has no DEVICE configuration now, and this write adds one"
            elif not _written(new, case):
                doubt = f"this write does not contain the program {new.name} as it was signed"
        if doubt:
            not_judged.append((new.name, doubt))
    for entries, whose in ((before, case.resident.entries), (after, case.new.entries)):
        names = [e.name for e in whose]
        not_judged += [
            (e.name, f"one list has the same name twice: {e.name}")
            for e in entries
            if names.count(e.name) > 1
        ]
    return not_judged


def _same_entry(old: AtocEntry, new: AtocEntry, case: _Case) -> bool:
    """Every property that the entry and its certificates state is the same. Only the address of a
    program that is copied to RAM may differ, inside the package. The place in the list is not
    compared here, but in `_order_doubt`."""
    moves = _plain(old) and old.name != DEVICE_ENTRY and _may_move(old, new, case)
    return old == replace(
        new,
        image_address=old.image_address if moves else new.image_address,
        object_address=old.object_address,
        image_matches=old.image_matches,
        signature=old.signature,
        stored_sha256=old.stored_sha256,
    )


def _bytes_stay(old: AtocEntry, new: AtocEntry, case: _Case) -> bool:
    """Whether the stored bytes of an identical entry are the same after this write. Bytes that
    were not read count as the signed ones, but only where the hash is one of the stored bytes."""
    if old.image_matches is False:
        return False
    if _in_package(new, case.new):
        then = new.stored_sha256
    else:
        own = _file_of(new, case)
        if own is None:
            return not _touched(old, case)
        then = own.sha256
    now = old.stored_sha256 or (old.signed_hash if _plain(old) else None)
    return now is not None and now == then


def _loss(old: AtocEntry, new: AtocEntry, case: _Case) -> str | None:
    """Why `old` does not survive as `new`, or `None` when it does."""
    if (old.type, old.core, old.flags & CORE_MASK) != (new.type, new.core, new.flags & CORE_MASK):
        return "the new list starts it on another core"
    if _replaces(old, new, case):
        return None
    if old.image_address != new.image_address and not _may_move(old, new, case):
        return "the new list has it at another address"
    if (old.flags, old.load_address_raw) != (new.flags, new.load_address_raw):
        return "the new list starts it in another way"
    if old.name == DEVICE_ENTRY and old.signed_hash != new.signed_hash:
        return "the new device configuration is different"
    return None


def _replaces(old: AtocEntry, new: AtocEntry, case: _Case) -> bool:
    """Whether this run writes `new` as the next version of `old`, wherever it lies and however it
    starts: tan knows both, and `old` is the only entry with its name and the only one on its core.
    Another entry that lies where one of them was or will be is judged on its own."""
    alike = [e for e in case.resident.entries if e.name == old.name or e.core == old.core]
    return (
        old.name == new.name != DEVICE_ENTRY
        and len(alike) == 1
        and _written(new, case)
        and not (_entry_doubt(old) or _entry_doubt(new))
    )


def _may_move(old: AtocEntry, new: AtocEntry, case: _Case) -> bool:
    """What lies in the package moves when the package changes size. That is fine for DEVICE and
    for a program that is copied to RAM, but not for one that runs in place."""
    if old.name == DEVICE_ENTRY:
        return True
    return (
        bool(old.flags & new.flags & FLAG_LOAD)
        and _in_package(old, case.resident)
        and _in_package(new, case.new)
    )


def _renamed(old: AtocEntry, case: _Case) -> AtocEntry | None:
    """The new entry when the only change is the bench scripts' name for a core's slot becoming
    tan's, and this program is the only one on its core in both lists."""
    core = _KNOWN_APPS.get(old.name, "")
    slot = case.slots.get(core)
    now = [e for e in case.resident.entries if e.core == core]
    then = [e for e in case.new.entries if e.core == core]
    if slot is None or now != [old] or [e.name for e in then] != [_RENAMED.get(old.name)]:
        return None
    ways = {(e.type, e.flags & ~CORE_MASK, e.image_address) for e in (old, then[0])}
    return then[0] if ways == {(TYPE_APP, FLAG_BOOT, slot[0])} else None


def _entry_doubt(entry: AtocEntry) -> str | None:
    """Why tan does not judge this entry when it is not identical in both lists."""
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
        (FLAG_DEFERRED, "is started later by another program"),
    ):
        if entry.flags & flag:
            return f"{name} {what}"
    if entry.flags & ~CORE_MASK not in (FLAG_BOOT, FLAG_BOOT | FLAG_LOAD):
        return f"{name} has start options tan does not know"
    return None


def _pair_doubt(old: AtocEntry, new: AtocEntry, case: _Case) -> str | None:
    if old.key_chain_hash != new.key_chain_hash:
        return f"{old.name} is signed with other keys than before"
    if (old.name != DEVICE_ENTRY and old.signed_hash == new.signed_hash
            and _runs_at(old) != _runs_at(new)):
        return (f"{old.name} is to run at another address but was not built again for it, so it "
                "may not run there")
    if old.name == DEVICE_ENTRY:
        if not _in_package(new, case.new):
            return "the new DEVICE configuration is not inside the package"
        if old.image_matches is not True or new.image_matches is not True or old.size != new.size:
            return "the stored DEVICE configuration does not have its signed hash"
    return None


def _new_entry_doubt(entry: AtocEntry, case: _Case) -> str | None:
    """A new or changed entry next to all others of the new list."""
    others = [e for e in case.new.entries if e is not entry and e.name != DEVICE_ENTRY]
    if entry.name != DEVICE_ENTRY and any(e.core == entry.core for e in others):
        return f"the new list starts two programs on one core ({entry.core})"
    load = entry.load_address_raw
    for e in others:
        if load is None or e.load_address_raw is None:
            continue
        if e.flags & FLAG_COMPRESSED:  # its size in RAM is in neither the entry nor its certificate
            return f"{e.name} is compressed, so {entry.name} could be copied over it in RAM"
        if e.load_address_raw < load + entry.size and load < e.load_address_raw + e.size:
            return f"the new list copies {entry.name} over another program"
    return None


# ── what the write contains and touches ─────────────────────────────────────


def _plain(entry: AtocEntry) -> bool:
    """The signed hash is the hash of the bytes as stored."""
    return not entry.flags & (FLAG_COMPRESSED | FLAG_ENCRYPTED)


def _place(entry: AtocEntry) -> Span:
    return entry.image_address, entry.size


def _runs_at(entry: AtocEntry) -> int | None:
    """The address that the program is built for: in RAM when it is copied there."""
    return entry.load_address_raw if entry.flags & FLAG_LOAD else entry.image_address


def _in_package(entry: AtocEntry, table: AtocTable) -> bool:
    return table.package_start is not None and entry.image_address >= table.package_start


def _is_package(w: PlannedWrite, case: _Case) -> bool:
    new = case.new
    return new.package_sha256 is not None and (w.address, w.size, w.sha256) == (
        new.package_start, new.package_size, new.package_sha256
    )


def _package_written(case: _Case) -> bool:
    return any(_is_package(w, case) for w in case.writes)


def _written(entry: AtocEntry, case: _Case) -> bool:
    """Whether this run writes the program: on its own with its signed hash, or as a part of
    the package."""
    if _in_package(entry, case.new):
        return _package_written(case)
    return any(
        (w.address, w.size, w.sha256) == (*_place(entry), entry.signed_hash) for w in case.writes
    )


def _file_of(entry: AtocEntry, case: _Case) -> PlannedWrite | None:
    """The file that this run writes exactly at the place of the entry, whatever is in it."""
    return next((w for w in case.writes if (w.address, w.size) == _place(entry)), None)


def _sector_end(address: int) -> int:
    return -(-address // SECTOR_BYTES) * SECTOR_BYTES


def _sector_start(address: int) -> int:
    return address - address % SECTOR_BYTES


def _sectors(w: PlannedWrite) -> Span:
    return _sector_start(w.address), _sector_end(w.address + w.size)


def _spans(case: _Case) -> list[Span]:
    """The memory that this run changes, as far as tan knows."""
    return [(w.address, w.address + w.size) if case.exact else _sectors(w) for w in case.writes]


def _touched(entry: AtocEntry, case: _Case) -> bool:
    return any(low < entry.image_end and entry.image_address < high for low, high in _spans(case))


def _outside(span: Span, named: Sequence[Span]) -> list[Span]:
    """The parts of `span` that no range in `named` contains."""
    parts, at = [], span[0]
    for low, high in sorted(named):
        if low > at:
            parts.append((at, min(low, span[1])))
        at = max(at, high)
        if at >= span[1]:
            return parts
    return [*parts, (at, span[1])]
