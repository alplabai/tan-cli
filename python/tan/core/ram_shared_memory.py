# SPDX-License-Identifier: Apache-2.0
"""Does a `tan flash --ram` image use memory that a program on the A32 cores can be using?
(tan-cli#1699). Pure: no IO.

The M55-HE has its own ITCM and DTCM. Everything else is shared: Linux on the A32 cores keeps
its memory in SRAM0 and SRAM1, and the M55 sees SRAM1 at an address that does not look like
SRAM0's. So this module does not list the shared memory. Every byte that is not in the core's
own TCM counts, and then the board's boot list says whether it starts an A32 program.

The memory comes from the ELF's segments and sections, and from the regions that the build's
devicetree names (`dts_shared_regions`, tan-cli#1734): the RPMsg buffers of alp-sdk's
`aen-alp-rpc` have no section."""
from __future__ import annotations

import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from tan.core.atoc_scan import RawEntry
from tan.core.atoc_table import DAMAGED, EMPTY, OK, TYPE_DEVICE, UNKNOWN_FORMAT, AtocTable
from tan.core.boot_list_report import start_of
from tan.core.dts_shared_regions import DtsRegions
from tan.core.flow_d_report import hex_addr
from tan.core.ram_run import Apertures, ElfImage, RamImage

#: `[start, end)`
Span = tuple[int, int]

#: `ram.sharedMemory.a32`
IN_LIST = "in-list"
NOT_IN_LIST = "not-in-list"
UNKNOWN = "unknown"
#: the image needs no check, or the run stopped before it (`--dry-run`, no `--confirm`)
NOT_READ = "not-read"

_M55 = ("M55_HE", "M55_HP")
_SHF_ALLOC, _SHF_TLS = 0x2, 0x400
_SHT_NOBITS = 8
_NO_SECTIONS = "its ELF file has no section table"
#: Ranges that a message names; the JSON has all.
_NAMED = 3


def allocated_sections(elf: bytes) -> list[Span] | None:
    """The memory of every section that has some, `.bss`, `noinit`, stacks and NOLOAD buffers
    included. `None`: the file has no section table, so tan cannot tell. `elf` has passed
    `ram_run.parse_elf`."""
    offset, = struct.unpack_from("<I", elf, 32)
    size, count = struct.unpack_from("<HH", elf, 46)
    if not offset or not count:
        return None
    found = []
    for i in range(count):
        _name, kind, flags, address, _at, length = struct.unpack_from("<6I", elf, offset + i * size)
        # `.tbss` only describes a template: it takes no memory at its address.
        template = kind == _SHT_NOBITS and flags & _SHF_TLS
        if flags & _SHF_ALLOC and length and not template:
            found.append((address, address + length))
    return found


def used_memory(elf: ElfImage, data: bytes, image: RamImage) -> list[Span]:
    """Everything that the load writes or the program is linked to use. `data`: the ELF file."""
    run = [(s.vaddr, s.vaddr + s.memsz) for s in elf.segments if s.memsz]
    load = [(s.paddr, s.paddr + s.filesz) for s in elf.segments if s.filesz]
    # The stack grows down, so the first word is below the initial SP.
    stack = (max(image.initial_sp - 4, 0), image.initial_sp)
    sections = allocated_sections(data) or []
    # tan clears it (`ram_console_clear`), and only a symbol may name it.
    console = [(image.console[0], sum(image.console))] if image.console else []
    return [*run, *load, *sections, *console, (image.base, image.base + image.size), stack]


def outside(used: Iterable[Span], own: Sequence[Span]) -> tuple[Span, ...]:
    """The parts of `used` that are not in `own`, sorted and joined."""
    parts = list(used)
    for low, high in own:
        cut = []
        for start, end in parts:
            cut += [(start, min(end, low)), (max(start, high), end)]
        parts = [(start, end) for start, end in cut if start < end]
    joined: list[Span] = []
    for start, end in sorted(parts):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return tuple(joined)


@dataclass(frozen=True)
class SharedMemory:
    """`ram.sharedMemory`: the memory outside the core's TCM that the image uses, and what the
    boot list says about it. `programs`: those that are not proven to be for an M55. `reason`:
    why `a32` is `unknown`, for a sentence after "because"; `detail`: the same, more exact."""

    ranges: tuple[Span, ...]
    a32: str = NOT_READ
    state: str | None = None
    programs: tuple[dict[str, Any], ...] = ()
    reason: str | None = None
    detail: str | None = None
    #: `[start, end)` of SRAM0, for its name in a message
    sram0: Span | None = None
    #: the parts of `ranges` that only the devicetree names, so the map file does not show them
    named: tuple[Span, ...] = ()

    def data(self) -> dict[str, Any]:
        """Every key is always there."""
        return {
            "ranges": [{"address": hex_addr(low), "size": high - low} for low, high in self.ranges],
            "a32": self.a32,
            "bootListState": self.state,
            "programs": list(self.programs),
            "reason": self.detail or self.reason,
        }

    def words(self) -> str:
        """`memory outside the core's own ITCM and DTCM (SRAM0 0x02010000-0x0208FFFF)`."""
        return f"memory outside the core's own ITCM and DTCM ({self._spelled(self.ranges)})"

    def _spelled(self, spans: tuple[Span, ...]) -> str:
        named = []
        for low, high in spans[:_NAMED]:
            in_sram0 = self.sram0 and self.sram0[0] <= low and high <= self.sram0[1]
            named.append(f"{'SRAM0 ' if in_sram0 else ''}{hex_addr(low)}-{hex_addr(high - 1)}")
        more = len(spans) - _NAMED
        rest = f" and {more} more" if more > 0 else ""
        return f"{', '.join(named)}{rest}"

    def source(self) -> str:
        """The sentence that says where `named` comes from, with a space in front, or nothing."""
        if not self.named:
            return ""
        what = "this memory" if self.named == self.ranges else f"{self._spelled(self.named)} of it"
        return f" The build's zephyr.dts names {what} (`zephyr,ipc-shm` or `memory-region`)."


def shared_memory(
    elf: ElfImage, data: bytes, image: RamImage, apertures: Apertures, dtcm_global: int | None,
    devicetree: DtsRegions = DtsRegions(),
) -> SharedMemory:
    """What the image uses besides its TCM. `dtcm_global`: the address of the core's DTCM for
    the other bus masters, `None` when the metadata has none (then it counts as shared).
    `devicetree`: what the build's `zephyr.dts` adds; it can never take memory away."""
    own = [(base, base + size) for base, size in apertures.tcm]
    if dtcm_global is not None:
        own.append((dtcm_global, dtcm_global + apertures.data[0][1]))
    sram0 = next(((b, b + n) for b, n in apertures.data if (b, n) not in apertures.tcm), None)
    linked = used_memory(elf, data, image)
    shared = SharedMemory(outside([*linked, *devicetree.ranges], own), sram0=sram0,
                          named=outside(devicetree.ranges, [*own, *linked]))
    if not shared.ranges:
        if allocated_sections(data) is None:
            return unknown(shared, _NO_SECTIONS)
        if devicetree.problem:
            return unknown(shared, f"the zephyr.dts of the build cannot be used: {devicetree.problem}")
    return shared


_WHY = {
    EMPTY: "the boot list of the board reads as empty, and a failed read can look the same",
    DAMAGED: "the boot list of the board is damaged",
    UNKNOWN_FORMAT: "the boot list of the board has a format that tan does not know",
}
NOT_READABLE = "the boot list of the board could not be read"


def judge_list(
    shared: SharedMemory, table: AtocTable, a32: Sequence[RawEntry] = ()
) -> SharedMemory:
    """`shared` with the answer of the boot list. An A32 program counts whatever its start flag
    says, because another program, such as a boot loader, can start it, and whatever the state of
    the list is: `a32` are the programs that a refused list still shows (`atoc_scan`). A core that
    the list does not name (0xF, which `app-gen-toc` also writes for the A32_2 and A32_3) is
    `unknown`, never "no A32"."""
    others: list[Any] = [e for e in table.entries if e.type != TYPE_DEVICE and e.core not in _M55]
    if not table.entries:
        others = list(a32)
    programs = tuple({"name": e.name, "core": e.core, "start": start_of(e)} for e in others)
    found = replace(shared, state=table.state, programs=programs)
    if any(e.core is not None for e in others):
        return replace(found, a32=IN_LIST)
    if table.state != OK:
        return unknown(found, _WHY.get(table.state, NOT_READABLE), table.reason, table.state)
    if others:
        names = ", ".join(e.name for e in others)
        return unknown(found, f"the boot list of the board does not say which core runs {names}",
                       state=table.state)
    return replace(found, a32=NOT_IN_LIST)


def unknown(
    shared: SharedMemory, reason: str, detail: str | None = None, state: str | None = None
) -> SharedMemory:
    return replace(shared, a32=UNKNOWN, reason=reason, detail=detail or None, state=state)


def stop_words(shared: SharedMemory) -> str:
    names = [p["name"] for p in shared.programs if p["core"] is not None]
    one = len(names) == 1
    what = "the A32 program" if one else "the A32 programs"
    without = f"flash a boot package without {'that program' if one else 'those programs'}"
    if not shared.named:
        step = f"Build the image for ITCM and DTCM only, or {without}, restart the board and try again."
    elif shared.named == shared.ranges:
        step = (f"To run this image, {without}, restart the board and try again; if the program does "
                "not use this memory, take it out of the devicetree and build again.")
    else:
        step = (f"Build the image for ITCM and DTCM only, also in its devicetree, or {without}, "
                "restart the board and try again.")
    return (f"Nothing was loaded: this image uses {shared.words()}, where {what} in the boot list of "
            f"this board ({', '.join(names)}, normally Linux) can keep data.{shared.source()} {step}")


def unknown_words(shared: SharedMemory) -> str:
    if not shared.ranges:
        how = " with its section table" if shared.reason == _NO_SECTIONS else ""
        return (f"tan cannot tell which memory this image uses, because {shared.reason}. If this board "
                "can run Linux, do not trust this run: restart the board and build the image again"
                f"{how}.")
    if not shared.named:
        step = "build the image for ITCM and DTCM only"
    elif shared.named == shared.ranges:
        step = "run this image only with a boot package that has no A32 program"
    else:
        step = "build the image for ITCM and DTCM only, also in its devicetree"
    return (f"This image uses {shared.words()}, and tan cannot tell whether a program on the A32 cores, "
            f"normally Linux, uses it too, because {shared.reason}.{shared.source()} If this board can "
            f"run Linux, do not trust this run: restart the board and {step}.")


def with_cause(shared: SharedMemory, text: str) -> str:
    """`text` of a run that failed after the image was written, with the A32 as a possible cause
    when the image uses shared memory. Also when the list names no A32 program: a Linux that was
    started before the list changed still runs."""
    if not shared.ranges:
        return text
    return (f"{text.rstrip().removesuffix('.')}. The image also uses {shared.words()}, so a program that "
            f"runs on the A32 cores, for example Linux, is a possible cause.{shared.source()}")
