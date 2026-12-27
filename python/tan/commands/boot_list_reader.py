# SPDX-License-Identifier: Apache-2.0
"""The two J-Link sessions that read the boot list (ATOC) of an E1M-AEN board, for `tan probe
boot-list` (tan-cli#1696) and for `tan flash --ram` (tan-cli#1699). Each caller runs the
sessions its own way (`ask`) and words its own refusals. `tan.core.boot_list_read` says what is
read and why."""
from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable, Sequence
from typing import Any

from tan.commands import flash_cmd as fc
from tan.core import boot_list_read as br
from tan.core import boot_list_report as report
from tan.core import jlink_session as js
from tan.core import probe_dump as pd
from tan.core import probe_plan as pp
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_scan import RawEntry, a32_entries
from tan.core.atoc_table import AtocTable, parse_atoc
from tan.core.flow_d_report import hex_addr
from tan.core.som_schema_version import is_supported_som_schema_version
from tan.core.system_manifest import SystemManifestError, load_yaml_document

#: `ask(label, script, options=..., **job)` runs one read session (the fields of
#: `jlink_runner.Job`) and gives its result. It raises when the session failed or another board
#: answered.
Ask = Callable[..., js.SessionResult]


class NotRead(Exception):
    """The sessions ended well, but there is no reliable list. The text is a full message. `a32`:
    the A32 programs that the bytes show all the same (`atoc_scan`)."""

    def __init__(self, message: str, a32: tuple[RawEntry, ...] = ()) -> None:
        super().__init__(message)
        self.a32 = a32


def _not_read(why: str, a32: tuple[RawEntry, ...] = ()) -> NotRead:
    return NotRead(f"The boot list could not be read: {why}. {report.CHECK_AND_REPEAT}", a32)


def som_preset(path: str) -> dict[str, Any] | None:
    """The SoM metadata file, or `None` when tan cannot use it."""
    try:
        with open(path, encoding="utf-8") as fh:
            root = load_yaml_document(fh.read())
    except (OSError, UnicodeDecodeError, SystemManifestError):
        return None
    usable = isinstance(root, dict) and is_supported_som_schema_version(root.get("schema_version"))
    return root if usable else None


def read_boot_list(
    ask: Ask, pre: Sequence[str], options: Sequence[str], region: AtocRegion
) -> tuple[AtocTable, tuple[RawEntry, ...]]:
    """The decoded list, with the damage that its checksum does not cover (`report.judge`), and
    the A32 programs that its bytes show, also when the list is refused (`atoc_scan`).
    `options`: the J-Link options of a plain read. Raises `NotRead` and what `ask` raises."""
    first = _first_trailer(ask, pre, options, region)
    directory = tempfile.mkdtemp(prefix="tan-boot-list-")
    try:
        return _package(ask, pre, options, region, first, os.path.join(directory, "region.bin"))
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def read_halted_list(
    ask: Ask, pre: Sequence[str], options: Sequence[str], region: AtocRegion
) -> tuple[AtocTable, tuple[RawEntry, ...]]:
    """The same for a core that is halted already and must stay so (`br.halted_list_script`). One session
    reads the `atoc` row of the metadata, with the trailer. Only when that trailer names a package that
    starts below the row, one more reads all of it."""
    directory = tempfile.mkdtemp(prefix="tan-boot-list-")
    staged = os.path.join(directory, "region.bin")
    try:
        address = region.atoc_start & ~3
        data, a32 = _halted(ask, pre, options, region, address, staged)
        needed, _length = br.read_range(data[-br.TRAILER_BYTES :], region)
        if needed < address:
            address = needed
            data, a32 = _halted(ask, pre, options, region, address, staged)
            if br.read_range(data[-br.TRAILER_BYTES :], region)[0] != address:
                raise NotRead(report.CHANGED, a32)
        return report.judge(parse_atoc(data, address, region), data, address), a32
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _halted(
    ask: Ask, pre: Sequence[str], options: Sequence[str], region: AtocRegion, address: int,
    staged: str,
) -> tuple[bytes, tuple[RawEntry, ...]]:
    """The bytes from `address` to the end of the region, and the A32 programs in them."""
    length = region.end - address
    data, last, a32 = _region(
        ask, "bootListHalted", br.halted_list_script(pre, staged, region, address, length), options,
        region, address, staged)
    if not br.same_list(last, data, last):
        raise NotRead(report.CHANGED, a32)
    return data, a32


def _first_trailer(
    ask: Ask, pre: Sequence[str], options: Sequence[str], region: AtocRegion
) -> bytes:
    address, count = br.trailer_address(region), br.TRAILER_BYTES // 4
    res = ask("trailer", pp.read_script(pre, address, count), options=options)
    words = res.facts.words(address, count)
    if words is None:
        raise _not_read(f"J-Link could not read the memory at {hex_addr(address)}")
    return br.trailer_bytes(words)


def _package(
    ask: Ask, pre: Sequence[str], options: Sequence[str], region: AtocRegion, first: bytes,
    staged: str,
) -> tuple[AtocTable, tuple[RawEntry, ...]]:
    """The second read, decoded. The trailer must be the same before, in and after it."""
    address, length = br.read_range(first, region)
    data, last, a32 = _region(
        ask, "bootList", br.list_script(pre, staged, region, address, length), options, region,
        address, staged)
    if not br.same_list(first, data, last):
        raise NotRead(report.CHANGED, a32)
    return report.judge(parse_atoc(data, address, region), data, address), a32


def _region(
    ask: Ask, label: str, script: str, options: Sequence[str], region: AtocRegion, address: int,
    staged: str,
) -> tuple[bytes, bytes, tuple[RawEntry, ...]]:
    """One session with a `savebin` from `address` to the end of the region: `(its bytes, the trailer that
    was read behind it, the A32 programs in it)`. `NotRead` when it is not all there."""
    length = region.end - address
    speed = int(options[options.index("-speed") + 1])
    res = ask(
        label, script,
        options=pd.dump_options(options),
        timeout_s=pd.dump_timeout_s(length, speed, js.time_limit_s(js.Kind.READ)),
        work_s=pd.dump_timeout_s(length, speed, 0.0),
        prepare=lambda: fc._unlink(staged),  # never use what a crashed try left behind
    )
    try:
        with open(staged, "rb") as fh:
            data = fh.read()
    except OSError:
        data = None
    last = res.facts.words(br.trailer_address(region), br.TRAILER_BYTES // 4)
    problem = pd.size_problem(length, None if data is None else len(data))
    a32 = a32_entries(data) if data and not problem else ()
    if problem or data is None or last is None or res.facts.memory_error or res.facts.core_error:
        raise _not_read(
            problem or f"J-Link could not read the memory from {hex_addr(address)} on", a32)
    return data, br.trailer_bytes(last), a32
