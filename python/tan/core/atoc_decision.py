# SPDX-License-Identifier: Apache-2.0
"""Would this write lose a program the board boots today? (tan-cli#1696). Pure: no IO.

`nothing-lost` is a proof, `ask` is everything else. A wrong `ask` costs a question; a wrong
`nothing-lost` costs a program, so each rule here only ever moves towards `ask`.

tan does not verify signatures. It compares what two lists say and the hashes of the bytes.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from tan.core.atoc_region import AtocRegion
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
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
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
#: The bench scripts' name for a core's slot, and tan's name for the same slot.
_RENAMED = {"ALP-HE": "m55_he", "ALP-HP": "m55_hp"}

#: Only 0x00 is unused memory. 0xFF can be sector padding or data, so it counts as used.
_BLANK = b"\x00"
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
    """`lost`: programs that stop starting. `overwritten`: programs whose stored image the
    write erases, so they must be flashed again. `replaced`: `(old name, new name)` of a
    normal re-flash that changes the name. `sentence`: one plain sentence."""

    verdict: str
    sentence: str
    lost: tuple[str, ...] = ()
    overwritten: tuple[str, ...] = ()
    replaced: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _Case:
    resident: AtocTable
    new: AtocTable
    writes: Sequence[PlannedWrite]
    region: AtocRegion
    slots: Mapping[str, Span]
    memory: Sequence[tuple[int, bytes]]


def decide(
    resident: AtocTable,
    new: AtocTable,
    writes: Sequence[PlannedWrite],
    new_report: AtocReport,
    region: AtocRegion,
    slots: Mapping[str, Span],
    memory: Sequence[tuple[int, bytes]],
) -> AtocDecision:
    """Never raises; an argument of a wrong type gives `ask`.

    `resident` comes from `parse_atoc`, `new` from `parse_package`, both with `region`.
    `new_report` is the new package's own `app-package-map.txt`. `region` and `slots` come
    from `atoc_region()` and `app_slots()`. `memory` is `(address, bytes)` read from the board.

    The caller must make sure of these; tan cannot see them from the arguments:

    * Everything from the board was read from the SAME board, in the same session, after the
      check of the chip ID.
    * The boot list was read twice, with an equal result.
    * The window given to `parse_atoc` includes every program the list names.
    * Nothing resets or writes the board between the read and the write.
    * The new package and `new_report` come from the same signing run.
    * A failed read is left out of `memory`. It is never filled with zeros: zeros mean unused.
    * `writes` names everything that is erased or written, package included, with the exact
      ranges (not rounded) and the SHA-256 of exactly those bytes.
    * `region` and `slots` are those of the SKU that is really connected.
    * The loader erases in 16 KiB sectors. The rounding is applied here."""
    try:
        if not _well_typed(writes, slots, memory):
            raise TypeError
        case = _Case(resident, new, writes, region, slots, memory)
        return _judge(case, new_report)
    except Exception:  # noqa: BLE001 -- the contract: no input may turn into anything but `ask`
        return AtocDecision(
            ASK, "tan cannot prove that nothing is lost: it could not compare the boot lists."
        )


def _judge(case: _Case, report: AtocReport) -> AtocDecision:
    resident, new = case.resident, case.new
    if resident.state == EMPTY:
        return AtocDecision(ASK, _BLANK_LIST)
    doubt = _range_doubt(case)
    if doubt is not None:
        case = _Case(resident, new, (), case.region, case.slots, case.memory)
    replaced: tuple[tuple[str, str], ...] = ()
    losses: list[tuple[str, str]] = []
    overwritten: tuple[str, ...] = ()
    if resident.state == OK and new.state == OK:
        replaced = _replaced(case)
        names = dict(replaced)
        losses = [
            (e.name, why)
            for e in resident.entries
            if e.name not in names and (why := _loss(e, new.entries))
        ]
        overwritten = tuple(
            e.name
            for e in resident.entries
            if _touched(e, case.writes)
            and ((e.name not in names and _loss(e, new.entries)) or not _rewritten(e, case, names))
        )
    lost = tuple(name for name, _ in losses)

    doubt = (
        doubt
        or _slot_doubt(case)
        or _new_package_doubt(case, report)
        or _resident_doubt(case, dict(replaced))
        or _unwritten_doubt(case)
        or _memory_doubt(case)
    )
    if lost:
        gone = "; ".join(f"{name} ({why})" for name, why in losses)
        sentence = f"After this write the board no longer starts what it has now: {gone}."
    elif overwritten:
        sentence = f"This write erases the stored program of: {', '.join(overwritten)}."
    elif doubt:
        sentence = f"tan cannot prove that nothing is lost: {doubt}."
    else:
        sentence = "Every program the board starts now is also in the new boot list."
        if replaced:
            swaps = ", ".join(f"{then} replaces {now}" for now, then in replaced)
            sentence = f"{swaps} in the same place, and every other program stays in the list."
        return AtocDecision(NOTHING_LOST, sentence, replaced=replaced)
    return AtocDecision(ASK, sentence, lost, overwritten)


# ── the arguments ───────────────────────────────────────────────────────────


def _well_typed(writes: object, slots: object, memory: object) -> bool:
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
        and isinstance(memory, (list, tuple))
        and all(type(at) is int and isinstance(data, bytes) for at, data in memory)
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


# ── comparing the lists ─────────────────────────────────────────────────────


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
    if entry.name != DEVICE_ENTRY and entry.image_address != other.image_address:
        return "the new list has it at another address"
    if (entry.flags, entry.load_address_raw) != (other.flags, other.load_address_raw):
        return "the new list starts it in another way"
    if entry.name == DEVICE_ENTRY and entry.signed_hash != other.signed_hash:
        return "the new device configuration is different"
    return None


def _replaced(case: _Case) -> tuple[tuple[str, str], ...]:
    """The `(old, new)` name when the only change of names is the bench scripts' name for a
    core's slot becoming tan's, and everything else about that slot is the same."""
    before, after = case.resident.entries, case.new.entries
    for old in before:
        fresh = [e for e in after if e.name == _RENAMED.get(old.name)]
        slot = case.slots.get(_KNOWN_APPS.get(old.name, ""))
        if len(fresh) != 1 or slot is None:
            continue
        ways = {(e.type, e.core, e.flags & ~CORE_MASK, e.image_address) for e in (old, fresh[0])}
        if (
            ways == {(TYPE_APP, _KNOWN_APPS[old.name], FLAG_BOOT, slot[0])}
            and _written(fresh[0], case)
            and _one_program_per_core(before)
            and _one_program_per_core(after)
            and all(e is old or _loss(e, after) is None for e in before)
        ):
            return ((old.name, fresh[0].name),)
    return ()


def _one_program_per_core(entries: Sequence[AtocEntry]) -> bool:
    cores = [e.core for e in entries if e.name != DEVICE_ENTRY]
    return len(set(cores)) == len(cores)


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
    if new.region != case.region:
        return "the boot lists were not read for the same memory region"
    if len({e.name for e in new.entries}) != len(new.entries):
        return "the new list has the same name twice"
    if any(e.image_matches is False for e in new.entries):
        return "a program in the new package does not have its signed hash"
    if not case.writes:
        return "the memory ranges of this write are not known"
    if not _package_written(case):
        return "this write does not contain exactly the new package"
    spans = sorted(map(_sectors, case.writes))
    if any(low_end > high for (_, low_end), (high, _) in zip(spans, spans[1:])):
        return "two parts of this write share a 16 KiB sector"
    return None


def _resident_doubt(case: _Case, renamed: Mapping[str, str]) -> str | None:
    resident, new = case.resident, case.new
    if resident.state != OK or not resident.entries:
        return f"the board's boot list could not be read ({resident.reason or resident.state})"
    if resident.region != case.region:
        return "the boot lists were not read for the same memory region"
    if len({e.name for e in resident.entries}) != len(resident.entries):
        return "the board's boot list has the same name twice"
    if resident.header_text != new.header_text:
        return "the board's boot list and the new one are made for another part"
    for entry in (*resident.entries, *new.entries):
        if (doubt := _entry_doubt(entry)) is not None:
            return doubt
    if not _one_program_per_core(new.entries):
        return "the new list starts two programs on one core"
    after = {e.name: e for e in new.entries}
    for old in resident.entries:
        other = after.get(renamed.get(old.name, old.name))
        if other is not None and old.key_chain_hash != other.key_chain_hash:
            return f"{old.name} is signed with other keys than before"
    return _device_doubt(case, after.get(DEVICE_ENTRY))


def _device_doubt(case: _Case, new: AtocEntry | None) -> str | None:
    old = next((e for e in case.resident.entries if e.name == DEVICE_ENTRY), None)
    if new is None:
        return None
    if old is None:
        return "the board has no DEVICE configuration now, and this write adds one"
    if new.image_address < (case.new.package_start or 0):
        return "the new DEVICE configuration is not inside the package"
    if old.image_matches is not True or new.image_matches is not True or old.size != new.size:
        return "the stored DEVICE configuration does not have its signed hash"
    return None


# ── what the write contains and touches ─────────────────────────────────────


def _unwritten_doubt(case: _Case) -> str | None:
    """A program of the new list that this write neither contains nor finds in place."""
    before = {e.name: e for e in case.resident.entries}
    for entry in case.new.entries:
        if _written(entry, case):
            continue
        old = before.get(entry.name)
        in_place = (
            old is not None
            and old.image_matches is True
            and (old.image_address, old.size, old.signed_hash)
            == (entry.image_address, entry.size, entry.signed_hash)
        )
        if not in_place or _touched(entry, case.writes):
            return f"this write does not contain the program {entry.name} as it was signed"
    return None


def _memory_doubt(case: _Case) -> str | None:
    """The package may erase the boot list's row, a program its own slot (`_own_slot`), and
    any write the package the board has now. Every other touched byte must have been read,
    and be blank."""
    table = (case.region.atoc_start, case.region.end)
    old_package = (case.resident.package_start or case.region.end, case.region.end)
    for w in case.writes:
        own = [old_package]
        if _is_package(w, case):
            own.append(table)
        for entry in case.new.entries:
            slot = _own_slot(entry, case)
            if slot is not None and _is_program(w, entry):
                own.append(slot)
        for low, high in _outside(_sectors(w), own):
            if not _read_blank(low, high, case.memory):
                return (
                    f"this write erases memory at {hex_addr(low)}-{hex_addr(high)} that is "
                    "already in use or was not read"
                )
    return None


def _own_slot(entry: AtocEntry, case: _Case) -> Span | None:
    """The slot of the entry's core, but only when the program the board starts on that core
    now lies in it, with the signed hash. Then other bytes there are taken for left-overs of
    older builds and are NOT looked at. Without such a program they can be anything, so the
    slot is nobody's."""
    slot = case.slots.get(entry.core or "") if entry.type == TYPE_APP else None
    if slot is None or not any(
        e.type == TYPE_APP
        and e.core == entry.core
        and e.image_matches is True
        and slot[0] <= e.image_address
        and e.image_end <= slot[1]
        for e in case.resident.entries
    ):
        return None
    return slot


def _outside(span: Span, own: Sequence[Span]) -> list[Span]:
    """The parts of `span` that no range in `own` contains."""
    parts, at = [], span[0]
    for low, high in sorted(own):
        if low > at:
            parts.append((at, min(low, span[1])))
        at = max(at, high)
        if at >= span[1]:
            break
    if at < span[1]:
        parts.append((at, span[1]))
    return [(low, high) for low, high in parts if low < high]


def _read_blank(low: int, high: int, memory: Sequence[tuple[int, bytes]]) -> bool:
    at = low
    for start, data in sorted(memory):
        part = data[max(low - start, 0) : max(high - start, 0)]
        if part.strip(_BLANK):
            return False
        if start <= at:
            at = max(at, start + len(data))
    return at >= high


def _is_package(w: PlannedWrite, case: _Case) -> bool:
    new = case.new
    return new.package_sha256 is not None and (w.address, w.size, w.sha256) == (
        new.package_start, new.package_size, new.package_sha256
    )


def _is_program(w: PlannedWrite, entry: AtocEntry) -> bool:
    return (w.address, w.size, w.sha256) == (entry.image_address, entry.size, entry.signed_hash)


def _package_written(case: _Case) -> bool:
    return any(_is_package(w, case) for w in case.writes)


def _written(entry: AtocEntry, case: _Case) -> bool:
    """Whether this run writes the program: on its own with its signed hash, or as a part of
    the package."""
    start = case.new.package_start
    if start is not None and entry.image_address >= start:
        return _package_written(case)
    return any(_is_program(w, entry) for w in case.writes)


def _rewritten(entry: AtocEntry, case: _Case, renamed: Mapping[str, str]) -> bool:
    name = renamed.get(entry.name, entry.name)
    return any(e.name == name and _written(e, case) for e in case.new.entries)


def _sectors(w: PlannedWrite) -> Span:
    return (
        w.address - w.address % SECTOR_BYTES,
        -(-(w.address + w.size) // SECTOR_BYTES) * SECTOR_BYTES,
    )


def _touched(entry: AtocEntry, writes: Sequence[PlannedWrite]) -> bool:
    return any(
        low < entry.image_end and entry.image_address < high for low, high in map(_sectors, writes)
    )
