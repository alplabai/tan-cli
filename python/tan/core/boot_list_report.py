# SPDX-License-Identifier: Apache-2.0
"""The words and the JSON of `tan probe boot-list` (tan-cli#1696). Pure: no IO.

`data.bootList.state` is the decoder's state (`tan.core.atoc_table`), except that `judge`
turns `ok` into `damaged` for damage that the checksum of the list does not cover: it covers
the header and the entries, not the certificates and the programs."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from typing import Any

from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import (
    DAMAGED,
    FLAG_BOOT,
    FLAG_COMPRESSED,
    FLAG_DEFERRED,
    FLAG_ENCRYPTED,
    FLAG_LOAD,
    OK,
    TYPE_APP,
    TYPE_DEVICE,
    UNREADABLE,
    AtocEntry,
    AtocTable,
)
from tan.core.flow_d_report import hex_addr

#: `entries[].start`: what the list says the board does with a program.
START_BOOT = "boot"
START_DEFERRED = "deferred"
START_LOAD_ONLY = "load-only"
#: Neither loaded nor started by the list. Not "disabled": a boot loader can start it (a Linux
#: image is stored like this), and `app-gen-toc` leaves a disabled program out of the list.
START_NONE = "none"

_START_WORDS = {
    START_BOOT: "starts at boot",
    START_DEFERRED: "another program starts it later",
    START_LOAD_ONLY: "is only loaded, not started",
    START_NONE: "is only stored, not loaded or started by the list",
}
_KINDS = {TYPE_APP: "program", TYPE_DEVICE: "device-configuration"}
_IMAGE_CHECK = {None: "not-checked", True: "match", False: "mismatch"}


def start_of(entry: AtocEntry) -> str | None:
    """`None` for an entry that is no program."""
    if entry.type != TYPE_APP:
        return None
    if entry.flags & FLAG_DEFERRED:
        return START_DEFERRED
    if entry.flags & FLAG_BOOT:
        return START_BOOT
    return START_LOAD_ONLY if entry.flags & FLAG_LOAD else START_NONE


def key_checks(entries: tuple[AtocEntry, ...]) -> list[str]:
    """For each entry: `same` or `different` key certificates than most signed entries, `none`
    for an unsigned one, `not-compared` when only one is signed. All are `different` when no
    version has a majority: then tan cannot tell which one is right.

    One signing run writes the same key certificates into each entry. That was so in all 53
    packages and dumps with two or more signed entries, all signed with one pair of keys. It
    was not so on a board with 150 wrong bytes there, whose list had a right checksum."""
    ranked = Counter(e.key_chain_hash for e in entries if e.key_certificates).most_common(2)
    if sum(1 for e in entries if e.key_certificates) < 2:
        return ["not-compared" if e.key_certificates else "none" for e in entries]
    clear = len(ranked) == 1 or ranked[0][1] > ranked[1][1]
    return ["none" if not e.key_certificates
            else "same" if clear and e.key_chain_hash == ranked[0][0] else "different"
            for e in entries]


def judge(table: AtocTable) -> AtocTable:
    """`table`, or `damaged` with its entries when a certificate or a program is damaged."""
    if table.state != OK:
        return table
    images = [e for e in table.entries if e.image_matches is False]
    checks = key_checks(table.entries)
    keys = [e for e, check in zip(table.entries, checks) if check == "different"]
    what = []
    if keys:
        what.append(f"the key certificates of {_names(keys)} differ from "
                    + ("those of the other entries" if "same" in checks else "each other"))
    if images:
        what.append(f"the stored bytes of {_names(images)} are not the signed ones")
    return replace(table, state=DAMAGED, reason=", and ".join(what)) if what else table


def _entry_data(entry: AtocEntry, keys: str) -> dict[str, Any]:
    load = entry.load_address_raw
    return {
        "name": entry.name,
        "kind": _KINDS.get(entry.type, "unknown"),
        "core": entry.core,
        "version": entry.version,
        "start": start_of(entry),
        "address": hex_addr(entry.image_address),
        "size": entry.size,
        "runsInPlace": load is None if entry.type == TYPE_APP else None,
        "loadAddressSecureEnclave": None if load is None else hex_addr(load),
        "compressed": bool(entry.flags & FLAG_COMPRESSED),
        "encrypted": bool(entry.flags & FLAG_ENCRYPTED),
        "flags": f"0x{entry.flags:X}",
        "imageCheck": _IMAGE_CHECK[entry.image_matches],
        "keyCertificates": keys,
    }


def list_data(table: AtocTable, region: AtocRegion) -> dict[str, Any]:
    """`data.bootList`. Every key is always there."""
    keys = key_checks(table.entries)
    return {
        "state": table.state,
        "reason": table.reason or None,
        "region": {"address": hex_addr(region.atoc_start), "end": hex_addr(region.end)},
        "packageAddress": None if table.package_start is None else hex_addr(table.package_start),
        "packageSize": table.package_size,
        "signaturesChecked": False,
        "entries": [_entry_data(e, k) for e, k in zip(table.entries, keys)],
    }


def _entry_line(entry: AtocEntry) -> str:
    stored = f"stored at {hex_addr(entry.image_address)} ({entry.size} bytes)"
    if entry.type != TYPE_APP:
        what = ("device configuration, not a program" if entry.type == TYPE_DEVICE
                else f"an entry of type {entry.type}, which tan does not know")
        return f"{entry.name}: {what}, {stored}"
    core = f"core {entry.core}" if entry.core else "core not known"
    start = start_of(entry) or START_NONE
    parts = [core, stored]
    if entry.load_address_raw is not None:
        parts.append(f"is copied to {hex_addr(entry.load_address_raw)} (the address as the secure "
                     "enclave sees it) and runs there")
    elif start != START_NONE:
        parts.append("runs from there")
    return f"{entry.name}: {', '.join([*parts, _START_WORDS[start]])}"


def _names(entries: list[AtocEntry]) -> str:
    return ", ".join(e.name for e in entries)


def entry_lines(table: AtocTable) -> list[str]:
    return [_entry_line(e) for e in table.entries]


def ok_lines(table: AtocTable) -> list[str]:
    """What the list names, and what was not checked. Never that the board is fine: tan does
    not see whether the secure enclave accepts the list."""
    boots = [e for e in table.entries if start_of(e) == START_BOOT]
    unchecked = [e for e in table.entries if e.image_matches is None]
    count = "1 program" if len(boots) == 1 else f"{len(boots)} programs"
    said = (f"The boot list names {count} to start at boot: {_names(boots)}." if boots
            else "The boot list was read, but it names no program to start at boot.")
    compared = "same" in key_checks(table.entries)
    checked = "All signed entries have the same key certificates. " if compared else ""
    rest = "the rest of the certificates" if compared else "the certificates"
    images = f", the stored bytes of {_names(unchecked)}" if unchecked else ""
    return [said, f"{checked}Not checked: the signatures, {rest}{images}. So the board can still "
                  "refuse to start a program."]


EMPTY_LINE = "The boot list is empty (its memory reads as blank), so the board starts no program from it."
#: What to do after a read that failed for a reason without a name.
CHECK_AND_REPEAT = "Check the debug cable and the board's power, then run the command again."
CHANGED = ("The boot list could not be read reliably: it changed while tan read it. Make sure that "
           "no program writes it, then run the command again.")


def _dump_command(start: int, end: int) -> str:
    return f"`tan probe dump {hex_addr(start)} 0x{end - start:X} --out FILE`"


def bad_list_message(table: AtocTable, region: AtocRegion) -> str:
    """For `damaged`, `unknown-format` and `unreadable`: what is wrong, and what to do."""
    if table.state == DAMAGED:
        return (f"The boot list is damaged: {table.reason}. Save the memory with "
                f"{_dump_command(region.mram_start, region.end)}, then write the board's programs "
                "again, for example with `tan flash`.")
    if table.state == UNREADABLE:
        return f"The boot list could not be read: {table.reason}. {CHECK_AND_REPEAT}"
    return (f"The board has a boot list, but tan does not know its format: {table.reason}. Update "
            "tan, and if that does not help, report it with the file from "
            f"{_dump_command(region.atoc_start, region.end)}.")
