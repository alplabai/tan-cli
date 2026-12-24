# SPDX-License-Identifier: Apache-2.0
"""Decode the Alif boot list (ATOC) from memory bytes (tan-cli#1696). Pure: no IO.

There is no vendor specification of this layout in our repositories. Everything here was
OBSERVED: alp-sdk's `ulog_alif_atoc_locate()` (`src/update_log/boot_providers.c`), packages
from `app-gen-toc` SE_FW_1.110.00 signed with one setting changed at a time, and memory
dumps. `docs/setools.md` ("The boot list in memory") lists what is known and how.

So the parser is strict: whatever differs from the observed layout is `unknown-format` or
`damaged`, never a guess. It never raises on arbitrary bytes.

This parser does NOT verify signatures. It checks the list's checksum and the SHA-256 of
stored programs, which finds damage, not forgery. `tan.core.atoc_signature` checks the
signatures, for `tan probe boot-list` only. Only the secure enclave checks who signed.
"""
from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import dataclass, replace

from tan.core.atoc_region import AtocRegion
from tan.core.flow_d_report import hex_addr

OK = "ok"
EMPTY = "empty"
DAMAGED = "damaged"
UNKNOWN_FORMAT = "unknown-format"
UNREADABLE = "unreadable"

_SIGNATURE = b"OEMTOC01"
_SIGNATURE_STEM = b"OEMTOC"
_TRAILER_LEN = 0x10
_HEADER_LEN = 0x20
_ENTRY_LEN = 0x20
#: Header word +0xC, the same in every sample. Its meaning is not known.
_HEADER_WORD_C = 0x00020020
#: The largest list seen has 7 entries. The limit keeps a crafted list cheap to refuse.
_MAX_ENTRIES = 32

#: The certificate chain (ARM CryptoCell-312, same constants as boot_providers.c).
_KEY_CERT = b"ckBS"
_CONTENT_CERT = b"ccBS"
_MAX_KEY_CERTS = 4
_CERT_HEADER_LEN = 0x10
_CERT_SIGNATURE_LEN = 384
_RECORD_OFFSET = 0x1B0
_RECORD_LEN = 44
_NOT_LOADED = 0xFFFFFFFF
#: The certificate holds the image's MRAM address plus this offset.
_FLASH_ALIAS = 0x10000000

TYPE_DEVICE = 3
TYPE_APP = 4

#: Flags word, bits 0-3: the core. 0xF is on DEVICE entries, and `app-gen-toc` also writes
#: it for A32_2 and A32_3, so it names no core.
_CORES = {0: "A32_0", 1: "A32_1", 2: "M55_HP", 3: "M55_HE"}
CORE_MASK = 0x00F
FLAG_COMPRESSED = 0x010
FLAG_LOAD = 0x020
FLAG_BOOT = 0x040
FLAG_ENCRYPTED = 0x080
FLAG_DEFERRED = 0x100


@dataclass(frozen=True)
class AtocEntry:
    """One program (or the DEVICE configuration) in the list.

    `core` is `None` when the bytes do not prove one. `image_address`/`size` are the bytes
    as stored in MRAM. `load_address_raw` is the certificate's load address in the secure
    enclave's own address view, `None` for a program that runs in place. `image_matches`
    says whether the stored bytes have the signed hash, `None` when that was not checked
    (outside the window, compressed or encrypted). `key_chain_hash` is the SHA-256 of the
    entry's key certificates, `""` when it has none. It says whether two lists carry the
    same keys, not whether a signature is valid. `signature` stays `not-checked` here; only
    `boot_list_report.judge` sets it. `stored_sha256` is the SHA-256 of the bytes as stored,
    also for a compressed or encrypted program, `None` when they are outside the window."""

    name: str
    object_address: int
    size: int
    type: int
    flags: int
    version: str
    core: str | None
    image_address: int
    signed_hash: str
    load_address_raw: int | None
    key_certificates: int
    image_matches: bool | None
    key_chain_hash: str
    signature: str = "not-checked"
    stored_sha256: str | None = None

    @property
    def image_end(self) -> int:
        return self.image_address + self.size


@dataclass(frozen=True)
class AtocTable:
    """The outcome. `entries` is empty unless `state` is `ok`. `needed_from` is set when the
    package starts below the window: read again from that address. `empty` means
    the region READS as blank; a failed read can look the same. `package_sha256` is set by
    `parse_package` only. `header_text` is the header's 16 bytes at +0x10."""

    state: str
    reason: str = ""
    entries: tuple[AtocEntry, ...] = ()
    package_start: int | None = None
    package_size: int | None = None
    needed_from: int | None = None
    region: AtocRegion | None = None
    header_text: str = ""
    package_sha256: str | None = None


class _Stop(Exception):
    def __init__(self, state: str, reason: str, needed_from: int | None = None) -> None:
        super().__init__(reason)
        self.table = AtocTable(state, reason, needed_from=needed_from)


def parse_atoc(window: bytes | None, base: int, region: AtocRegion) -> AtocTable:
    """Decode the list from `window`, the memory bytes starting at `base`. The window must
    cover the whole atoc region; bytes above its end are ignored."""
    return replace(_parse(window, base, region), region=region)


def _parse(window: bytes | None, base: int, region: AtocRegion) -> AtocTable:
    if not window:
        return AtocTable(UNREADABLE, "no bytes were read")
    if base > region.atoc_start or base + len(window) < region.end:
        return AtocTable(UNREADABLE, "the bytes read do not cover the whole atoc region")
    data = bytes(window[: region.end - base])
    try:
        return _Parser(data, base, region).table()
    except _Stop as stop:
        return stop.table


def parse_package(data: bytes | None, region: AtocRegion) -> AtocTable:
    """Decode a signed package FILE (`AppTocPackage.bin`): exactly one package, which will
    end at `region.end`. Such a file is usually shorter than the atoc region."""
    if not data:
        return AtocTable(UNREADABLE, "the package file is empty")
    start = region.end - len(data)
    if start < region.mram_start:
        return AtocTable(DAMAGED, "the package file is larger than the MRAM")
    table = _parse(data, start, replace(region, atoc_start=max(start, region.atoc_start)))
    if table.state == EMPTY or (table.state == OK and table.package_size != len(data)):
        return AtocTable(DAMAGED, "the package file does not hold exactly one package")
    return replace(table, region=region, package_sha256=hashlib.sha256(data).hexdigest())


class _Parser:
    def __init__(self, data: bytes, base: int, region: AtocRegion) -> None:
        self.data, self.base, self.region = data, base, region
        self.package_start = self.header = region.end

    def at(self, address: int, size: int) -> bytes:
        offset = address - self.base
        return self.data[offset : offset + size]

    def table(self) -> AtocTable:
        atoc = self.data[self.region.atoc_start - self.base :]
        signature = _SIGNATURE_STEM in self.data
        if not signature and atoc.count(atoc[0]) == len(atoc) and atoc[0] in (0x00, 0xFF):
            return AtocTable(EMPTY, "the atoc region reads as blank")

        table_end = self.region.end - _TRAILER_LEN
        if table_end < self.base:
            raise _Stop(UNREADABLE, "there are fewer bytes than a boot list has")
        crc, header, start, size = struct.unpack("<4I", self.at(table_end, _TRAILER_LEN))
        if start + size != self.region.end or not (
            self.region.mram_start <= start <= header <= table_end - _HEADER_LEN
        ):
            raise _Stop(DAMAGED, "the last 16 bytes do not describe a boot list")
        if start < self.base:
            raise _Stop(
                UNREADABLE, f"the package starts at {hex_addr(start)}, below the bytes read", start
            )
        self.package_start, self.header = start, header

        head = self.at(header, _HEADER_LEN)
        if not head.startswith(_SIGNATURE_STEM):
            raise _Stop(DAMAGED, "there is no OEMTOC01 signature where the list should start")
        if not head.startswith(_SIGNATURE):
            raise _Stop(UNKNOWN_FORMAT, "the list has a signature other than OEMTOC01")
        if zlib.crc32(self.at(header, table_end - header)) != crc:
            raise _Stop(DAMAGED, "the checksum of the list is wrong")
        entry_word, word_c = struct.unpack_from("<2I", head, 8)
        count = entry_word >> 16
        if entry_word & 0xFFFF != _ENTRY_LEN or word_c != _HEADER_WORD_C:
            raise _Stop(UNKNOWN_FORMAT, "the list header has values tan has not seen before")
        if count == 0:
            raise _Stop(DAMAGED, "the list has a header but no entries")
        if header + _HEADER_LEN + count * _ENTRY_LEN != table_end:
            raise _Stop(DAMAGED, "the entry count does not fit the length of the list")
        if count > _MAX_ENTRIES:
            raise _Stop(UNKNOWN_FORMAT, f"the list has more than {_MAX_ENTRIES} entries")

        used: list[tuple[int, int]] = []
        found = tuple(
            self.entry(header + _HEADER_LEN + i * _ENTRY_LEN, used) for i in range(count)
        )
        used.sort()
        if any(low_end > high for (_, low_end), (high, _) in zip(used, used[1:])):
            raise _Stop(DAMAGED, "two entries use the same memory")
        # Only now, with no byte used twice, does hashing cost at most one pass.
        entries = tuple(self.with_hashes(entry, cert) for entry, cert in found)
        text = head[0x10:].rstrip(b"\0").decode("latin-1")
        return AtocTable(OK, "", entries, start, size, header_text=text)

    def with_hashes(self, entry: AtocEntry, content_cert: int) -> AtocEntry:
        """`entry` with its key certificates hashed and its stored bytes checked."""
        chain = self.at(entry.object_address, content_cert - entry.object_address)
        stored = matches = None
        if entry.image_address >= self.base:
            stored = hashlib.sha256(self.at(entry.image_address, entry.size)).hexdigest()
            if not entry.flags & (FLAG_COMPRESSED | FLAG_ENCRYPTED):
                matches = stored == entry.signed_hash
        return replace(
            entry,
            image_matches=matches,
            stored_sha256=stored,
            key_chain_hash=hashlib.sha256(chain).hexdigest() if chain else "",
        )

    def entry(self, address: int, used: list[tuple[int, int]]) -> tuple[AtocEntry, int]:
        """One entry, nothing hashed yet, and the address of its content certificate."""
        obj, size, kind, flags, version, raw_name, padding = struct.unpack(
            "<5I8s4s", self.at(address, _ENTRY_LEN)
        )
        text = raw_name.rstrip(b"\0")
        if not text or not all(0x21 <= byte <= 0x7E for byte in text):
            raise _Stop(DAMAGED, "an entry has no readable name")
        name = text.decode("ascii")

        if any(padding) or version & 0xFF:
            raise _Stop(UNKNOWN_FORMAT, f"{name}: the entry has values tan has not seen before")

        cert, words, key_certs = self.content_certificate(name, obj)
        record = cert + words * 4 - _RECORD_LEN
        digest = self.at(record, 32)
        load, size_digits, encrypted = struct.unpack("<3I", self.at(record + 32, 12))
        param = cert + words * 4 + _CERT_SIGNATURE_LEN
        flash, length = struct.unpack("<2I", self.at(param, 8))
        used.append((obj, param + 8))

        # The signed size is written as decimal digits: 4480 bytes reads 0x4480.
        if f"{size_digits:x}" != str(length):
            raise _Stop(UNKNOWN_FORMAT, f"{name}: the certificate states the size in an unknown way")
        if size == 0 or (size != length and not flags & FLAG_COMPRESSED):
            raise _Stop(DAMAGED, f"{name}: the entry and its certificate disagree on the size")
        if encrypted != bool(flags & FLAG_ENCRYPTED) or (load != _NOT_LOADED) != bool(
            flags & FLAG_LOAD
        ):
            raise _Stop(DAMAGED, f"{name}: the entry and its certificate disagree on the flags")

        image = self.image(name, flash, size)
        used.append((image, image + size))
        entry = AtocEntry(
            name=name,
            object_address=obj,
            size=size,
            type=kind,
            flags=flags,
            version=f"{version >> 24}.{version >> 16 & 0xFF}.{version >> 8 & 0xFF}",
            core=_CORES.get(flags & CORE_MASK) if kind == TYPE_APP else None,
            image_address=image,
            signed_hash=digest.hex(),
            load_address_raw=None if load == _NOT_LOADED else load,
            key_certificates=key_certs,
            image_matches=None,
            key_chain_hash="",
        )
        return entry, cert

    def image(self, name: str, flash: int, size: int) -> int:
        """The MRAM address of a stored program, checked against the MRAM and the package."""
        image = flash - _FLASH_ALIAS
        if image < self.region.mram_start or image + size > self.region.end:
            raise _Stop(UNKNOWN_FORMAT, f"{name}: the image is not in this MRAM")
        if image + size > (self.header if image >= self.package_start else self.package_start):
            raise _Stop(DAMAGED, f"{name}: the image overlaps the boot list")
        return image

    def content_certificate(self, name: str, address: int) -> tuple[int, int, int]:
        """`(address, body words, key certificates before it)` of the content certificate."""
        for key_certs in range(_MAX_KEY_CERTS + 1):
            if not self.package_start <= address <= self.header - _CERT_HEADER_LEN:
                break
            magic, words, flags = struct.unpack("<4s4x2I", self.at(address, _CERT_HEADER_LEN))
            words &= 0xFFFF
            end = address + words * 4 + _CERT_SIGNATURE_LEN
            if magic == _KEY_CERT:
                address = end
                continue
            if magic != _CONTENT_CERT:
                break
            if flags >> 16 & 0xF != 1 or words * 4 != _RECORD_OFFSET + _RECORD_LEN:
                raise _Stop(UNKNOWN_FORMAT, f"{name}: the certificate has an unknown layout")
            if end + 8 > self.header:
                break
            return address, words, key_certs
        raise _Stop(DAMAGED, f"{name}: the entry does not lead to a certificate")
