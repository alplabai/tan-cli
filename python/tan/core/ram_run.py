# SPDX-License-Identifier: Apache-2.0
"""Pure logic for AEN Flow C -- a J-Link ITCM RAM-run (tan-cli#1313).

Flow C loads a Zephyr image into ITCM over SWD, points the core at its reset
handler, lets it run and reads `ram_console_buf` back. **Nothing touches MRAM.**
The proven raw helper is alp-sdk `scripts/bench/aen/ram-run.sh` (+ `reread.sh`);
this module is its decision half, with no IO beyond reading the ELF bytes it is
given:

* a minimal ELF32 reader (no `pyelftools`: tan declares no such dependency and
  the toolchain's `readelf`/`nm` are not guaranteed to be on the host) -- the
  LOAD segments and the symbol table;
* [`plan_ram_image`]: the load address DERIVED from the LOAD segment with the
  lowest `p_paddr` among those with a nonzero `p_filesz` (never "the first LOAD
  segment", which is often a zero-FileSiz `.bss` in DTCM -- loading there splats
  live RAM), the refusals the script makes (MRAM-linked image, implausible base,
  vector table that disagrees with the ELF entry), and the initial SP/PC read
  from the vector table;
* the J-Link Commander scripts for the load session and the console read;
* [`decode_console`]: the `mem8` dump -> text, exactly the script's awk.
"""
from __future__ import annotations

import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field

from tan.core import core_proof, ram_cache
from tan.core.jlink_output import attached_core, parse_dp_read, read
from tan.core.watchdog import Watchdog

#: Registered issue codes (`contract/issue-codes.json`).
CODE_NOT_RAM_LINKED = "flash.ram-image-not-ram-linked"
CODE_CONSOLE_SYMBOL_MISSING = "flash.ram-console-symbol-missing"
CODE_FAILED = "flash.ram-failed"
CODE_CORE_UNSUPPORTED = "flash.ram-core-unsupported"
CODE_CORE_MISMATCH = "flash.ram-core-mismatch"
CODE_CORE_UNCONFIRMED = "flash.ram-core-unconfirmed"

#: The RAM console buffer symbol (`CONFIG_RAM_CONSOLE`).
#: SRAM0's local aperture base on the AEN parts (shared with `core.size`).
SRAM0_BASE = 0x02000000

CONSOLE_SYMBOL = "ram_console_buf"

#: Largest region one `mem8` command reads (bench-env.sh `bench_mem8_chunks`).
MEM8_CHUNK = 65536
#: Upper bound on the console read, so a corrupt symbol size cannot ask for MiBs.
MAX_CONSOLE_BYTES = 64 * 1024
#: ELF reader bounds: a symbol table this large, or one whose entries are smaller than
#: an Elf32_Sym, is not a Zephyr image and is not trusted for an address.
MAX_SYMBOLS = 200_000
MAX_SECTIONS = 4096
ELF32_SYM_SIZE = 16
#: What the script reads when the symbol carries no size.
DEFAULT_CONSOLE_BYTES = 0x600

MRAM_BASE = 0x80000000


class RamRunError(Exception):
    """A Flow C refusal. `code` is the registered issue code."""

    def __init__(self, message: str, code: str = CODE_FAILED) -> None:
        super().__init__(message)
        self.code = code


# ── ELF32 ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Segment:
    paddr: int
    vaddr: int
    filesz: int
    memsz: int
    #: ELF `p_flags` (PF_X = 1). Defaults to R+X so hand-built segments stay executable.
    flags: int = 5


@dataclass(frozen=True)
class ElfImage:
    entry: int
    segments: tuple[Segment, ...]
    #: name -> (address, size)
    symbols: dict[str, tuple[int, int]]
    #: names the symbol table defines more than once at different addresses (static
    #: symbols of the same name in several files); `symbols` keeps the first of them.
    ambiguous: frozenset[str] = frozenset()


def parse_elf(data: bytes) -> ElfImage:
    """Parse the parts of a little-endian ELF32 that Flow C needs. Raises
    `RamRunError` for anything else (a 64-bit or big-endian file, a truncated
    one): guessing at a load address from a file we cannot read is how a
    resident app's stack gets overwritten."""
    if len(data) < 52 or data[:4] != b"\x7fELF":
        raise RamRunError("not an ELF file")
    if data[4] != 1 or data[5] != 1:
        raise RamRunError("only little-endian ELF32 images are supported")
    try:
        (_t, _m, _v, entry, phoff, shoff, _f, _eh, phentsize, phnum, shentsize, shnum, _si) = (
            struct.unpack_from("<HHIIIIIHHHHHH", data, 16)
        )
        segments = []
        for i in range(phnum):
            off = phoff + i * phentsize
            p_type, _o, p_vaddr, p_paddr, p_filesz, p_memsz, p_flags = struct.unpack_from(
                "<IIIIIII", data, off
            )
            if p_type == 1:  # PT_LOAD
                segments.append(Segment(p_paddr, p_vaddr, p_filesz, p_memsz, p_flags))
        symbols, ambiguous = _symbols(data, shoff, shentsize, shnum)
    except struct.error as err:
        raise RamRunError(f"truncated ELF file ({err})") from err
    return ElfImage(entry, tuple(segments), symbols, ambiguous)


def _symbols(
    data: bytes, shoff: int, shentsize: int, shnum: int
) -> tuple[dict[str, tuple[int, int]], frozenset[str]]:
    out: dict[str, tuple[int, int]] = {}
    ambiguous: set[str] = set()
    if not shoff or not shnum:
        return out, frozenset()
    if shnum > MAX_SECTIONS:
        raise RamRunError(f"the ELF declares {shnum} sections; refusing to parse it")
    headers = [
        struct.unpack_from("<IIIIIIIIII", data, shoff + i * shentsize) for i in range(shnum)
    ]
    for _name, sh_type, _fl, _addr, sh_off, sh_size, sh_link, _info, _align, sh_entsize in headers:
        if sh_type != 2:  # SHT_SYMTAB
            continue
        if sh_entsize < ELF32_SYM_SIZE:
            raise RamRunError(
                f"the ELF symbol table declares an entry size of {sh_entsize} B "
                f"(an Elf32_Sym is {ELF32_SYM_SIZE}); refusing to read symbols from it"
            )
        if sh_size // sh_entsize > MAX_SYMBOLS:
            raise RamRunError(
                f"the ELF symbol table has {sh_size // sh_entsize} entries (cap {MAX_SYMBOLS})"
            )
        if sh_link >= len(headers):
            continue
        str_off, str_size = headers[sh_link][4], headers[sh_link][5]
        strtab = data[str_off : str_off + str_size]
        for i in range(sh_size // sh_entsize):
            st_name, st_value, st_size, _info2, _other, _shndx = struct.unpack_from(
                "<IIIBBH", data, sh_off + i * sh_entsize
            )
            end = strtab.find(b"\0", st_name)
            name = strtab[st_name : end if end >= 0 else None].decode("ascii", "replace")
            if name:
                if out.setdefault(name, (st_value, st_size)) != (st_value, st_size):
                    ambiguous.add(name)
    return out, frozenset(ambiguous)


# ── the image plan ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RamImage:
    base: int
    entry: int  # PC to run from, thumb bit cleared
    initial_sp: int
    reset_vector: int
    size: int
    console: tuple[int, int] | None  # (address, size) of ram_console_buf
    #: False: the ELF gives `ram_console_buf` the size 0, and the size in `console` is tan's default
    console_sized: bool = field(default=True, kw_only=True)
    #: the load session brings the caches to the reset state first (`ram_cache`)
    reset_caches: bool = False
    #: the folder of `ram_cache.FILES`
    cache_folder: str = ""
    #: the load session switches it off first: nothing resets here, so the image would inherit it
    watchdog: Watchdog | None = None
    #: `(file of zeros, address, size)`: the load session clears the RAM console (`ram_console_clear`)
    clears: tuple[tuple[str, int, int], ...] = ()


#: The cores tan will RAM-run. The HP core's debug AP selection (AP 0x00200000 vs the
#: HE's 0x00300000 on evk-01) is not bench-proven through tan, so a slice other than
#: the HE core is refused rather than risking loading HE's recipe into the wrong core.
SUPPORTED_CORE = "M55_HE"

#: Per-core ITCM global aliases (the recipe's load bases): HE 0x58000000, HP 0x50000000.
_ITCM_GLOBAL = {"M55_HE": 0x58000000, "M55_HP": 0x50000000}


@dataclass(frozen=True)
class Apertures:
    """Where a core's code and data may live, with SIZES from the SoC metadata's
    `sram_banks_kb` (never invented): `code` / `data` are `(base, size)` lists. `tcm`: the part
    of them that belongs to the core alone; SRAM0 is shared (tan-cli#1699)."""

    code: tuple[tuple[int, int], ...]
    data: tuple[tuple[int, int], ...]
    tcm: tuple[tuple[int, int], ...] = ()
    #: the DTCM of both cores in KB, for the proof of the core (`core_proof`, tan-cli#1756)
    dtcm_kb: dict[str, float] = field(default_factory=dict)


def runs_in_ram(core_id: str) -> bool:
    """The one rule for `core_refusal` and for `--ram` without `--core`."""
    return core_id.upper() == SUPPORTED_CORE


def core_refusal(core_id: str) -> str | None:
    """Why this core is refused with `flash.ram-core-unsupported`. Asked before anything about the
    image: no rebuild of it can help (tan-cli#1693)."""
    if runs_in_ram(core_id):
        return None
    return (f"tan flash --ram supports only the M55 HE core for now; '{core_id}' is not "
            "it. The HP core's debug access port selection is not bench-proven through "
            "tan, and loading the HE recipe into the wrong core is not recoverable by a "
            "retry. Use the raw alp-sdk helper for the HP core.")


def check_core(core_id: str, base: int) -> None:
    """Refuse a slice that is not the HE core (`flash.ram-core-unsupported`), and a
    base that is the OTHER core's ITCM alias (`flash.ram-core-mismatch`): an image
    linked for the HP core's 0x50000000 aperture on the HE slice would be loaded into
    whichever core the probe happens to be attached to."""
    core = core_id.upper()
    if refusal := core_refusal(core_id):
        raise RamRunError(refusal, CODE_CORE_UNSUPPORTED)
    for other, alias in _ITCM_GLOBAL.items():
        if other != core and base == alias:
            raise RamRunError(
                f"the image is linked for {other}'s ITCM alias 0x{alias:X} but the slice is "
                f"{core}: it would run on whichever core the probe is attached to. Rebuild "
                "it for the HE core.",
                CODE_CORE_MISMATCH,
            )


def apertures_for(core_id: str, banks_kib: Sequence[tuple[str, float]]) -> Apertures | None:
    """The HE core's apertures from a SoC variant's `sram_banks_kb` (`(name, KiB)`):
    its own ITCM bank at the local `0x0` and the global `0x58000000` alias, its DTCM
    bank at the architectural local `0x20000000`, and `SRAM0` at `0x02000000`.
    `None` when the metadata names no ITCM/DTCM bank for the core -- the caller then
    REFUSES; a size is never guessed."""
    token = core_id.upper()
    itcm = dtcm = sram0 = None
    for name, kib in banks_kib:
        up = name.upper()
        size = int(kib * 1024)
        if token in up and "ITCM" in up and itcm is None:
            itcm = size
        elif token in up and "DTCM" in up and dtcm is None:
            dtcm = size
        elif up == "SRAM0" and sram0 is None:
            sram0 = size
    if itcm is None or dtcm is None or token not in _ITCM_GLOBAL:
        return None
    code = [(0x0, itcm), (_ITCM_GLOBAL[token], itcm)]
    data = [(0x20000000, dtcm)]
    tcm = (*code, *data)
    if sram0 is not None:
        code.append((SRAM0_BASE, sram0))
        data.append((SRAM0_BASE, sram0))
    return Apertures(tuple(code), tuple(data), tcm, core_proof.sizes(banks_kib))


def _within(address: int, length: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(base <= address and address + length <= base + size for base, size in spans)


def _plausible_base(base: int) -> bool:
    return base in (0x0, 0x50000000, 0x58000000) or SRAM0_BASE <= base < 0x03000000


def plan_ram_image(
    elf: ElfImage,
    binary: bytes,
    *,
    core_id: str | None = None,
    apertures: Apertures | None = None,
) -> RamImage:
    """Decide whether `binary` (the raw `zephyr.bin` beside `elf`) can be
    RAM-run and where. Refuses with [`CODE_NOT_RAM_LINKED`] when it is linked
    for MRAM or any base that is not an ITCM/SRAM target, and with
    [`CODE_FAILED`] when the pieces disagree."""
    loadable = [s for s in elf.segments if s.filesz]
    if not loadable:
        raise RamRunError("the ELF has no LOAD segment with file content")
    base = min(s.paddr for s in loadable)
    if base >= MRAM_BASE:
        raise RamRunError(
            f"the image is slot0/MRAM-linked (LOAD segment at 0x{base:X}); loading it "
            "re-enters the ALREADY-RESIDENT MRAM image, not the freshly built one. "
            "Rebuild with the Flow C ITCM retarget (aen-flowc-itcm.conf + "
            "aen-flowc-itcm.overlay) or flash it with Flow D.",
            CODE_NOT_RAM_LINKED,
        )
    if not _plausible_base(base):
        raise RamRunError(
            f"derived load base 0x{base:X} is not a Flow C target (expected 0x0, the ITCM "
            "global alias 0x50000000/0x58000000, or SRAM 0x02xxxxxx) -- a DTCM/data "
            "segment was picked, which would corrupt live RAM. Refusing to load.",
            CODE_NOT_RAM_LINKED,
        )
    if core_id is not None:
        check_core(core_id, base)
    if len(binary) < 8:
        raise RamRunError("zephyr.bin is too small to hold a vector table")
    if apertures is not None and not _within(base, len(binary), apertures.code):
        raise RamRunError(
            f"the {len(binary)} B image at 0x{base:X} does not fit any of the core's code "
            "apertures (" + ", ".join(f"0x{b:X}+0x{n:X}" for b, n in apertures.code) + "; sizes "
            "from the SoC metadata) -- loading it would run past the TCM into live memory.",
            CODE_NOT_RAM_LINKED,
        )
    span = max(s.paddr + s.filesz for s in loadable) - base
    if len(binary) < span:
        raise RamRunError(
            f"zephyr.bin is {len(binary)} B but the ELF's LOAD segments span {span} B from "
            f"0x{base:X} -- the binary and the ELF are from different builds."
        )
    sp, reset = struct.unpack_from("<II", binary, 0)
    entry = reset & ~1
    if entry != elf.entry & ~1:
        raise RamRunError(
            f"the vector table's reset handler (0x{reset:X}) and the ELF entry point "
            f"(0x{elf.entry:X}) disagree -- refusing to guess the PC."
        )
    if sp == 0 or sp >= MRAM_BASE:
        raise RamRunError(f"the vector table's initial SP 0x{sp:X} is not a RAM address.")
    console = None
    sym = elf.symbols.get(CONSOLE_SYMBOL)
    if sym is not None:
        addr, size = sym
        length = min(size or DEFAULT_CONSOLE_BYTES, MAX_CONSOLE_BYTES)
        if apertures is not None and not _within(addr, length, apertures.data):
            raise RamRunError(
                f"{CONSOLE_SYMBOL} (0x{addr:X}+0x{length:X}) is outside the core's DTCM/SRAM "
                "apertures (" + ", ".join(f"0x{b:X}+0x{n:X}" for b, n in apertures.data)
                + ") -- refusing to read an address the ELF should not have put there."
            )
        console = (addr, length)
    return RamImage(base, entry, sp, reset, len(binary), console, console_sized=not sym or sym[1] > 0)


# ── J-Link scripts ──────────────────────────────────────────────────────────


_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def ap_pin_lines(ap_addr: int) -> list[str]:
    """J-Link Commander lines that pin the attach to the AHB-AP at `ap_addr` (tan-cli#1566).

    On the Ensemble E8 (a CoreSight SoC-600 / DPv3 part) J-Link's own AP scan attaches to
    the FIRST M55 it finds: the HP's 0x00200000 when the resident image keeps the HP
    powered, the HE's 0x00300000 otherwise. Declaring the AP with its address and making
    it the AHB-AP to use removes that dependency. `CORESIGHT_SetIndexAHBAPToUse` alone is
    not enough on DPv3: with a user AP map J-Link skips detection and cannot read an AP
    whose address it was not given. Bench, E1M-AEN803 (labgrid e1m-aen-evk-01,
    2026-11-08): Addr=0x00300000 -> `AP[0]: Core found`, CPUID 0x411FD220; the control
    Addr=0x00200000 with the HP powered off -> `Could not find core`."""
    if not isinstance(ap_addr, int) or isinstance(ap_addr, bool) or not 0 <= ap_addr <= 0xFFFFFFFF:
        raise RamRunError(f"AP address {ap_addr!r} is not a 32-bit integer")
    return [
        f"exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x{ap_addr:08X}",
        "exec CORESIGHT_SetIndexAHBAPToUse = 0",
    ]


#: Sent before every `connect` of `tan flash --ram` and `tan probe` (tan-cli#1661). After a
#: failed connect J-Link then connects under reset once instead of twice; it still RESETS the
#: target (bench: one E1M-AEN803, J-Link V9.74). No effect ahead of `SelectEmuBySN`.
INHIBIT_CONNECT_RETRIES = "exec InhibitConnectRetries = 1"


def preamble(serial: str | None, speed: int, device: str, ap_addr: int | None = None) -> list[str]:
    """Everything up to and including `connect`, shared by every `--ram` and `tan probe`
    session. `serial` and `device` must be plain tokens and `speed` an int, or this refuses
    -- they are the only free-form values in any script. `INHIBIT_CONNECT_RETRIES` follows
    the probe selection; `ap_addr` (optional) then pins the attach to that AHB-AP
    (`ap_pin_lines`)."""
    if not isinstance(speed, int) or isinstance(speed, bool) or speed <= 0:
        raise RamRunError(f"J-Link speed {speed!r} is not a positive integer")
    for label, value in (("serial", serial), ("device", device)):
        if value is not None and not _SAFE_TOKEN.match(value):
            raise RamRunError(f"the J-Link {label} {value!r} is not a plain token")
    lines = [f"SelectEmuBySN {serial}"] if serial else []
    pin = ap_pin_lines(ap_addr) if ap_addr is not None else []
    return [*lines, "si SWD", f"speed {speed}", f"device {device}", INHIBIT_CONNECT_RETRIES,
            *pin, "connect"]


#: Arm v8-M NVIC_ICER0 and NVIC_ICPR0: 16 words each disable and unpend every interrupt.
_NVIC_CLEAR_BASES = (0xE000E180, 0xE000E280)
#: Core state a reset used to clear, in this order: SYST_CSR = 0 (SysTick off, so it cannot
#: pend again), ICSR = PENDSVCLR | PENDSTCLR (the NVIC words do not reach these two), and
#: MPU_CTRL = 0 (the old regions would judge the new image).
_CORE_CLEAR_LINES = ("w4 0xE000E010 0x0", "w4 0xE000ED04 0x0A000000", "w4 0xE000ED94 0x0")
#: Thumb bit set, flags and IT state clear. Sent after `setpc`, as in the bench run; `setpc`
#: did not change XPSR there, so the order is not critical. It does NOT end an active
#: exception (alp-sdk#2422), so the IPSR check stays.
XPSR_LINE = "WReg XPSR 0x01000000"
#: The debug status of the core, read directly before and directly after `go`.
DHCSR_LINE = "mem32 0xE000EDF0, 0x1"
#: Reads of the running core at the end of the console session, without a halt or a write
#: (tan-cli#1721): ICSR, CFSR with HFSR, and ICSR again. `tan.core.ram_fault` judges them. They
#: come after the console text, so a read that fails cannot cost the text.
FAULT_GAP_MS = 100
FAULT_LINES = ("mem32 0xE000ED04, 0x1", "mem32 0xE000ED28, 0x2", f"Sleep {FAULT_GAP_MS}",
               "mem32 0xE000ED04, 0x1")


def takeover_lines(image: RamImage) -> list[str]:
    """What replaces a reset (tan-cli#1610): the previous firmware's stack limits are cleared,
    or the new image faults on its first push, its interrupts are disabled and unpended, and
    SysTick and the MPU are off. Secure registers only: tan loads Secure images. Peripherals
    are NOT touched. `ram_load_check.takeover_problem` requires an answer to every line.
    PRIMASK is left as it was (often 1): Zephyr clears it when it switches to main. The caches come
    last (`ram_cache`, tan-cli#1698); `ram_cache.run_lines` stands between them and `loadbin`."""
    return [
        "WReg MSPLIM_S 0x00000000", "WReg PSPLIM_S 0x00000000", "RReg MSPLIM_S", "RReg PSPLIM_S",
        "WReg CONTROL_S 0x00000000", f"WReg MSP_S 0x{image.initial_sp:08X}",
        *(f"w4 0x{base + 4 * i:08X} 0xFFFFFFFF" for base in _NVIC_CLEAR_BASES for i in range(16)),
        *_CORE_CLEAR_LINES,
        *(ram_cache.RESET_LINES if image.reset_caches else ()),
    ]


#: SEGGER's default is 1: "restarts/resumes target execution on close (equivalent to `go`)".
KEEP_HALTED, LET_RUN = "exec SetRestartOnClose = 0", "exec SetRestartOnClose = 1"


def halt_script(pre: Sequence[str]) -> str:
    """Halt the core, read the proof and leave the core halted (tan-cli#1743); writes nothing.
    `KEEP_HALTED` is behind the halt: J-Link V10.16 stops at a failed `halt`, so the core then runs
    on. The size of the DTCM is read last (tan-cli#1756): a core that does not answer this read ends
    the script there, with everything else done."""
    return "\n".join([*pre, "halt", DHCSR_LINE, KEEP_HALTED, core_proof.READ_LINE, "exit"]) + "\n"


def release_script(pre: Sequence[str]) -> str:
    """Let a core that `halt_script` left halted run again, without a reset."""
    return "\n".join([*pre, "go", DHCSR_LINE, "exit"]) + "\n"


def load_script(
    pre: Sequence[str],
    binary_path: str,
    image: RamImage,
    after_go: Sequence[str] = (),
    hold_ms: int = 0,
) -> str:
    # Every address below is an `int` rendered with `0x%X`, never a string; the
    # caller passes only a path it staged itself (and already validated).
    """`connect; halt; <DHCSR>; Regs; <takeover_lines>; loadbin ..., noreset; mem32; setpc; <XPSR>;
    Regs; <DHCSR>; go; <DHCSR>`. The first DHCSR proves the halt before the first write
    (`ram_load_check.halt_problem`), the last three reads prove the start (`tan.core.ram_start`).
    Nothing here resets the target: on the E8's M55-HE AIRCR.SYSRESETREQ does not reset the
    core, so `loadbin`'s implicit reset fell back to the reset pin and lost the HE access
    port (bench 2026-12-18, tan-cli#1610). `Regs` gives the IPSR and `mem32` the vector table
    that `ram_load_check.load_problem` checks. With `image.reset_caches` the core first runs
    a routine that empties the caches, and the CCR is read after the halt, before `loadbin` and before
    `go` (`ram_cache`). The lines of `image.watchdog` stand behind
    the first DHCSR, before `takeover_lines` and after `loadbin` (tan-cli#1754). J-Link lets the core run
    when the script stops at one of the watchdog's gates, so the old program must be unchanged there except
    for its watchdog. `KEEP_HALTED` stands directly before the first change: from there on, a script that
    stops, also at a gate of `ram_cache`, leaves the core halted, because the old program can no longer go
    on (tan-cli#1750; not measured for this session). `LET_RUN` sets SEGGER's default again directly
    before `go`, behind the last read that can stop the script, so that J-Link closes a session with a
    running image as before. `image.clears` comes after the load and before `setpc`. No MRAM address appears anywhere.
    `after_go` are extra read-only lines run in the same session once the image is going
    (`tan.core.ram_watch`).

    `hold_ms > 0` (experimental hold mode, `TAN_FLASH_RAM_HOLD=1`, tan-cli#1372) keeps the
    session open for that long after `go` with a plain `Sleep <ms>`: no halt, no register
    or DEMCR/DWT write follows `go` (a halt after go+Sleep leaves the core incoherent,
    alp-sdk#2076)."""
    if any(c in path for path in (binary_path, *(p for p, _, _ in image.clears)) for c in "\r\n\0"):
        raise RamRunError("the image path carries a control character")
    clear = [line for path, address, size in image.clears
             for line in (f"loadbin {path} 0x{address:X}, noreset", *mem8_lines(address, size))]
    ccr, dog = [ram_cache.CCR_LINE] if image.reset_caches else [], image.watchdog
    empty = ram_cache.run_lines(image.cache_folder) if image.reset_caches else ()
    stop, gates, after = (dog.first_lines, dog.gate_lines, dog.ram_after_lines) if dog else ((),) * 3
    return "\n".join(
        [*pre, "halt", DHCSR_LINE, *stop, "Regs", *ccr, *gates, KEEP_HALTED,
         *takeover_lines(image), *empty, *ccr,
         f"loadbin {binary_path} 0x{image.base:X}, noreset",
         f"mem32 0x{image.base:X}, 0x2", *after, *clear, f"setpc 0x{image.entry:X}", XPSR_LINE, "Regs", *ccr,
         DHCSR_LINE, LET_RUN, "go", DHCSR_LINE, *after_go,
         *([f"Sleep {int(hold_ms)}"] if hold_ms > 0 else []), "exit"]
    ) + "\n"


def mem8_lines(address: int, size: int) -> list[str]:
    out, off = [], 0
    while off < size:
        chunk = min(MEM8_CHUNK, size - off)
        out.append(f"mem8 0x{address + off:X}, 0x{chunk:X}")
        off += chunk
    return out


def read_script(pre: Sequence[str], address: int, size: int) -> str:
    return "\n".join([*pre, *mem8_lines(address, size), *FAULT_LINES, "exit"]) + "\n"


#: Bytes only: a `mem32` line has groups of eight digits.
_DUMP_LINE = re.compile(r"^([0-9A-Fa-f]+) = ((?:[0-9A-Fa-f]{2}(?:\s+|$))+)$")


def parse_dump(transcript: str) -> dict[int, bytes]:
    """Every `ADDR = xx xx ...` line of a `mem8` transcript, concatenated per
    contiguous run, keyed by the address of the run's first byte."""
    runs: dict[int, bytearray] = {}
    cursor: tuple[int, int] | None = None  # (run start, next address)
    for raw in transcript.splitlines():
        match = _DUMP_LINE.match(raw.strip())
        if not match:
            continue
        addr = int(match.group(1), 16)
        data = bytes(int(b, 16) for b in match.group(2).split())
        if cursor is not None and cursor[1] == addr:
            runs[cursor[0]].extend(data)
            cursor = (cursor[0], addr + len(data))
        else:
            runs[addr] = bytearray(data)
            cursor = (addr, addr + len(data))
    return {k: bytes(v) for k, v in runs.items()}


def read_back(transcript: str, address: int, size: int) -> bytes:
    """The `size` bytes at `address` out of a `mem8` transcript, or raise
    `RamRunError` when any part is missing (J-Link can drop one chunk's dump
    silently, alp-sdk#2313)."""
    buf = bytearray(size)
    have = bytearray(size)
    for start, data in parse_dump(transcript).items():
        lo = max(start, address)
        hi = min(start + len(data), address + size)
        if lo < hi:
            buf[lo - address : hi - address] = data[lo - start : hi - start]
            have[lo - address : hi - address] = b"\x01" * (hi - lo)
    if not all(have):
        missing = have.index(0)
        raise RamRunError(
            f"the RAM console read is incomplete: no dump for 0x{address + missing:X} "
            f"(of {size} bytes at 0x{address:X})"
        )
    return bytes(buf)


def decode_console(data: bytes) -> str:
    """The script's awk: stop after more than four consecutive NULs, skip a NUL
    run, newline for CR/LF, printable ASCII kept, everything else dropped."""
    out: list[str] = []
    nul = 0
    for b in data:
        if b == 0:
            nul += 1
            if nul > 4:
                break
            continue
        nul = 0
        if b in (10, 13):
            out.append("\n")
        elif 32 <= b < 127:
            out.append(chr(b))
    return "".join(out)


# ── transcript checks ───────────────────────────────────────────────────────


def _window(transcript: str, echo: str) -> str | None:
    """What J-Link printed between the echo of `echo` and the next prompt, or
    `None` when the command was never echoed (a stub, or a quiet build)."""
    lines = transcript.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == f"J-Link>{echo}":
            out = []
            for follow in lines[i + 1 :]:
                if follow.startswith("J-Link>"):
                    break
                out.append(follow)
            return "\n".join(out)
    return None


#: J-Link's line for a `loadbin` whose write failed.
WRITE_FAILED = "Writing target memory failed"


#: The debug access ports of the two M55s on the Ensemble E8, from the bench: HE AP
#: 0x00300000, HP AP 0x00200000 (alp-sdk scripts/bench/aen/openocd-ram-run.sh:16-17;
#: changelog.d/2037-openocd-m55he-bench-core-selection.md:4 "0x00200000 is the M55-HP,
#: not the HE, and 0x00300000 is the HE"; changelog.d/2025.md:31 `AP[3] (APAddr
#: 0x00300000)` is the AHB-AP carrying the M55 debug).
HE_AP_ADDR = 0x00300000
HP_AP_ADDR = 0x00200000
E8_SILICON = "alif:ensemble:e8"
#: The access port of each core, for every part where a real module proved it (tan-cli#1566): the one
#: place that gives a part its pin (`probe_plan.ap_pin`), and with it `tan flash --ram` (tan-cli#1753).
#: Three texts name the E8 as the only such part. Change them with this table: `mram_link.py`,
#: `flow_d_messages.py` (old data changed) and `probe_regs.py`.
PROVEN_PORTS = {E8_SILICON: {"m55_he": HE_AP_ADDR, "m55_hp": HP_AP_ADDR}}


def ap_verdict(attached: dict | None) -> str:
    """`he` / `hp` from the Core-found AP's address; `multiple` / `unidentified` otherwise."""
    if not attached:
        return "unidentified"
    if "multiple" in attached:
        # More than one Core-found AP. If ANY of them is the HP's, that is HP evidence
        # (non-overridable); otherwise it is merely unplaceable.
        for addr in attached["multiple"]:
            try:
                if addr is not None and int(addr, 16) == HP_AP_ADDR:
                    return "hp"
            except ValueError:
                continue
        return "multiple"
    try:
        addr = int(attached["apAddr"], 16)
    except (TypeError, ValueError):
        return "unidentified"
    return {HE_AP_ADDR: "he", HP_AP_ADDR: "hp"}.get(addr, "unidentified")


# ── which core did the attach land on? (tan-cli#1354, tan-cli#1749) ─────────
#
# Only the access port tells the two M55s apart: the AP that reports `AP[n]: Core found` has the
# APAddr 0x00300000 for the HE and 0x00200000 for the HP. The CPUID, the type of the port and
# J-Link's "Found Cortex-M55 r1p0" are the same for both.
#
# tan's core checks read nothing in 0x50000000 to 0x5FFFFFFF, live or halted:
# * A live read of the HE window 0x58000000 fails when the core restarts during it, and the access
#   port stays stuck. The next connection failed 38 of 38 times (J-Link V9.74 and V10.16), and
#   J-Link then reset the whole chip; without such a read 0 of 320 (E1M-AEN803, 2026-12-24).
#   Behind a proven halt 0 of 223 failed. `load_script` reads two words there in that state, for an
#   image that is linked at 0x58000000.
# * A read of the HP window 0x50000000 from the HE left the core unhaltable until a pin reset
#   (bench round 8, 2026-10-07).

HE_ALIAS = _ITCM_GLOBAL["M55_HE"]
#: The CPUID of the Ensemble M55s, the HE and the HP (bench, tan-cli#1566).
M55_CPUID = 0x411FD220

#: Halt/reset trouble J-Link reports in a load transcript. The Flow D reset markers plus
#: the ones a RAM-run's halt-then-loadbin hits first: a core that would not halt, a core
#: J-Link could not find, and the SYSRESETREQ-confused fallback (bench round 8).
RAM_RUN_TROUBLE_MARKERS = (
    "CPU could not be halted",
    "Could not find core",
    "SYSRESETREQ has confused core",
    "Failed to halt CPU",
    "CPU is not halted",
    "Reset: Failed",
    "CPU may have not been reset",
)


def trouble_markers(transcript: str) -> tuple[str, ...]:
    """Every halt/reset-trouble marker present in `transcript`, in marker order."""
    return tuple(m for m in RAM_RUN_TROUBLE_MARKERS if m in transcript)


def core_check_script(pre: Sequence[str]) -> str:
    """The identification session: `connect` alone. Its banner is the evidence, so nothing is
    halted, read or written."""
    return "\n".join([*pre, "exit"]) + "\n"


#: Verdicts `--assume-he` may override: the evidence is MISSING, not contrary. `hp`, and another
#: core behind the HE's access port (`conflict`), are never overridable.
OVERRIDABLE_VERDICTS = frozenset({"unidentified", "unreadable"})


def _he_problem(attached: dict, transcript: str) -> tuple[str, str] | None:
    """What the banner of a session with the pinned HE port (`ap_pin_lines`, the E8 only) lacks:
    `(verdict, words)`. Another CPUID counts first: `--assume-he` must not pass it when something
    is missing too. The echo of the pin is only what tan sent, not what J-Link used."""
    cpuid = attached["cpuid"]
    if cpuid is not None and int(cpuid, 16) != M55_CPUID:
        return "conflict", (f"the core that J-Link found reports CPUID {cpuid} and not "
                            f"0x{M55_CPUID:08X}")
    missing = [words for words, there in (
        ("the chip ID (SW-DP)", parse_dp_read(transcript)),
        ("that it used the access port that tan gave it", attached.get("apAddrSource") == "pinned"),
        ("the CPUID", cpuid)) if not there]
    return ("unidentified", f"J-Link did not report {' and '.join(missing)}") if missing else None


def core_check(transcript: str, pinned: bool) -> tuple[str, dict]:
    """`(verdict, evidence)` from the banner of a session that attached; `evidence` is the
    envelope's `ram.coreCheck` body. The access port decides: `he`, `hp`, or `unidentified` for
    none, another one or several. With a `pinned` HE port the rest of the banner must fit too
    (`_he_problem`). When J-Link was started more than once, for example by a wrapper, the banner
    can be from a start that failed, so it names no core. The caller compares the SW-DP ID. The ITCM
    fields are always empty: tan reads no ITCM since tan-cli#1749."""
    attached = attached_core(transcript)
    ap = ap_verdict(attached)
    problem = _he_problem(attached, transcript) if attached and ap != "hp" and pinned else None
    starts = read(transcript).starts
    if problem is None and starts > 1:
        problem = "unidentified", (f"J-Link was started {starts} times in this session, so its "
                                   "output can be from a start that failed")
    verdict = ap if ap == "hp" else problem[0] if problem else ap if ap == "he" else "unidentified"
    return verdict, {
        "ap": attached,
        "apVerdict": ap,
        "itcmWords": {"local0x00000000": None, f"he0x{HE_ALIAS:08X}": None},
        "itcmVerdict": "not-checked",
        **({"problem": problem[1]} if problem else {}),
    }
