# SPDX-License-Identifier: Apache-2.0
"""The words and the JSON of `tan probe boot-list` (tan-cli#1696). Pure: no IO.

`data.bootList.state` is the decoder's state (`tan.core.atoc_table`), except that `judge`
turns `ok` into `damaged` for damage that the checksum of the list does not cover: it covers
the header and the entries, not the certificates and the programs. A certificate that tan
does not know turns `ok` into `unknown-format`."""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from tan.core.atoc_region import AtocRegion
from tan.core.atoc_scan import RawEntry
from tan.core.atoc_signature import INVALID, NOT_CHECKED, check_certificates
from tan.core.atoc_table import (
    DAMAGED,
    EMPTY,
    FLAG_BOOT,
    FLAG_COMPRESSED,
    FLAG_DEFERRED,
    FLAG_ENCRYPTED,
    FLAG_LOAD,
    OK,
    TYPE_APP,
    TYPE_DEVICE,
    UNKNOWN_FORMAT,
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
    START_NONE: "is not started by this list, but another program, such as a boot loader, can start it",
}
_KINDS = {TYPE_APP: "program", TYPE_DEVICE: "device-configuration"}
_IMAGE_CHECK = {None: "not-checked", True: "match", False: "mismatch"}


def start_of(entry: AtocEntry | RawEntry) -> str | None:
    """`None` for an entry that is no program."""
    if entry.type != TYPE_APP:
        return None
    if entry.flags & FLAG_DEFERRED:
        return START_DEFERRED
    if entry.flags & FLAG_BOOT:
        return START_BOOT
    return START_LOAD_ONLY if entry.flags & FLAG_LOAD else START_NONE


#: The reason when the end of the region is blank and the rest of it is not. The state stays
#: `damaged`, but "the list is damaged" would say too much: there may be no list any more.
_BLANK_END = ("the last 16 bytes of its memory, which say where the list is, are blank, but there "
              "are other bytes before them")


def judge(table: AtocTable, data: bytes, base: int) -> AtocTable:
    """`table` with the certificates and the stored programs taken into account. `data` are
    the bytes it was decoded from; they start at `base` and end with the region."""
    if table.state == EMPTY:
        return replace(table, reason=f"{table.reason}, and a failed read can look the same")
    if table.state == DAMAGED and data[-16:] in (bytes(16), b"\xff" * 16):
        return replace(table, reason=_BLANK_END)
    if table.state != OK:
        return table
    entries, damaged, unknown = [], [], []
    for entry in table.entries:
        status, why = check_certificates(
            data[entry.object_address - base :], entry.key_certificates)
        entries.append(replace(entry, signature=status))
        if status == INVALID:
            damaged.append(f"{entry.name}: {why}")
        elif status == NOT_CHECKED:
            unknown.append(f"{entry.name}: {why}")
        if entry.image_matches is False:
            damaged.append(f"{entry.name}: the stored bytes are not the signed ones")
    state = DAMAGED if damaged else UNKNOWN_FORMAT if unknown else OK
    return replace(
        table, state=state, reason="; ".join(damaged or unknown), entries=tuple(entries))


def _entry_data(entry: AtocEntry) -> dict[str, Any]:
    load = entry.load_address_raw
    runs = start_of(entry) not in (None, START_NONE)
    return {
        "name": entry.name,
        "kind": _KINDS.get(entry.type, "unknown"),
        "core": entry.core,
        "version": entry.version,
        "start": start_of(entry),
        "address": hex_addr(entry.image_address),
        "size": entry.size,
        "runsInPlace": load is None if runs else None,
        "loadAddressSecureEnclave": None if load is None else hex_addr(load),
        "compressed": bool(entry.flags & FLAG_COMPRESSED),
        "encrypted": bool(entry.flags & FLAG_ENCRYPTED),
        "flags": f"0x{entry.flags:X}",
        "imageCheck": _IMAGE_CHECK[entry.image_matches],
        "signature": entry.signature,
    }


def list_data(table: AtocTable, region: AtocRegion | None) -> dict[str, Any]:
    """`data.bootList`. Every key is always there. `region` is only `None` in `tan flash`, when the
    metadata does not say where the list is."""
    return {
        "state": table.state,
        "reason": table.reason or None,
        "region": region and {
            "address": hex_addr(region.atoc_start), "end": hex_addr(region.end)},
        "packageAddress": None if table.package_start is None else hex_addr(table.package_start),
        "packageSize": table.package_size,
        "entries": [_entry_data(e) for e in table.entries],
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
    images = (f"; the stored bytes of {_names(unchecked)} (outside the memory that tan read, "
              "compressed or encrypted)" if unchecked else "")
    return [said, "tan found no damage, and the signatures of all entries are valid. Not checked: "
                  f"whether the chip accepts the signing key{images}."]


EMPTY_LINE = ("The boot list is empty: its memory reads as blank. A failed read can look the same. If "
              "the list is really empty, the board starts no program from it.")
#: What to do after a read that failed for a reason without a name.
CHECK_AND_REPEAT = "Check the debug cable and the board's power, then run the command again."
CHANGED = ("The boot list could not be read reliably: it changed while tan read it. Make sure that "
           "no program writes it, then run the command again.")


def _dump_command(start: int, end: int, core: str | None) -> str:
    return (f"`tan probe dump {hex_addr(start)} 0x{end - start:X} --out FILE"
            f"{f' --core {core}' if core else ''}`")


def bad_list_message(table: AtocTable, region: AtocRegion, core: str | None = None) -> str:
    """For `damaged`, `unknown-format` and `unreadable`: what is wrong, and what to do. `core`: the `--core`
    of this command."""
    if table.state == DAMAGED:
        head = "There is no valid boot list" if table.reason == _BLANK_END else "The boot list is damaged"
        return (f"{head}: {table.reason}. Run the command again to rule out a read error. If the "
                "result is the same, save the memory with "
                f"{_dump_command(region.mram_start, region.end, core)}. Then write a complete package with "
                "all programs of this board. `tan flash` writes only the programs of your project, "
                "and others, for example Linux, would no longer start.")
    if table.state == UNREADABLE:
        return f"The boot list could not be read: {table.reason}. {CHECK_AND_REPEAT}"
    return ("The board has a boot list that tan cannot check: its format is new to tan, or the list is "
            f"damaged: {table.reason}. Run the command again to rule out a read error. If the result is "
            "the same, update tan. If that does not help, report it with the file from "
            f"{_dump_command(region.atoc_start, region.end, core)}.")
