# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1313: `tan flash --ram` -- AEN Flow C (J-Link ITCM RAM-run + RAM console).

No hardware: `jlink_runner.spawn` is a stub J-Link, and the ELF is a tiny fixture built
here with `struct`."""
from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_ram, jlink_runner
from tan.commands.jlink_process import Spawned
from tan.core import jlink_output, ram_load_check, ram_run, ram_start
from tan.core.jlink_probe import JLinkProbe
from tests.core.ram_cache_transcripts import GEOMETRY, with_caches
from tests.core.ram_fault_answers import THREAD, answers
from tests.core.ram_start_transcripts import with_checks, with_halt

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CONSOLE_ADDR = 0x20001000
SERIAL = "000999000001"
DONE = "Script processing completed.\n"

#: What `tan flash --ram` journals for a clean load, as `J-Link>` prints it with a
#: command script: every command echoed, `loadbin` answering O.K., the memory-map banner
#: after `go`.
#: The register dump `halt` and `Regs` print, from the 2026-12-18 bench log of a load over a
#: running blink (JLinkExe V9.74, E1M-AEN803 M55-HE), FP registers left out.
HALT_DUMP = """PC = 00011A56, CycleCnt = 112A957A
R0 = 20002E90, R1 = 00000000, R2 = 00000000, R3 = 00000000
R4 = 00000001, R5 = 00016575, R6 = 20002E90, R7 = 00000000
R8 = 00000000, R9 = 00000008, R10= 00000000, R11= 00000000
R12= AAAAAAAA
SP(R13)= 20009EA0, MSP= 20009D88, PSP= 20009EA0, R14(LR) = 00016585
XPSR = 41000000: APSR = nZcvq, EPSR = 01000000, IPSR = 000 (NoException)
CFBP = 02000001, CONTROL = 02, FAULTMASK = 00, BASEPRI = 00, PRIMASK = 01
MSPLIM = 20009588
PSPLIM = 20009D88

Security extension regs:
MSP_S = 20009D88, MSP_NS = FFFFFFFC
MSPLIM_S = 20009588, MSPLIM_NS = 00000000
PSP_S = 20009EA0, PSP_NS = FFFFFFFC
PSPLIM_S = 20009D88, PSPLIM_NS = 00000000
CONTROL_S  = 02, FAULTMASK_S  = 00, BASEPRI_S  = 00, PRIMASK_S  = 01
CONTROL_NS = 00, FAULTMASK_NS = 00, BASEPRI_NS = 00, PRIMASK_NS = 00

"""
NVIC_WORDS = [base + 4 * i for base in (0xE000E180, 0xE000E280) for i in range(16)]
#: The answers to the writes below are those of the bench log extra-20261218T200836Z (same
#: board), with the stack pointer of the image as a parameter.
_STACK = "J-Link>WReg CONTROL_S 0x00000000\nCONTROL_S = 00000000\nJ-Link>WReg MSP_S 0x{0}\nMSP_S = {0}\n"
_CORE = (
    "J-Link>w4 0xE000E010 0x0\nWriting 00000000 -> E000E010\n"
    "J-Link>w4 0xE000ED04 0x0A000000\nWriting 0A000000 -> E000ED04\n"
    "J-Link>w4 0xE000ED94 0x0\nWriting 00000000 -> E000ED94\n"
)
_XPSR = "J-Link>WReg XPSR 0x01000000\nXPSR = 01000000\n"
#: The answers are the bench logs', with this file's fixture image in place of blink.
CLEAN_LOAD = (
    "Found Cortex-M55 r1p0, Little endian.\n"
    f"J-Link>halt\n{HALT_DUMP}J-Link>Regs\n{HALT_DUMP}"
    "J-Link>WReg MSPLIM_S 0x00000000\nMSPLIM_S = 00000000\n"
    "J-Link>WReg PSPLIM_S 0x00000000\nPSPLIM_S = 00000000\n"
    "J-Link>RReg MSPLIM_S\nMSPLIM_S = 0x00000000\n"
    "J-Link>RReg PSPLIM_S\nPSPLIM_S = 0x00000000\n"
    + _STACK.format("20003000")
    + "".join(f"J-Link>w4 0x{a:08X} 0xFFFFFFFF\nWriting FFFFFFFF -> {a:08X}\n" for a in NVIC_WORDS)
    + _CORE
    + "J-Link>loadbin /tmp/tan-ram-x/image.bin 0x0, noreset\n"
    "'loadbin': Skipping reset & halt of MCU before download.\nDownloading file...\nO.K.\n"
    "J-Link>mem32 0x0, 0x2\n00000000 = 20003000 00000101 \n"
    "J-Link>setpc 0x100\n" + _XPSR
    + "J-Link>go\nMemory map 'after startup completion point' is active\n"
    "J-Link>exit\n\nScript processing completed.\n"
)
ITCM_WORDS = (0x20003000, 0x00000101, 0x00000105, 0x00000109)
OTHER_WORDS = (0xDEADBEEF, 0x0, 0x0, 0x0)


def _connect_banner(ap_addr="0x00300000", ap=3):
    """The `connect` banner the real transcript carries (bench round 7b)."""
    return (
        "Found SW-DP with ID 0x4C013477\nDPv3 detected\n"
        f"AP[0]: AHB-AP (IDR: 0x84770001, ADDR: 0x00000000)\n"
        f"AP[{ap}] (APAddr {ap_addr}): AHB-AP (IDR: 0x34770008)\n"
        f"AP[{ap}]: Core found\n"
        "CPUID register: 0x411FD220\n"
        "Found Cortex-M55 r1p0, Little endian.\n"
        + GEOMETRY
    )


def _mem32(addr, words):
    return f"{addr:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"


def core_check_out(*, ap_addr="0x00300000", local=ITCM_WORDS, he=ITCM_WORDS):
    """A `mem32` core-check session: the banner, then the two dumps (a `None` window
    prints `Could not read memory.` and no dump line). The HP window is never read."""
    out = _connect_banner(ap_addr)
    for addr, words in ((0x0, local), (0x58000000, he)):
        out += _mem32(addr, words) if words is not None else "Could not read memory.\n"
    return out + "Script processing completed.\n"


#: A clean load transcript carries the same `connect` banner (AP, CPUID) the check does. The
#: answers to the start checks (`ram_start_transcripts`) and those to the cache lines
#: (`ram_cache_transcripts`, tan-cli#1698) are synthetic.
CLEAN_LOAD = with_caches(with_checks(
    _connect_banner() + CLEAN_LOAD.replace("Found Cortex-M55 r1p0, Little endian.\n", "", 1), 0x100))



def recorded_session(version, scenario):
    """A recording from `si SWD` on: `FakeJlink` names the probe itself."""
    path = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts" / version
    _probe, first, rest = (path / f"{scenario}.txt").read_text(encoding="utf-8").partition(
        "J-Link>si SWD\n")
    assert first
    return first + rest


#: The halt check and the session that lets the core run again (tan-cli#1743), recorded.
HALT_OUT = recorded_session("V10.16", "halt-check")
RELEASE_OUT = recorded_session("V10.16", "halt-release")

#: E8 HE apertures as the SoC metadata gives them (SRAM4_M55_HE_ITCM / SRAM5_M55_HE_DTCM
#: 256 KiB, SRAM0 4096 KiB).
E8_BANKS = [
    ("SRAM0", 4096.0), ("SRAM1", 4096.0), ("SRAM2_M55_HP_ITCM", 256.0),
    ("SRAM3_M55_HP_DTCM", 1024.0), ("SRAM4_M55_HE_ITCM", 256.0), ("SRAM5_M55_HE_DTCM", 256.0),
]


def make_elf(*, base=0x0, entry=0x101, filesz=64, symbols=None, extra_segments=()):
    """A little-endian ELF32 with LOAD segment(s) and a symbol table."""
    symbols = symbols or {}
    strtab = b"\0"
    syms = [struct.pack("<IIIBBH", 0, 0, 0, 0, 0, 0)]
    for name, (addr, size) in symbols.items():
        syms.append(struct.pack("<IIIBBH", len(strtab), addr, size, 0x11, 0, 1))
        strtab += name.encode() + b"\0"
    symtab = b"".join(syms)
    segments = [(base, filesz), *extra_segments]
    phoff = 52
    sym_off = phoff + 32 * len(segments)
    str_off = sym_off + len(symtab)
    shoff = str_off + len(strtab)
    ehdr = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9) + struct.pack(
        "<HHIIIIIHHHHHH", 2, 40, 1, entry, phoff, shoff, 0, 52, 32, len(segments), 40, 3, 0
    )
    phdrs = b"".join(struct.pack("<IIIIIIII", 1, 0, p, p, n, n, 5, 4) for p, n in segments)
    shdrs = (
        struct.pack("<IIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        + struct.pack("<IIIIIIIIII", 0, 2, 0, 0, sym_off, len(symtab), 2, 0, 4, 16)
        + struct.pack("<IIIIIIIIII", 0, 3, 0, 0, str_off, len(strtab), 0, 0, 1, 0)
    )
    return ehdr + phdrs + symtab + strtab + shdrs


def make_bin(size=64, sp=0x20003000, reset=0x101):
    return struct.pack("<II", sp, reset) + bytes(size - 8)


class FakeJlink:
    """A stub J-Link: answers ShowEmuList, the DPIDR preflight, the load session and
    the `mem8` read. Records every script it was handed, in order; the probe checks
    (`ShowEmuList`) apart, in `listings`. Every other answer names the probe (`S/N:`)."""

    def __init__(self, monkeypatch, *, console=b"hello\r\nRESULT PASS\n", dpidr="0x4C013477",
                 load_out=None, emulators=(SERIAL,), read_rc=0, check_out=None, core=THREAD):
        self.core = core  # what the console session reads behind the text (`ram_fault_answers`)
        self.scripts: list[str] = []
        self.listings: list[str] = []
        self.order: list[str] = []  # the kinds of every session, listings included
        self.exes: list[object] = []
        self.console, self.dpidr = console, dpidr
        self.load_out = load_out if load_out is not None else CLEAN_LOAD
        self.emulators, self.read_rc = list(emulators), read_rc
        self.check_out = check_out if check_out is not None else core_check_out()
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(flash_cmd, "_spawn_jlink", lambda *_a, **_k: pytest.fail("old path"))

    def kind(self, script):
        if "ShowEmuList" in script:
            return "list"
        if "loadbin" in script:
            return "load"
        if "mem8" in script:  # it has `mem32` lines too (tan-cli#1721)
            return "read"
        if "SetRestartOnClose" in script:  # tan-cli#1743
            return "halt"
        if "\ngo\n" in script:
            return "release"
        if "mem32" in script:
            return "check"
        return "preflight"

    def _record(self, argv, script, exe):
        (self.listings if self.kind(script) == "list" else self.scripts).append(script)
        self.order.append(self.kind(script))
        self.exes.append(exe)

    def _spawn(self, argv, script, timeout, exe, **kw):
        self._record(argv, script, exe)
        kind = self.kind(script)
        if kind == "list":
            out = "\n".join(
                f"J-Link[{i}]: Connection: USB, Serial number: {sn}, ProductName: J-Link"
                for i, sn in enumerate(self.emulators)
            )
            return Spawned(stdout=out, returncode=0)
        probe = f"S/N: {self.emulators[0].lstrip('0')}\n"
        if kind == "preflight":
            return Spawned(
                stdout=f"{probe}Read DP register 0 = {self.dpidr}\n{DONE}", returncode=0)
        if kind == "check":
            return Spawned(stdout=probe + self.check_out, returncode=0)
        if kind == "halt":
            return Spawned(stdout=probe + HALT_OUT, returncode=0)
        if kind == "release":
            return Spawned(stdout=probe + RELEASE_OUT, returncode=0)
        if kind == "read":
            full = bytes(self.console) + bytes(0x40 - len(self.console))
            lines = [
                f"{CONSOLE_ADDR + i:08X} = " + " ".join(f"{b:02X}" for b in full[i : i + 16])
                for i in range(0, 0x40, 16)
            ]
            text = probe + "\n".join([*lines, ""])
            if self.core is None:  # the text was read, the core behind it does not answer
                return Spawned(stdout=text + answers(None) + ("" if self.read_rc else DONE),
                               returncode=self.read_rc)
            return Spawned(stdout=text + ("" if self.read_rc else answers(self.core)) + DONE,
                           returncode=self.read_rc)
        return Spawned(stdout=probe + self.load_out, returncode=0)


_REAL_LOAD_APERTURES = flash_ram._load_apertures


def _manifest(args="{jlink_flash_device: PART}", extra_slices=""):
    return (
        "schema_version: 1\nhw_info: {sku: S}\nslices:\n"
        f"- {{core_id: m55_he, os: zephyr, output_artefact: zephyr.elf, status: ok,\n"
        f"   flash_method: zephyr_west_flash, flash_args: {args}}}\n{extra_slices}"
        "helper_mcus: []\nboot_order: []\n"
    )


def _setup(tmp_path, monkeypatch, *, elf=None, binary=None, manifest=None, artefact="zephyr"):
    build = tmp_path / "build"
    build.mkdir(exist_ok=True)
    (build / f"{artefact}.elf").write_bytes(
        elf if elf is not None else make_elf(symbols={"ram_console_buf": (CONSOLE_ADDR, 0x40)})
    )
    (build / f"{artefact}.bin").write_bytes(binary if binary is not None else make_bin())
    (tmp_path / "sdk" / "scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "sdk" / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    (build / "system-manifest.yaml").write_text(
        (manifest or _manifest()).replace("zephyr.elf", f"{artefact}.elf"),
        encoding="utf-8", newline="",
    )
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    stub = tools / "JLinkExe"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    os.chmod(stub, 0o755)
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.delenv("TAN_JLINK", raising=False)
    monkeypatch.delenv("ALP_FLASH_REQUIRE_DPIDR", raising=False)
    monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)
    monkeypatch.setattr(flash_cmd.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        flash_ram, "_load_apertures",
        lambda _ctx, core, _silicon_out=None: ram_run.apertures_for(core, E8_BANKS),
    )
    return str(stub)


def _run(tmp_path, **kw):
    kw.setdefault("confirm_flag", True)  # --ram is confirm-gated (bench round 7)
    kw.setdefault("ram", True)
    kw.setdefault("ram_console", False)
    kw.setdefault("ram_wait", 0.0)
    kw.setdefault("core", "m55_he")
    return flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None,
        helper=None, dry_run=kw.pop("dry_run", False), skip_missing_tools=False, capture=True,
        cwd=str(tmp_path), **kw,
    )


def _codes(issues):
    return [i.code for i in issues]


# ── the pure logic ──────────────────────────────────────────────────────────


def test_the_elf_reader_finds_segments_and_the_console_symbol():
    elf = ram_run.parse_elf(make_elf(base=0x58000000, symbols={"ram_console_buf": (0x20000100, 0x800)}))
    assert [(s.paddr, s.filesz) for s in elf.segments] == [(0x58000000, 64)]
    assert elf.symbols["ram_console_buf"] == (0x20000100, 0x800)
    for bad in (b"", b"not an elf", make_elf()[:30], b"\x7fELF\x02\x01\x01" + bytes(60)):
        with pytest.raises(ram_run.RamRunError):
            ram_run.parse_elf(bad)


def test_the_load_base_is_the_lowest_nonzero_filesz_segment_not_the_first():
    """A zero-FileSiz .bss LOAD in DTCM listed first must not become the load base."""
    elf = ram_run.parse_elf(make_elf(base=0x0, filesz=64, extra_segments=((0x20000228, 0),)))
    elf = ram_run.ElfImage(
        elf.entry, (ram_run.Segment(0x20000228, 0x20000228, 0, 0x100), *elf.segments), elf.symbols
    )
    image = ram_run.plan_ram_image(elf, make_bin())
    assert image.base == 0x0 and image.entry == 0x100 and image.initial_sp == 0x20003000


@pytest.mark.parametrize("base", [0x80010000, 0x80000000, 0x20000000, 0x40000000])
def test_an_mram_or_implausibly_linked_image_is_refused(base):
    elf = ram_run.parse_elf(make_elf(base=base, entry=base | 1))
    with pytest.raises(ram_run.RamRunError) as raised:
        ram_run.plan_ram_image(elf, make_bin(reset=(base | 1)))
    assert raised.value.code == ram_run.CODE_NOT_RAM_LINKED


@pytest.mark.parametrize("base", [0x0, 0x50000000, 0x58000000, 0x02000000])
def test_itcm_and_sram_bases_are_accepted(base):
    elf = ram_run.parse_elf(make_elf(base=base, entry=base | 1))
    assert ram_run.plan_ram_image(elf, make_bin(reset=base | 1)).base == base


def test_a_vector_table_that_disagrees_with_the_elf_is_refused():
    elf = ram_run.parse_elf(make_elf(entry=0x101))
    with pytest.raises(ram_run.RamRunError, match="disagree"):
        ram_run.plan_ram_image(elf, make_bin(reset=0x201))
    with pytest.raises(ram_run.RamRunError, match="not a RAM address"):
        ram_run.plan_ram_image(elf, make_bin(sp=0x80000000))
    with pytest.raises(ram_run.RamRunError, match="different builds"):
        ram_run.plan_ram_image(elf, make_bin(size=32))


def test_the_scripts_are_the_proven_recipe_and_hold_no_mram_address():
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())
    pre = ram_run.preamble(SERIAL, 4000, "Cortex-M55")
    load = ram_run.load_script(pre, "/t/image.bin", image).splitlines()
    assert load == [
        f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000", "device Cortex-M55",
        "exec InhibitConnectRetries = 1", "connect", "halt", "mem32 0xE000EDF0, 0x1", "Regs",
        "WReg MSPLIM_S 0x00000000", "WReg PSPLIM_S 0x00000000", "RReg MSPLIM_S", "RReg PSPLIM_S",
        "WReg CONTROL_S 0x00000000", "WReg MSP_S 0x20003000",
        *(f"w4 0x{a:08X} 0xFFFFFFFF" for a in NVIC_WORDS),
        "w4 0xE000E010 0x0", "w4 0xE000ED04 0x0A000000", "w4 0xE000ED94 0x0",
        "loadbin /t/image.bin 0x0, noreset", "mem32 0x0, 0x2", "setpc 0x100",
        "WReg XPSR 0x01000000", "Regs", "mem32 0xE000EDF0, 0x1", "go", "mem32 0xE000EDF0, 0x1",
        "exit",
    ]
    read = ram_run.read_script(pre, 0x20001000, 0x10000 + 8).splitlines()
    assert read[-1] == "exit"
    assert "mem8 0x20001000, 0x10000" in read and "mem8 0x20011000, 0x8" in read
    assert not any(w.startswith("0x8") and len(w) == 10 for line in load for w in line.split())


def test_the_console_decoder_matches_the_scripts_awk():
    assert ram_run.decode_console(b"ab\r\ncd\x00\x00\x00\x00\x00tail") == "ab\n\ncd"
    assert ram_run.decode_console(b"x\x01\x7fy\x00\x00z") == "xyz"  # <= 4 NULs are skipped


def test_an_incomplete_mem8_dump_is_an_error_not_silence():
    with pytest.raises(ram_run.RamRunError, match="incomplete"):
        ram_run.read_back("20001000 = 41 42\nScript processing completed.", 0x20001000, 8)


def test_the_script_builders_refuse_free_form_values():
    for serial in ("1\nerase", "a b", "x;y"):
        with pytest.raises(ram_run.RamRunError):
            ram_run.preamble(serial, 4000, "Cortex-M55")
    with pytest.raises(ram_run.RamRunError):
        ram_run.preamble(None, 4000, "Cortex-M55\nerase")
    with pytest.raises(ram_run.RamRunError):
        ram_run.preamble(None, "4000\nerase", "Cortex-M55")  # type: ignore[arg-type]
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())
    with pytest.raises(ram_run.RamRunError):
        ram_run.load_script(["connect"], "/t/x.bin\nerase", image)


# ── the command ─────────────────────────────────────────────────────────────


def test_a_ram_run_loads_runs_and_reports_the_console(tmp_path, monkeypatch):
    stub = _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, lines, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    entry = data["entries"][0]
    assert entry["method"] == "ram_run" and entry["status"] == "ok"
    console = entry["ramConsole"]
    assert console["selected"] == "ram" and console["symbol"] == "ram_console_buf"
    assert console["address"] == "0x20001000" and console["size"] == 0x40
    assert console["text"] == "hello\n\nRESULT PASS\n"
    assert console["bytesRead"] == 0x40
    assert entry["ram"]["loadAddress"] == "0x00000000" and entry["ram"]["writesMram"] is False
    assert entry["ram"]["entry"] == "0x00000100" and entry["ram"]["initialSp"] == "0x20003000"
    assert entry["jlink"]["binary"] == stub
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load", "read"]
    load = next(x for x in jl.scripts if jl.kind(x) == "load").splitlines()
    assert "halt" in load and "setpc 0x100" in load and "go" in load
    # The ONLY path in the script is tan's staged copy, never the project artefact.
    loadbin = next(l for l in load if l.startswith("loadbin "))
    assert "/tan-ram-" in loadbin and loadbin.endswith("/image.bin 0x0, noreset")
    assert str(tmp_path / "build") not in loadbin
    assert not Path(entry["ram"]["stagedImage"]).exists()  # removed with the entry
    assert all(e == stub for e in jl.exes)
    # No MRAM address. The set/way values of the cache writes (tan-cli#1698) are no addresses.
    lines = [ln for s in jl.scripts for ln in s.splitlines() if not ln.startswith("w4 0xE000EF74 ")]
    assert not any("0x8" in w[:3] for ln in lines for w in ln.split())
    assert Path(entry["jlink"]["transcriptPath"]).name.startswith("ram_run-m55_he-")


def test_a_uart_console_build_is_ok_and_says_so(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, elf=make_elf())  # no ram_console_buf
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0
    entry = data["entries"][0]
    assert entry["ramConsole"]["selected"] == "uart" and "text" not in entry["ramConsole"]
    assert "UART console" in entry["message"]
    warn = [i for i in issues if i.code == "flash.ram-console-symbol-missing"]
    assert warn and warn[0].severity == "warning"
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]  # nothing to read


def test_without_ram_console_nothing_is_read(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0 and [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]
    assert "text" not in data["entries"][0]["ramConsole"]
    assert _codes(issues) == [
        "flash.ram-debugger-detach-clears-trcena", "flash.dpidr-preflight-unarmed",
    ]


def test_an_mram_linked_image_is_refused_before_any_spawn(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        elf=make_elf(base=0x80010000, entry=0x80010101),
        binary=make_bin(reset=0x80010101),
    )
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == []
    assert _codes(issues) == ["flash.ram-image-not-ram-linked"]
    assert "MRAM-linked" in data["entries"][0]["message"]


def test_dry_run_shows_the_whole_plan_and_spawns_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, dry_run=True, ram_console=True)
    assert rc == 0 and jl.scripts == []
    plan = data["entries"][0]["plan"]
    assert plan["jlinkScript"][0] == "exec DisableAutoUpdateFW"
    assert "setpc 0x100" in plan["jlinkScript"] and "go" in plan["jlinkScript"]
    assert any(l.startswith("mem8 0x20001000, 0x40") for l in plan["consoleReadScript"])
    assert data["entries"][0]["ramConsole"]["address"] == "0x20001000"
    message = data["entries"][0]["message"]  # tan-cli#1736: nothing was loaded
    assert "would load " in message and " B at 0x00000000 and run it, PC=" in message
    assert "loaded" not in message


def test_the_dpidr_preflight_refuses_the_wrong_board_before_loading(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        manifest=_manifest("{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}"),
    )
    jl = FakeJlink(monkeypatch, dpidr="0x0BE12477")
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1
    assert [jl.kind(s) for s in jl.scripts] == ["preflight"]  # never reached `loadbin`
    assert "0x0BE12477" in data["entries"][0]["message"]
    # And the right board goes through, reporting the DPIDR it read.
    jl = FakeJlink(monkeypatch, dpidr="0x4C013477")
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0 and [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]
    assert data["entries"][0]["jlink"]["dpidr"] == "0x4C013477"
    assert "flash.dpidr-preflight-unarmed" not in _codes(issues)


def test_require_dpidr_refuses_an_unarmed_ram_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("ALP_FLASH_REQUIRE_DPIDR", "1")
    jl = FakeJlink(monkeypatch)
    rc, _data, _i, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == []


def test_the_probe_guard_runs_before_the_load_and_before_the_read(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, emulators=[SERIAL])
    rc, data, issues, _l, _s = _run(
        tmp_path, ram_console=True, probe_usb_path="3-4.3",
        enumerate_probes=lambda: [JLinkProbe("3-4.1", "000603000869"), JLinkProbe("3-4.3", SERIAL)],
    )
    assert rc == 0, (data, issues)
    # verified before EACH session
    assert jl.order == [k for own in ("preflight", "check", "halt", "load", "read")
                        for k in ("list", own)]
    assert all(f"SelectEmuBySN {SERIAL}" in x for x in jl.scripts
               if jl.kind(x) in ("check", "halt", "load"))
    assert data["entries"][0]["probe"]["usbPath"] == "3-4.3"


def test_a_shared_serial_refuses_before_any_spawn(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, emulators=[SERIAL, SERIAL])
    rc, data, issues, _l, _s = _run(
        tmp_path, probe_serial=SERIAL,
        enumerate_probes=lambda: [JLinkProbe("3-4.1", SERIAL), JLinkProbe("3-4.2", SERIAL)],
    )
    assert rc == 1 and jl.scripts == []
    assert _codes(issues) == ["flash.probe-ambiguous"]


def test_a_load_that_did_not_complete_is_flash_ram_failed(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out="Cannot connect to target.\n")
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues) == ["flash.ram-failed"]
    FakeJlink(monkeypatch, load_out="J-Link>loadbin x 0x0\nERROR\nJ-Link>setpc 0x100\n"
              "J-Link>go\nScript processing completed.\n")
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and "loadbin did not report" in data["entries"][0]["message"]


def test_a_failed_console_read_is_reported_with_the_image_running(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, read_rc=1)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues) == ["flash.ram-failed"]
    assert "the image is running" in data["entries"][0]["message"]


def test_exactly_one_slice_must_be_selected(tmp_path, monkeypatch):
    extra = (
        "- {core_id: m55_hp, os: zephyr, output_artefact: zephyr.elf, status: ok,\n"
        "   flash_method: zephyr_west_flash, flash_args: {jlink_flash_device: PART}}\n"
    )
    _setup(tmp_path, monkeypatch, manifest=_manifest(extra_slices=extra))
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, core=None)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert "--core" in issues[0].message


def test_no_trusted_jlink_refuses_a_real_run_but_not_a_dry_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    (tmp_path / "tools" / "JLinkExe").unlink()
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == [] and "trusted location" in data["entries"][0]["message"]
    rc, data, _i, _l, _s = _run(tmp_path, dry_run=True)
    assert rc == 0 and data["entries"][0]["jlink"]["binary"] is None


# ── script-injection hardening (security scan on #1313) ─────────────────────


@pytest.mark.parametrize(
    "hostile",
    ["a\nerase", "a\r\nloadbin x 0x80010000", 'q"uote', "nul\x00byte"],
)
def test_a_hostile_artefact_path_is_refused_before_any_spawn(tmp_path, monkeypatch, hostile):
    if "\x00" in hostile:
        pytest.skip("a NUL cannot be in a POSIX file name")
    _setup(tmp_path, monkeypatch, artefact=hostile)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == [], jl.scripts
    assert _codes(issues) == ["flash.ram-failed"]


def test_a_hostile_symbol_name_never_reaches_a_script(tmp_path, monkeypatch):
    """Only the EXACT `ram_console_buf` symbol is looked up and its address/size are
    ints: a symbol named with a newline neither matches nor is interpolated."""
    _setup(
        tmp_path, monkeypatch,
        elf=make_elf(symbols={"ram_console_buf\nerase": (CONSOLE_ADDR, 0x40),
                               "ram_console_buf": (CONSOLE_ADDR, 0x40)}),
    )
    jl = FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0
    assert not any("erase" in s for s in jl.scripts)


def test_a_hostile_serial_or_device_is_refused_before_any_spawn(tmp_path, monkeypatch):
    for args in ("{jlink_flash_device: PART, jlink_serial: \"1\\nerase\"}",
                 "{jlink_flash_device: PART, jlink_device: \"Cortex-M55\\nerase\"}"):
        _setup(tmp_path, monkeypatch, manifest=_manifest(args))
        jl = FakeJlink(monkeypatch)
        rc, data, issues, _l, _s = _run(tmp_path)
        assert rc == 1 and jl.scripts == [], (args, jl.scripts)


def test_a_symlinked_project_path_still_loads_only_the_staged_copy(tmp_path, monkeypatch):
    """Even a perfectly valid project path is never put in the script."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path)
    assert rc == 0
    load = next(x for x in jl.scripts if jl.kind(x) == "load")
    assert str(tmp_path) not in load or "tan-ram-" in load
    assert "zephyr.bin" not in load


# ── review round (#1349): core, apertures, confirm, strict transcript ───────


def test_ram_run_needs_confirm_like_any_write(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, confirm_flag=False)
    assert rc == 1 and jl.scripts == []  # exit non-zero, nothing spawned
    entry = data["entries"][0]
    assert entry["status"] == "planned" and "--confirm was not given" in entry["message"]
    assert "replaces the running image" in entry["message"]
    assert "resets nothing" in entry["message"] and "SYSRESETREQ" not in entry["message"]
    assert "flash.confirm-required" in _codes(issues)
    assert "flash.nothing-flashed" in _codes(issues)
    # --dry-run is unaffected; the manifest key arms it too.
    rc, data, _i, _l, _s = _run(tmp_path, confirm_flag=False, dry_run=True)
    assert rc == 0 and data["entries"][0]["status"] == "ok"
    _setup(tmp_path, monkeypatch, manifest=_manifest("{jlink_flash_device: PART, confirm: true}"))
    jl = FakeJlink(monkeypatch)
    rc, _d, _i, _l, _s = _run(tmp_path, confirm_flag=False)
    assert rc == 0 and [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]


def test_only_the_he_core_is_ram_run(tmp_path, monkeypatch):
    manifest = _manifest().replace("m55_he", "m55_hp")
    _setup(tmp_path, monkeypatch, manifest=manifest)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, core="m55_hp")
    assert rc == 1 and jl.scripts == []
    assert _codes(issues) == ["flash.ram-core-unsupported"]
    assert "HP core" in data["entries"][0]["message"]
    rc, _d, issues, _l, _s = _run(tmp_path, core="m55_hp", dry_run=True)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-unsupported"]


def test_an_image_linked_for_the_other_cores_itcm_alias_is_a_core_mismatch(tmp_path, monkeypatch):
    base = 0x50000000
    _setup(
        tmp_path, monkeypatch,
        elf=make_elf(base=base, entry=base | 1), binary=make_bin(reset=base | 1),
    )
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-core-mismatch"]
    assert "M55_HP" in data["entries"][0]["message"]


def test_the_apertures_come_from_the_soc_banks_and_bound_the_image():
    apertures = ram_run.apertures_for("m55_he", E8_BANKS)
    assert apertures.code == ((0x0, 256 * 1024), (0x58000000, 256 * 1024), (0x02000000, 4096 * 1024))
    assert apertures.data == ((0x20000000, 256 * 1024), (0x02000000, 4096 * 1024))
    assert ram_run.apertures_for("m55_he", [("SRAM0", 4096.0)]) is None  # no TCM banks: refuse
    # Sizes follow the core's OWN banks (HP's DTCM is 1 MiB); whether HP may run at all is
    # `check_core`'s decision, not this function's.
    assert ram_run.apertures_for("m55_hp", E8_BANKS).data[0] == (0x20000000, 1024 * 1024)
    big = make_bin(size=300 * 1024)
    elf = ram_run.parse_elf(make_elf(filesz=300 * 1024))
    with pytest.raises(ram_run.RamRunError, match="does not fit"):
        ram_run.plan_ram_image(elf, big, core_id="m55_he", apertures=apertures)
    ok = ram_run.plan_ram_image(
        ram_run.parse_elf(make_elf(filesz=256 * 1024)), make_bin(size=256 * 1024),
        core_id="m55_he", apertures=apertures,
    )
    assert ok.size == 256 * 1024


def test_the_console_buffer_must_lie_in_dtcm_or_sram(tmp_path, monkeypatch):
    apertures = ram_run.apertures_for("m55_he", E8_BANKS)
    for addr, size in ((0x20040000, 0x40), (0x20000000 + 256 * 1024 - 0x10, 0x40), (0x1000, 0x40)):
        elf = ram_run.parse_elf(make_elf(symbols={"ram_console_buf": (addr, size)}))
        with pytest.raises(ram_run.RamRunError, match="outside the core's DTCM/SRAM"):
            ram_run.plan_ram_image(elf, make_bin(), core_id="m55_he", apertures=apertures)
    inside = ram_run.parse_elf(make_elf(symbols={"ram_console_buf": (0x20000100, 0x800)}))
    assert ram_run.plan_ram_image(
        inside, make_bin(), core_id="m55_he", apertures=apertures
    ).console == (0x20000100, 0x800)
    # The read is capped at 64 KiB however large the symbol claims to be.
    huge = ram_run.parse_elf(make_elf(symbols={"ram_console_buf": (0x02000000, 10_000_000)}))
    assert ram_run.plan_ram_image(
        huge, make_bin(), core_id="m55_he", apertures=apertures
    ).console == (0x02000000, 64 * 1024)


def test_without_soc_metadata_a_ram_run_refuses_rather_than_guesses(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_ram, "_load_apertures", _REAL_LOAD_APERTURES)  # no metadata tree
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == [] and _codes(issues) == ["flash.ram-failed"]
    assert "refusing to guess the TCM sizes" in data["entries"][0]["message"]


def test_the_real_aperture_loader_reads_the_variant_banks(tmp_path, monkeypatch):
    import types

    from tan.commands import build_output

    (tmp_path / "metadata").mkdir()
    variant = {"order_code": "X", "alp_module_skus": ["S"],
               "sram_banks_kb": {n: k for n, k in E8_BANKS}}
    monkeypatch.setattr(
        build_output, "read_sdk_som_and_soc",
        lambda root, sku, **kw: ("alif:ensemble:e8", "X", [variant], 5.5, []),
    )
    ctx = types.SimpleNamespace(sdk_root=str(tmp_path), sku="S")
    assert flash_ram._load_apertures(ctx, "m55_he").data[0] == (0x20000000, 256 * 1024)
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc", lambda *a, **k: None)
    with pytest.raises(ram_run.RamRunError, match="no readable SoM preset"):
        flash_ram._load_apertures(ctx, "m55_he")


def test_a_part_number_jlink_device_is_refused(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        manifest=_manifest("{jlink_flash_device: PART, jlink_device: AE822FA0E5597LS0_M55_HE}"),
    )
    jl = FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path)
    assert rc == 1 and jl.scripts == []
    assert "part-number profile" in data["entries"][0]["message"]


def test_a_transcript_that_does_not_prove_the_load_is_refused():
    clean = CLEAN_LOAD
    assert ram_start.check_session(clean, loadbin=True) is None
    # No echoes at all: the load cannot be confirmed (a stale ITCM image could boot).
    msg = ram_start.check_session("Script processing completed.\n", loadbin=True)
    assert msg and "cannot confirm the load" in msg
    # Echoed but no O.K.
    no_ok = clean.replace("O.K.\n", "")
    assert "did not report 'O.K.'" in ram_start.check_session(no_ok, loadbin=True)
    # A failed write next to an O.K. (tan-cli#1610).
    both = clean.replace("O.K.\n", "Writing target memory failed.\nO.K.\n")
    assert "Writing target memory failed" in ram_start.check_session(both, loadbin=True)
    # A rejected setpc / go.
    bad_setpc = clean.replace("J-Link>setpc 0x100\n", "J-Link>setpc 0x100\nERROR: no\n")
    assert "setpc was rejected" in ram_start.check_session(bad_setpc, loadbin=True)
    bad_go = clean.replace("J-Link>go\n", "J-Link>go\nCPU could not be started\n").replace(
        "E000EDF0 = 05110001", "E000EDF0 = 00130003")
    assert "go was rejected" in ram_start.check_session(bad_go, loadbin=True)
    # The read session needs no echoes.
    assert ram_start.check_session("Script processing completed.\n", loadbin=False) is None


def test_the_attached_core_is_reported_when_jlink_prints_it(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path)
    assert rc == 0
    attached = data["entries"][0]["jlink"]["attachedCore"]
    assert attached["apAddr"] == "0x00300000" and attached["coreFoundAp"] == 3
    assert attached["cpuid"] == "0x411FD220" and attached["found"].startswith("Found Cortex-M55")


def test_the_elf_reader_bounds_its_input():
    good = make_elf(symbols={"ram_console_buf": (0x20000000, 0x40)})
    # An Elf32_Sym entry size below 16 is not a Zephyr image.
    shoff = struct.unpack_from("<I", good, 32)[0]
    bad = bytearray(good)
    struct.pack_into("<I", bad, shoff + 40 + 36, 8)  # section 1 (symtab): sh_entsize = 8
    with pytest.raises(ram_run.RamRunError, match="entry size"):
        ram_run.parse_elf(bytes(bad))
    # Too many sections.
    many = bytearray(good)
    struct.pack_into("<H", many, 48, 5000)
    with pytest.raises(ram_run.RamRunError):
        ram_run.parse_elf(bytes(many))
    # Too many symbols.
    big = bytearray(good)
    struct.pack_into("<I", big, shoff + 40 + 20, 16 * (ram_run.MAX_SYMBOLS + 1))
    with pytest.raises(ram_run.RamRunError, match="entries"):
        ram_run.parse_elf(bytes(big))


# ── tan-cli#1354: is the probe on the HE core? ──────────────────────────────


def _check_run(tmp_path, monkeypatch, check_out, load_out=None, **kw):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, check_out=check_out, load_out=load_out)
    return jl, _run(tmp_path, **kw)


def test_the_he_ap_with_a_matching_itcm_is_confirmed(tmp_path, monkeypatch):
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out())
    assert rc == 0, (data, issues)
    check = data["entries"][0]["ram"]["coreCheck"]
    assert check["verdict"] == "he" and check["apVerdict"] == "he" and check["itcmVerdict"] == "match"
    assert check["ap"] == {
        "coreFoundAp": 3, "apAddr": "0x00300000", "apAddrSource": "scanned",
        "cpuid": "0x411FD220", "found": "Found Cortex-M55 r1p0, Little endian.",
    }
    words = check["itcmWords"]
    assert set(words) == {"local0x00000000", "he0x58000000"}  # no HP window
    assert words["local0x00000000"] == words["he0x58000000"] == [f"0x{w:08X}" for w in ITCM_WORDS]
    assert check["assumeHe"] is False and "DECISIVE" in check["basis"]
    script = next(x for x in jl.scripts if jl.kind(x) == "check").splitlines()
    assert script[-3:] == ["mem32 0x0, 0x4", "mem32 0x58000000, 0x4", "exit"]
    assert "0x50000000" not in " ".join(jl.scripts)  # the HP ITCM window is NEVER read
    assert not any(w in script for w in ("halt", "go", "erase")) and "loadbin" not in " ".join(script)
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check", "halt", "load"]


def test_the_he_ap_alone_is_enough_when_the_itcm_is_silent(tmp_path, monkeypatch):
    """The AP decides; an unreadable ITCM corroboration does not veto an HE attach."""
    jl, (rc, data, _i, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out(he=None))
    assert rc == 0
    check = data["entries"][0]["ram"]["coreCheck"]
    assert check["verdict"] == "he" and check["itcmVerdict"] == "unreadable"


def test_the_itcm_alone_never_confirms_the_he(tmp_path, monkeypatch):
    """No AP evidence -> unconfirmed even when the ITCM matches the HE window."""
    out = core_check_out(ap_addr="0x00400000")
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-unconfirmed"]
    assert data["entries"][0]["ram"]["coreCheck"]["verdict"] == "unidentified"
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]
    out_none = "Found Cortex-M55 r1p0, Little endian.\n" + "".join(
        _mem32(a, ITCM_WORDS) for a in (0x0, 0x58000000)
    ) + "Script processing completed.\n"
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out_none)
    assert rc == 1 and data["entries"][0]["ram"]["coreCheck"]["verdict"] == "unidentified"


def test_the_hp_ap_is_refused_as_a_core_mismatch_before_any_load(tmp_path, monkeypatch):
    out = core_check_out(ap_addr="0x00200000", he=OTHER_WORDS)
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-mismatch"]
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]  # nothing was loaded
    assert "attached to the M55-HP" in data["entries"][0]["message"]
    assert data["entries"][0]["ram"]["coreCheck"]["verdict"] == "hp"


def test_hp_evidence_is_never_overridden_by_assume_he(tmp_path, monkeypatch):
    for out, verdict in (
        (core_check_out(ap_addr="0x00200000", he=OTHER_WORDS), "hp"),
        # An HP access port whose local ITCM nevertheless equals the HE window: still HP evidence.
        (core_check_out(ap_addr="0x00200000"), "conflict-hp"),
    ):
        jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out, assume_he=True)
        assert rc == 1 and _codes(issues) == ["flash.ram-core-mismatch"], verdict
        assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]
        assert data["entries"][0]["ram"]["coreCheck"]["verdict"] == verdict
        assert "never overrides HP evidence" in data["entries"][0]["message"]


def test_an_he_ap_contradicted_by_the_itcm_is_a_conflict_that_assume_he_cannot_override(
    tmp_path, monkeypatch
):
    out = core_check_out(he=OTHER_WORDS)  # AP says HE, local ITCM is not the HE window
    for kw in ({}, {"assume_he": True}):
        jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out, **kw)
        assert rc == 1 and _codes(issues) == ["flash.ram-core-unconfirmed"]
        assert data["entries"][0]["ram"]["coreCheck"]["verdict"] == "conflict"
        assert "not overridable" in data["entries"][0]["message"]
        assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]


def test_missing_evidence_refuses_unless_assume_he(tmp_path, monkeypatch):
    out = core_check_out(ap_addr="0x00400000")
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-unconfirmed"]
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]
    entry = data["entries"][0]
    assert entry["ram"]["coreCheck"]["verdict"] == "unidentified"
    assert "--assume-he" in entry["message"]
    same_ap_load = CLEAN_LOAD.replace("APAddr 0x00300000", "APAddr 0x00400000")  # same AP as the check
    jl, (rc, data, issues, _l, _s) = _check_run(
        tmp_path, monkeypatch, out, load_out=same_ap_load, assume_he=True
    )
    assert rc == 0, (data, issues)
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check", "halt", "load"]
    assert data["entries"][0]["ram"]["coreCheck"]["assumed"] is True


@pytest.mark.parametrize("out", [
    "Cannot connect to target.\nScript processing completed.\n",
    "Could not find core in Coresight setup\nScript processing completed.\n",
    core_check_out().replace("Script processing completed.", ""),  # cut
    # the access port says HE, but J-Link refused to protect the probe's firmware
    "J-Link>exec DisableAutoUpdateFW\nERROR: Command not found.\n" + core_check_out(),
])
@pytest.mark.parametrize("assume_he", [False, True])
def test_a_core_check_that_failed_loads_nothing(tmp_path, monkeypatch, out, assume_he):
    """--assume-he covers missing evidence of a session that ended well, not a failed one."""
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out, assume_he=assume_he)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-unconfirmed"]
    assert jl.order[-1] == "check" and "load" not in jl.order
    assert "--assume-he overrides this" not in data["entries"][0]["message"]


def test_a_load_session_that_attached_elsewhere_fails_loudly(tmp_path, monkeypatch):
    """The load is a separate J-Link session: if its Core-found AP differs from the check's
    (or is HP) the entry fails with flash.ram-core-mismatch and BOTH attaches are reported."""
    hp_load = CLEAN_LOAD.replace("APAddr 0x00300000", "APAddr 0x00200000")
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out(), load_out=hp_load)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-mismatch"]
    assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check", "halt", "load"]  # it did load: the failure is after the fact
    jlink = data["entries"][0]["jlink"]
    assert jlink["attachedCore"]["apAddr"] == "0x00300000"
    assert jlink["attachedCoreAtLoad"]["apAddr"] == "0x00200000"
    assert "WRONG core" in data["entries"][0]["message"]
    # A load that attached to the same AP is silent.
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out())
    assert rc == 0 and data["entries"][0]["jlink"]["attachedCoreAtLoad"]["apAddr"] == "0x00300000"


def test_dry_run_shows_the_core_check_script_and_spawns_nothing(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path, dry_run=True)
    assert rc == 0 and jl.scripts == []
    script = data["entries"][0]["plan"]["coreCheckScript"]
    assert "mem32 0x58000000, 0x4" in script and not any("0x50000000" in l for l in script)


def test_the_mem32_parser_is_strict():
    words = ram_run.parse_mem32(_mem32(0x58000000, ITCM_WORDS), 0x58000000)
    assert words == ITCM_WORDS
    assert ram_run.parse_mem32("Could not read memory.\n", 0x0) is None
    assert ram_run.parse_mem32(_mem32(0x0, ITCM_WORDS[:3]), 0x0) is None  # short
    assert ram_run.parse_mem32(_mem32(0x4, ITCM_WORDS), 0x0) is None  # not from the address
    assert ram_run.parse_mem32("00000000 = 2000300G 00000101 00000105 00000109\n", 0x0) is None
    assert ram_run.parse_mem32("garbage 0 = 1 2 3 4\n", 0x0) is None


def test_the_decision_table():
    cv = ram_run.combine_verdicts
    assert [cv("he", "match"), cv("he", "unreadable"), cv("he", "disagree")] == ["he", "he", "conflict"]
    assert [cv("hp", "disagree"), cv("hp", "unreadable"), cv("hp", "match")] == ["hp", "hp", "conflict-hp"]
    assert [cv("unidentified", "match"), cv("multiple", "match"), cv("unidentified", "unreadable")] == ["unidentified"] * 3
    assert ram_run.OVERRIDABLE_VERDICTS == {"unidentified", "unreadable"}


def test_the_core_check_script_is_all_ints_and_read_only():
    script = ram_run.core_check_script(ram_run.preamble(SERIAL, 4000, "Cortex-M55")).splitlines()
    assert script == [
        f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000", "device Cortex-M55",
        "exec InhibitConnectRetries = 1", "connect", "mem32 0x0, 0x4", "mem32 0x58000000, 0x4", "exit",
    ]


def test_assume_he_without_ram_is_a_usage_error(tmp_path):
    from typer.testing import CliRunner

    from tan.cli import app

    result = CliRunner().invoke(app, ["flash", "--assume-he", "--project", str(tmp_path)])
    assert result.exit_code != 0


def test_halt_and_reset_trouble_in_the_load_fails_the_run(tmp_path, monkeypatch):
    """Bench round 8 reported it as a warning; since tan-cli#1610 the load must not reset."""
    trouble = CLEAN_LOAD.replace(
        "J-Link>halt\n",
        "J-Link>halt\nWARNING: CPU could not be halted\nSYSRESETREQ has confused core. "
        "Trying VECTRESET...\n",
    )
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=trouble)
    rc, data, issues, lines, _s = _run(tmp_path)
    assert rc == 1, (data, issues)
    entry = data["entries"][0]
    assert entry["jlink"]["resetFailures"] == [
        "CPU could not be halted", "SYSRESETREQ has confused core",
    ]
    assert "which must not reset the target: `WARNING: CPU could not be halted`" in entry["message"]
    assert _codes(issues) == ["flash.ram-failed"]
    # A clean load reports none.
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert data["entries"][0]["jlink"]["resetFailures"] == []
    assert "flash.jlink-reset-unconfirmed" not in _codes(issues)


def test_every_ram_run_trouble_marker_is_detected():
    for marker in ram_run.RAM_RUN_TROUBLE_MARKERS:
        assert ram_run.trouble_markers(f"x\n{marker}\ny") == (marker,)
    assert {"CPU could not be halted", "Could not find core", "SYSRESETREQ has confused core",
            "Reset: Failed", "CPU may have not been reset"} <= set(ram_run.RAM_RUN_TROUBLE_MARKERS)
    assert ram_run.trouble_markers(CLEAN_LOAD) == ()


def test_the_check_never_reads_the_hp_window_anywhere():
    """The HP ITCM window read left the HE unhaltable on silicon (bench round 8)."""
    import inspect

    assert "0x50000000" not in ram_run.core_check_script(["connect"])
    source = inspect.getsource(ram_run.core_check) + inspect.getsource(ram_run.core_check_script)
    assert "HP_ALIAS" not in source


def _two_core_banner(first="0x00300000", second="0x00200000"):
    return (
        "Found SW-DP with ID 0x4C013477\nDPv3 detected\n"
        f"AP[2] (APAddr {second}): AHB-AP (IDR: 0x34770008)\nAP[2]: Core found\n"
        f"AP[3] (APAddr {first}): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n"
        "CPUID register: 0x411FD220\nFound Cortex-M55 r1p0, Little endian.\n"
    )


def _out_with(banner):
    return banner + "".join(_mem32(a, ITCM_WORDS) for a in (0x0, 0x58000000)) + "Script processing completed.\n"


def test_several_core_found_aps_that_include_the_hp_are_hp_evidence(tmp_path, monkeypatch):
    out = _out_with(_two_core_banner())
    for kw in ({}, {"assume_he": True}):
        jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out, **kw)
        assert rc == 1 and _codes(issues) == ["flash.ram-core-mismatch"], kw
        assert [jl.kind(x) for x in jl.scripts] == ["preflight", "check"]
        check = data["entries"][0]["ram"]["coreCheck"]
        assert check["apVerdict"] == "hp" and check["verdict"] == "conflict-hp"
        assert check["ap"]["multiple"] == ["0x00200000", "0x00300000"]


def test_several_core_found_aps_without_the_hp_are_only_unplaceable(tmp_path, monkeypatch):
    out = _out_with(_two_core_banner(first="0x00300000", second="0x00400000"))
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    assert rc == 1 and _codes(issues) == ["flash.ram-core-unconfirmed"]
    assert data["entries"][0]["ram"]["coreCheck"]["verdict"] == "unidentified"
    # Only THIS case is overridable (and the load must then attach to the same APs).
    same = CLEAN_LOAD.replace(
        "AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n",
        "AP[2] (APAddr 0x00400000): AHB-AP (IDR: 0x34770008)\nAP[2]: Core found\n"
        "AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\nAP[3]: Core found\n",
    )
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out, load_out=same, assume_he=True)
    assert rc == 0, (data, issues)


def test_trouble_in_the_check_session_is_reported_against_the_check(tmp_path, monkeypatch):
    out = core_check_out().replace(
        "Found Cortex-M55 r1p0, Little endian.\n",
        "Found Cortex-M55 r1p0, Little endian.\nWARNING: CPU could not be halted\n",
    )
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    assert rc == 0, (data, issues)
    entry = data["entries"][0]
    assert entry["ram"]["coreCheck"]["resetFailures"] == ["CPU could not be halted"]
    assert entry["jlink"]["resetFailures"] == ["CPU could not be halted"]
    assert "the core check reported halt/reset trouble" in entry["message"]
    assert "flash.jlink-reset-unconfirmed" in _codes(issues)


def test_a_load_banner_without_an_ap_is_noted_not_silently_skipped(tmp_path, monkeypatch):
    bare = CLEAN_LOAD.replace("AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\n", "").replace(
        "AP[3]: Core found\n", ""
    )
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out(), load_out=bare)
    assert rc == 0, (data, issues)
    jlink = data["entries"][0]["jlink"]
    assert jlink["attachedCoreAtLoad"] is None
    assert "not compared with the core check's" in jlink["attachedCoreAtLoadNote"]
    # A banner that DOES name the AP carries no such note.
    jl, (rc, data, _i, _l, _s) = _check_run(tmp_path, monkeypatch, core_check_out())
    assert "attachedCoreAtLoadNote" not in data["entries"][0]["jlink"]


# ── tan-cli#1372: the debugger-detach advisory (DEMCR.TRCENA) ────────────────

TRCENA_CODE = "flash.ram-debugger-detach-clears-trcena"


def _trcena(issues):
    return [i for i in issues if i.code == TRCENA_CODE]


def _assert_trcena_advisory(issues):
    found = _trcena(issues)
    assert len(found) == 1 and found[0].severity == "info"
    message = found[0].message
    assert "m55_he" in message and "DEMCR.TRCENA" in message
    assert "DWT" in message and "CYCCNT" in message and "set TRCENA again" in message


def test_a_successful_ram_run_carries_the_trcena_advisory(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)
    rc, _data, issues, _l, _s = _run(tmp_path)
    assert rc == 0
    _assert_trcena_advisory(issues)


def test_a_ram_dry_run_carries_the_trcena_advisory(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, _data, issues, _l, _s = _run(tmp_path, dry_run=True)
    assert rc == 0 and jl.scripts == []
    _assert_trcena_advisory(issues)


def test_an_unconfirmed_ram_preview_has_no_trcena_advisory(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    _rc, _data, issues, _l, _s = _run(tmp_path, confirm_flag=False)
    assert jl.scripts == [] and _trcena(issues) == []


def test_a_refused_ram_run_has_no_trcena_advisory(tmp_path, monkeypatch):
    _setup(
        tmp_path, monkeypatch,
        elf=make_elf(base=0x80010000, entry=0x80010101), binary=make_bin(reset=0x80010101),
    )
    FakeJlink(monkeypatch)
    rc, _data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _trcena(issues) == []


def test_the_ram_help_names_trcena_and_survives_rich_markup():
    from typer.main import get_command

    from tan.cli import app

    flash = get_command(app).get_command(None, "flash")
    help_text = next(p.help for p in flash.params if "--ram" in p.opts)
    assert "TRCENA" in help_text and "DEMCR" in help_text
    assert "[" not in help_text  # rich markup eats `[...]` in help text


# ── --watch (tan-cli#1436) ──────────────────────────────────────────────────

WATCH_DUMP = (
    "J-Link>mem32 0x42002000, 0x1\n42002000 = 00000001\n"
    "J-Link>mem32 0x42002000, 0x1\n42002000 = 00000003\n"
)


def test_a_watched_ram_run_samples_in_the_load_session_and_reports_data_watch(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, load_out=CLEAN_LOAD + WATCH_DUMP)
    rc, data, issues, _l, _s = _run(
        tmp_path, ram_wait=0.1, ram_watch=("0x42002000@100",),
    )
    assert rc == 0, (data, issues)
    load = next(x for x in jl.scripts if jl.kind(x) == "load").splitlines()
    assert load[load.index("go") + 1 :] == [
        "mem32 0xE000EDF0, 0x1", "mem32 0x42002000, 0x1", "Sleep 100", "mem32 0x42002000, 0x1", "exit"]
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]  # no extra session
    assert data["watch"] == [
        {"address": "0x42002000", "words": 1, "index": 0, "elapsedMs": 0, "values": ["0x00000001"]},
        {"address": "0x42002000", "words": 1, "index": 1, "elapsedMs": 100, "values": ["0x00000003"]},
    ]
    assert "watch" not in data["entries"][0]
    assert data["entries"][0]["ram"]["watch"]["timeBasis"] == "scheduled"
    assert "flash.ram-watch-incomplete" not in _codes(issues)


def test_missing_samples_are_null_with_a_warning(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)  # the load transcript carries no mem32 dump
    rc, data, issues, _l, _s = _run(tmp_path, ram_wait=0.0, ram_watch=("0x42002000",))
    assert rc == 0
    assert data["watch"][0]["values"] is None
    assert "flash.ram-watch-incomplete" in _codes(issues)


@pytest.mark.parametrize(
    "spec,code",
    [
        ("0x42002002", "flash.ram-watch-invalid"),
        ("0x42002000:0", "flash.ram-watch-invalid"),
        ("0x42002000:65", "flash.ram-watch-invalid"),
        ("0x42002000@5", "flash.ram-watch-invalid"),
        ("nonsense", "flash.ram-watch-invalid"),
        ("0x50000000", "flash.ram-watch-unsafe-address"),
        ("0x4FFFFFFC:2", "flash.ram-watch-unsafe-address"),
        ("0x57FFFFFC", "flash.ram-watch-unsafe-address"),
    ],
)
def test_unsafe_or_invalid_watches_are_refused_before_any_spawn(tmp_path, monkeypatch, spec, code):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_watch=(spec,))
    assert rc != 0 and code in _codes(issues)
    assert jl.scripts == []


def test_the_he_window_and_neighbours_are_not_refused():
    from tan.core import ram_watch

    for ok in ("0x58000000", "0x4FFFFFFC", "0x0:4", "0x42002000:64@10"):
        ram_watch.parse_watch(ok)


def test_watch_refusals_hold_under_dry_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, _d, issues, _l, _s = _run(tmp_path, dry_run=True, ram_watch=("0x50000000",))
    assert rc != 0 and "flash.ram-watch-unsafe-address" in _codes(issues)
    assert jl.scripts == []


def test_a_missing_mid_sequence_dump_is_null_at_its_own_index_only():
    from tan.core import ram_watch as rw

    specs = rw.parse_watches(["0x42002000@100"])
    text = (
        "J-Link>mem32 0x42002000, 0x1\n42002000 = 00000001\n"
        "J-Link>Sleep 100\n"
        "J-Link>mem32 0x42002000, 0x1\n"
        "J-Link>Sleep 100\n"
        "J-Link>mem32 0x42002000, 0x1\n42002000 = 00000003\n"
    )
    out = rw.parse_samples(text, specs, 200)
    assert [o["values"] for o in out] == [["0x00000001"], None, ["0x00000003"]]


def test_the_load_timeout_scales_with_a_long_watch(tmp_path, monkeypatch):
    from tan.core import ram_watch as rw

    specs = rw.parse_watches(["0x42002000@100"])
    assert rw.session_timeout_s(rw.parse_watches(["0x42002000@2000"]), 3_000_000) > 3000 + 1000
    _setup(tmp_path, monkeypatch)
    seen = []
    jl = FakeJlink(monkeypatch)
    orig = jl._spawn

    def spy(argv, script, timeout, *a, **kw):
        seen.append((jl.kind(script), timeout))
        return orig(argv, script, timeout, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spy)
    _run(tmp_path, ram_wait=1000.0, ram_watch=("0x42002000@1000",))
    load_timeout = next(t for k, t in seen if k == "load")
    assert load_timeout > 1000 + 1000 * 2.0


def test_no_data_at_all_has_its_own_message_and_spawn_ms(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_wait=0.0, ram_watch=("0x42002000",))
    msg = next(i.message for i in issues if i.code == "flash.ram-watch-incomplete")
    assert "NO data" in msg
    assert isinstance(data["entries"][0]["ram"]["watch"]["spawnMs"], int)


def test_watch_with_ram_console_skips_the_pre_sleep_but_still_reads(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, load_out=CLEAN_LOAD + WATCH_DUMP)
    slept = []
    monkeypatch.setattr(flash_ram.time, "sleep", lambda s: slept.append(s))
    rc, data, issues, _l, _s = _run(
        tmp_path, ram_console=True, ram_wait=0.1, ram_watch=("0x42002000@100",)
    )
    assert rc == 0, (data, issues)
    assert slept == []
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load", "read"]
    assert data["entries"][0]["ramConsole"]["text"]


# ── tan-cli#1372 ask 2: the experimental hold session (TAN_FLASH_RAM_HOLD=1) ──
def _recording_timeouts(monkeypatch, jl):
    seen = []
    inner = jl._spawn

    def spy(argv, script, timeout, *a, **kw):
        seen.append((jl.kind(script), timeout))
        return inner(argv, script, timeout, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spy)
    return seen


def _load_lines(jl):
    return next(x for x in jl.scripts if jl.kind(x) == "load").splitlines()


def test_the_default_load_script_has_no_sleep_and_waits_before_the_read(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("TAN_FLASH_RAM_HOLD", raising=False)
    sleeps = []
    monkeypatch.setattr(flash_cmd.time, "sleep", sleeps.append)
    jl = FakeJlink(monkeypatch)
    rc, data, _i, _l, _s = _run(tmp_path, ram_console=True, ram_wait=2.5)
    assert rc == 0
    load = _load_lines(jl)
    assert load[-3:] == ["go", "mem32 0xE000EDF0, 0x1", "exit"]
    assert not any(l.startswith("Sleep") for l in load)
    assert sleeps == [2.5]
    assert data["entries"][0]["ram"]["holdSession"] is False


def test_the_hold_load_script_sleeps_after_go_and_the_read_does_not_wait(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("TAN_FLASH_RAM_HOLD", "1")
    sleeps = []
    monkeypatch.setattr(flash_cmd.time, "sleep", sleeps.append)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True, ram_wait=2.5)
    assert rc == 0, (data, issues)
    load = _load_lines(jl)
    assert load[-4:] == ["go", "mem32 0xE000EDF0, 0x1", "Sleep 2500", "exit"]
    assert not any("DEMCR" in l.upper() for l in load)
    # Behind `go` nothing writes or halts (alp-sdk#2076).
    assert {l.split()[0] for l in load[load.index("go"):]} == {"go", "mem32", "Sleep", "exit"}
    assert sleeps == []  # no second wait before the reread
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load", "read"]
    entry = data["entries"][0]
    assert entry["ram"]["holdSession"] is True
    assert entry["ramConsole"]["text"] == "hello\n\nRESULT PASS\n"
    assert "Sleep 2500" in entry["plan"]["jlinkScript"]
    found = _trcena(issues)
    assert len(found) == 1 and "session close" in found[0].message and "after the wait" in found[0].message


def test_the_hold_session_timeout_covers_the_wait(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("TAN_FLASH_RAM_HOLD", "1")
    jl = FakeJlink(monkeypatch)
    timeouts = _recording_timeouts(monkeypatch, jl)
    rc, *_ = _run(tmp_path, ram_console=True, ram_wait=2000.0)
    assert rc == 0
    (load_timeout,) = [t for k, t in timeouts if k == "load"]
    assert load_timeout >= 2000.0 + 60.0


def test_hold_needs_a_console_read_and_otherwise_stays_off(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("TAN_FLASH_RAM_HOLD", "1")
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=False, ram_wait=2.5)
    assert rc == 0
    assert not any(l.startswith("Sleep") for l in _load_lines(jl))
    assert data["entries"][0]["ram"]["holdSession"] is False
    assert "session close" not in _trcena(issues)[0].message


def test_hold_dry_run_shows_the_sleep_script(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("TAN_FLASH_RAM_HOLD", "1")
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path, dry_run=True, ram_console=True, ram_wait=1.5)
    assert rc == 0 and jl.scripts == []
    entry = data["entries"][0]
    assert entry["ram"]["holdSession"] is True
    assert entry["plan"]["jlinkScript"][-4:] == [
        "go", "mem32 0xE000EDF0, 0x1", "Sleep 1500", "exit"]
    assert "session close" in _trcena(issues)[0].message


def test_a_failure_after_the_load_marks_ram_loaded(tmp_path, monkeypatch):
    """tan-cli#1497: `ram.loaded` is produced by Flow C itself, so `model run
    --device` can keep its provenance when the console read fails."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, read_rc=1)
    rc, data, _issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1
    assert data["entries"][0]["ram"]["loaded"] is True


def test_a_failure_before_the_load_completes_leaves_ram_loaded_absent(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out="Cannot connect to target.\n")
    rc, data, _issues, _l, _s = _run(tmp_path)
    assert rc == 1
    assert "loaded" not in data["entries"][0].get("ram", {})


# --- tan-cli#1566: pin the M55-HE access port on the E8 -----------------------------

_PINNED_HE_BANNER = """J-Link>exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000
J-Link>exec CORESIGHT_SetIndexAHBAPToUse = 0
J-Link>connect
Found SW-DP with ID 0x4C013477
CoreSight SoC-600 or later (DPv3 detected)
AP map detection skipped. User specified AP map and usage.
AP[0]: Core found
CPUID register: 0x411FD220. Implementer code: 0x41 (ARM)
Found Cortex-M55 r1p0, Little endian.
"""


def test_preamble_pins_the_ap_before_connect():
    pre = ram_run.preamble(SERIAL, 4000, "Cortex-M55", ap_addr=ram_run.HE_AP_ADDR)
    pin = ram_run.ap_pin_lines(ram_run.HE_AP_ADDR)
    assert pin == [
        "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000",
        "exec CORESIGHT_SetIndexAHBAPToUse = 0",
    ]
    assert pre[-1] == "connect"
    assert pre[-3:-1] == pin
    # Without an AP the preamble is unchanged (J-Link's own scan).
    assert not any("CORESIGHT" in line for line in ram_run.preamble(SERIAL, 4000, "Cortex-M55"))


@pytest.mark.parametrize("bad", [-1, 1 << 32, True, "0x00300000"])
def test_ap_pin_refuses_a_non_32bit_address(bad):
    with pytest.raises(ram_run.RamRunError):
        ram_run.ap_pin_lines(bad)


def test_a_pinned_attach_is_identified_from_the_echoed_ap_map():
    attached = ram_run.attached_core(_PINNED_HE_BANNER)
    assert attached["apAddr"] == "0x00300000"
    assert attached["apAddrSource"] == "pinned"
    assert ram_run.ap_verdict(attached) == "he"
    hp = _PINNED_HE_BANNER.replace("Addr=0x00300000", "Addr=0x00200000")
    assert ram_run.ap_verdict(ram_run.attached_core(hp)) == "hp"


def test_a_pin_J_Link_did_not_acknowledge_is_not_trusted():
    # tan's echoed command alone proves nothing: no "User specified AP map" banner.
    rejected = _PINNED_HE_BANNER.replace("AP map detection skipped. User specified AP map and usage.\n", "")
    attached = ram_run.attached_core(rejected)
    assert attached["apAddr"] is None and "apAddrSource" not in attached
    assert ram_run.ap_verdict(attached) == "unidentified"


def test_the_pinned_basis_names_the_itcm_read_as_the_identity_evidence(tmp_path, monkeypatch):
    jl, (rc, data, issues, _l, _s) = _check_run(
        tmp_path, monkeypatch, _PINNED_HE_BANNER + _dump_itcm()
    )
    check = data["entries"][0]["ram"]["coreCheck"]
    assert rc == 0, (data, issues)
    assert check["ap"]["apAddrSource"] == "pinned" and check["itcmVerdict"] == "match"
    assert "PINNED" in check["basis"] and "IDENTITY" in check["basis"]
    assert "DECISIVE" not in check["basis"]


def test_a_pinned_attach_still_refuses_when_the_itcm_disagrees(tmp_path, monkeypatch):
    out = _PINNED_HE_BANNER + _dump_itcm(he=OTHER_WORDS)
    jl, (rc, data, issues, _l, _s) = _check_run(tmp_path, monkeypatch, out)
    check = data["entries"][0]["ram"]["coreCheck"]
    assert rc != 0 and check["verdict"] == "conflict"


def _dump_itcm(local=ITCM_WORDS, he=ITCM_WORDS):
    fmt = lambda a, w: f"{a:08X} = " + " ".join(f"{x:08X}" for x in w) + "\n"  # noqa: E731
    return fmt(0, local) + fmt(0x58000000, he) + "Script processing completed.\n"


@pytest.mark.parametrize(
    "silicon, expected",
    [
        ("alif:ensemble:e8", ram_run.HE_AP_ADDR),
        ("alif:ensemble:e4", None),
        (None, None),
    ],
)
def test_only_an_e8_silicon_pins_the_he_ap(monkeypatch, tmp_path, silicon, expected):
    from tan.commands import build_output, flash_ram

    (tmp_path / "metadata").mkdir()
    walked = None if silicon is None else (silicon, "VARIANT", [], 0, [])
    monkeypatch.setattr(build_output, "read_sdk_som_and_soc", lambda *a, **k: walked)
    found = flash_ram.silicon_for(str(tmp_path), "E1M-AEN803")
    assert flash_ram.he_ap_for(found) == expected


def test_no_sdk_metadata_means_no_pin():
    from tan.commands import flash_ram

    assert flash_ram.silicon_for(None, "E1M-AEN803") is None


def test_the_real_loader_reports_the_silicon_from_the_same_walk(tmp_path, monkeypatch):
    import types

    from tan.commands import build_output

    (tmp_path / "metadata").mkdir()
    variant = {"order_code": "X", "alp_module_skus": ["S"],
               "sram_banks_kb": {n: k for n, k in E8_BANKS}}
    calls = []

    def walk(root, sku, **kw):
        calls.append(sku)
        return ("alif:ensemble:e8", "X", [variant], 5.5, [])

    monkeypatch.setattr(build_output, "read_sdk_som_and_soc", walk)
    out: list[str] = []
    flash_ram._load_apertures(types.SimpleNamespace(sdk_root=str(tmp_path), sku="S"), "m55_he", out)
    assert out == ["alif:ensemble:e8"] and calls == ["S"]


# ── J-Link's reset fallbacks (tan-cli#1610) ─────────────────────────────────

_PIN_FALLBACK = (
    "CPU may have not been reset (DHCSR.S_RESET_ST never gets set). Using fallback: Reset pin\n"
)
_UNDER_RESET = "Attach to CPU failed. Executing connect under reset.\n"
_BY_PIN = (
    "Reset: Reset device via reset pin\n"
    "Reset: VC_CORERESET did not halt CPU. (Debug logic also reset by reset pin?).\n"
)
_NO_CORE = "Could not find core in Coresight setup\nWARNING: CPU could not be halted\n"
#: The failed load of the script tan sent before #1610, ABRIDGED from the 2026-12-18 bench
#: log (tan on E1M-AEN803, JLinkExe V9.74, rc 1): the reset lines in their real order and
#: number, the AP scans between them left out.
ISSUE_1610_LOAD = (
    _connect_banner()
    + f"J-Link>halt\n{HALT_DUMP}"
    + "J-Link>loadbin /tmp/tan-ram-x/image.bin 0x0\n"
    + "'loadbin': Performing implicit reset & halt of MCU.\n"
    + "Reset: Reset device via AIRCR.SYSRESETREQ.\n"
    + "Reset: CPU may have not been reset (DHCSR.S_RESET_ST never gets set).\n"
    + "Reset: Using fallback: Reset pin.\n" + _BY_PIN + _UNDER_RESET + _NO_CORE
    + _BY_PIN + _UNDER_RESET + _NO_CORE
    + "Reset: Failed. Toggling reset pin and trying reset strategy again.\n" + _UNDER_RESET
    + "Reset: SYSRESETREQ has confused core.\n" + _UNDER_RESET
    + "Reset: Using fallback: VECTRESET.\nReset: VECTRESET has confused core.\n"
    + "Reset: Using fallback: Reset pin.\n" + _BY_PIN + _UNDER_RESET + _NO_CORE
    + _BY_PIN + _UNDER_RESET + _NO_CORE
    + "****** Error: Failed to halt CPU.\n"
    + "Downloading file [/tmp/tan-ram-x/image.bin]...\nWriting target memory failed.\n"
    + "\nScript processing completed.\n"
)
#: The wrapper's stderr in the same run (its last lines).
WRAPPER_STDERR = (
    "jlink-run: masking foreign root hub usb4 (enumeration-stall guard)\n"
    "jlink-run: target 3-4.1 -> /dev/bus/usb/003/004\n"
)


def _failing_load(monkeypatch, *, stdout=ISSUE_1610_LOAD, stderr=WRAPPER_STDERR):
    jl = FakeJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        if jl.kind(script) == "load":
            return Spawned(stdout=stdout, stderr=stderr, returncode=1)
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    return jl


def test_a_failed_load_reports_the_jlink_lines_with_counts_then_the_stderr_tail(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _failing_load(monkeypatch)
    rc, data, issues, lines, _s = _run(tmp_path)
    assert rc == 1
    # The failure stays first; the fallback warning follows it.
    assert _codes(issues)[:2] == ["flash.ram-failed", "flash.ram-reset-fallback"]
    entry = data["entries"][0]
    assert entry["message"] == issues[0].message == (
        "ram_run[m55_he]: the load session failed: "
        "Reset: CPU may have not been reset (DHCSR.S_RESET_ST never gets set). | "
        "Reset: Using fallback: Reset pin. (x2) | "
        "Attach to CPU failed. Executing connect under reset. (x6) | "
        "Writing target memory failed. | "
        "jlink-run: masking foreign root hub usb4 (enumeration-stall guard) | "
        "jlink-run: target 3-4.1 -> /dev/bus/usb/003/004; "
        "the target was reset by J-Link's fallback (reset pin x5, connect under reset x6); "
        "the image was not started and RAM may be partly written."
        " The program on the board may still be halted, and `tan reset` starts it again."
    )
    assert entry["jlink"]["resetFailures"] == [
        "CPU could not be halted", "Could not find core", "SYSRESETREQ has confused core",
        "Failed to halt CPU", "Reset: Failed", "CPU may have not been reset",
    ]
    # 4 x `via reset pin` + 1 x `Toggling reset pin`; two fallbacks announced them.
    assert entry["jlink"]["resetFallbacks"] == {
        "resetPin": 5, "connectUnderReset": 6, "sessions": ["load"],
    }
    assert "loaded" not in entry["ram"] and "started" not in entry["ram"]
    warn = issues[1]
    assert warn.severity == "warning" and "nRESET" in warn.message
    assert "reset pin x5, connect under reset x6 (session: load)" in warn.message
    assert warn.message in lines
    assert "flash.jlink-reset-unconfirmed" not in _codes(issues)


def test_a_failed_load_without_stderr_does_not_repeat_the_explaining_lines(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _failing_load(monkeypatch, stderr="")
    _rc, data, _i, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert message.count("Writing target memory failed") == 1
    assert message.count("Attach to CPU failed") == 1


def test_a_failed_load_without_a_fallback_claims_no_reset(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    _failing_load(monkeypatch, stdout="Connecting...\n", stderr="probe is busy\n")
    rc, data, issues, _l, _s = _run(tmp_path)
    entry = data["entries"][0]
    assert rc == 1 and entry["message"] == (
        "ram_run[m55_he]: the load session failed: probe is busy. The program on the board may "
        "still be halted, and `tan reset` starts it again.")
    assert entry["jlink"]["resetFailures"] == []
    assert entry["jlink"]["resetFallbacks"] == {
        "resetPin": 0, "connectUnderReset": 0, "sessions": [],
    }
    assert "flash.ram-reset-fallback" not in _codes(issues)


def test_a_load_jlink_exits_zero_on_still_names_the_jlink_lines(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=ISSUE_1610_LOAD)
    rc, data, issues, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert rc == 1 and _codes(issues)[:2] == ["flash.ram-failed", "flash.ram-reset-fallback"]
    assert "Writing target memory failed. | cannot confirm the load" in message


@pytest.mark.parametrize("marker", [_PIN_FALLBACK, _UNDER_RESET, "Reset: Reset device via reset pin\n"])
def test_a_reset_in_the_load_session_fails_even_when_the_load_completed(tmp_path, monkeypatch, marker):
    """Nothing in the load session may reset the target, so a reset there is a failure."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace(
        "Downloading file...\n", "Downloading file...\n" + marker))
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1, (data, issues)
    assert _codes(issues)[:2] == ["flash.ram-failed", "flash.ram-reset-fallback"]
    message = data["entries"][0]["message"]
    assert "which must not reset the target" in message
    assert message.endswith("; the image is running in an untrusted state")
    ram = data["entries"][0]["ram"]
    assert ram["started"] is True and "loaded" not in ram


@pytest.mark.parametrize("line", [
    "'loadbin': Performing implicit reset & halt of MCU.",
    "Reset: ARMv8M core with Security Extension enabled detected. Switch to secure domain.",
    "Trying AIRCR.SYSRESETREQ",
    "Using VECTRESET",
    "CPU error (DHCSR.S_RESET_ST never gets set).",
    *ram_run.RAM_RUN_TROUBLE_MARKERS,
])
def test_any_reset_line_in_the_load_session_is_a_problem(line):
    """tan-cli#1610: not only the two fallbacks. The first two are from the failed bench log."""
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())
    assert ram_load_check.load_problem(CLEAN_LOAD, image) is None
    out = CLEAN_LOAD.replace("Downloading file...\n", f"{line}\nDownloading file...\n")
    assert f"must not reset the target: `{line}`" in ram_load_check.load_problem(out, image)


def test_loadbin_must_say_that_it_skipped_the_reset():
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())
    out = CLEAN_LOAD.replace("'loadbin': Skipping reset & halt of MCU before download.\n", "")
    assert "did not say `Skipping reset" in ram_load_check.load_problem(out, image)


#: The load session of the 2026-12-18 bench log t2-N-1 (3 of 3 good loads) from `halt` on:
#: FP registers left out, image path replaced. Its script did not have the writes of `_STACK`,
#: `_CORE` and `_XPSR`, which the log extra-20261218T200836Z has in the order used below.
BENCH_GOOD_LOAD = (
    "J-Link>halt\n"
    "PC = 00000ED2, CycleCnt = 00FC37A5\n"
    "XPSR = 61000000: APSR = nZCvq, EPSR = 01000000, IPSR = 000 (NoException)\n"
    "MSPLIM_S = 2003FE00, MSPLIM_NS = 00000000\n"
    "CONTROL_S  = 00, FAULTMASK_S  = 00, BASEPRI_S  = 00, PRIMASK_S  = 00\n"
    "J-Link>Regs\n"
    "XPSR = 61000000: APSR = nZCvq, EPSR = 01000000, IPSR = 000 (NoException)\n"
    "J-Link>WReg MSPLIM_S 0x00000000\nMSPLIM_S = 00000000\n"
    "J-Link>WReg PSPLIM_S 0x00000000\nPSPLIM_S = 00000000\n"
    "J-Link>RReg MSPLIM_S\nMSPLIM_S = 0x00000000\n"
    "J-Link>RReg PSPLIM_S\nPSPLIM_S = 0x00000000\n"
    + "".join(f"J-Link>w4 0x{a:08X} 0xFFFFFFFF\nWriting FFFFFFFF -> {a:08X}\n" for a in NVIC_WORDS)
    + "J-Link>loadbin /t/zephyr.bin 0x0, noreset\n"
    "'loadbin': Skipping reset & halt of MCU before download.\n"
    "Downloading file [/t/zephyr.bin]...\nO.K.\n"
    "J-Link>mem32 0x0, 0x2\n00000000 = 2000A2C8 000047ED \n"
    "J-Link>setpc 0x47EC\nJ-Link>go\nMemory map 'after startup completion point' is active\n"
    "J-Link>exit\n\nScript processing completed.\n"
)


def test_a_command_tan_sent_without_an_echo_is_a_problem():
    """The good bench loads never wrote CONTROL_S, so they do not prove today's script ran."""
    image = ram_run.RamImage(0, 0x47EC, 0x2000A2C8, 0x47ED, 64, None)
    assert "did not run `WReg CONTROL_S 0x00000000`" in ram_load_check.load_problem(
        with_halt(BENCH_GOOD_LOAD), image)
    stack = _STACK.format("2000A2C8")
    full = BENCH_GOOD_LOAD.replace("J-Link>w4 0xE000E180", stack + "J-Link>w4 0xE000E180")
    full = full.replace("J-Link>loadbin", _CORE + "J-Link>loadbin").replace("J-Link>go", _XPSR + "J-Link>go")
    full = with_checks(full, 0x47EC)
    assert ram_load_check.load_problem(full, image) is None
    for line in (*ram_run.takeover_lines(image), ram_run.XPSR_LINE):
        before, _, after = full.partition(f"J-Link>{line}\n")
        assert after
        gone = before + after.partition("\n")[2]  # the echo and its one-line answer
        assert f"did not run `{line}`" in ram_load_check.load_problem(gone, image)


_CHANGED = (
    "; the previous firmware was halted and its registers may have been changed, "
    "`tan reset` restores the board"
)


def test_the_target_state_follows_the_transcript():
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())

    def state(text):
        return ram_load_check.target_state(text, image)

    assert state("probe is busy\n") == ""
    assert state(CLEAN_LOAD) == "the image is running in an untrusted state"
    no_go = CLEAN_LOAD.replace("J-Link>go\n", "")
    assert state(no_go) == f"the image was not started and RAM may be partly written{_CHANGED}"
    # The script of that log had no register writes.
    assert state(ISSUE_1610_LOAD) == "the image was not started and RAM may be partly written"
    before_load = CLEAN_LOAD.partition("J-Link>loadbin")[0] + "Script processing completed.\n"
    assert state(before_load) == f"the image was not started{_CHANGED}"
    before_writes = CLEAN_LOAD.partition("J-Link>WReg")[0] + "Script processing completed.\n"
    assert state(before_writes) == "the image was not started"
    killed = CLEAN_LOAD.partition("J-Link>setpc")[0]
    assert state(killed) == (
        f"the transcript stops before the start and RAM may be partly written{_CHANGED}")
    killed_in_writes = CLEAN_LOAD.partition("J-Link>loadbin")[0]
    assert state(killed_in_writes) == f"the transcript stops before the start{_CHANGED}"
    killed_before_writes = CLEAN_LOAD.partition("J-Link>WReg")[0]
    assert state(killed_before_writes) == "the transcript stops before the start"
    maybe = "`go` was sent, so the core may be running in an untrusted state"
    assert state(CLEAN_LOAD.replace("O.K.\n", "Writing target memory failed.\nO.K.\n")) == maybe
    assert state(CLEAN_LOAD.replace("= 20003000 00000101", "= 20040000 00000B59")) == maybe
    assert state(CLEAN_LOAD.partition("J-Link>go\n")[0] + "J-Link>go\n") == maybe


_GO_CUT = CLEAN_LOAD.partition("J-Link>go\n")[0] + "J-Link>go\n"


@pytest.mark.parametrize("stdout,started", [
    (_GO_CUT, False),
    (_GO_CUT + "Memory map 'after startup completion point' is active\n", False),
    (_GO_CUT + "J-Link>exit\n", False),
    (_GO_CUT + "J-Link>mem32 0xE000EDF0, 0x1\n", False),
    (_GO_CUT + "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 05110001\n", True),
])
@pytest.mark.parametrize("stderr", ["", WRAPPER_STDERR])
def test_a_start_needs_an_answer_after_go_in_stdout(tmp_path, monkeypatch, stdout, started, stderr):
    """J-Link killed around `go`: only the value read after it proves the start."""
    _setup(tmp_path, monkeypatch)
    _failing_load(monkeypatch, stdout=stdout, stderr=stderr)
    rc, data, _i, _l, _s = _run(tmp_path)
    entry = data["entries"][0]
    assert rc == 1 and entry["ram"].get("started", False) is started
    assert entry["message"].endswith(
        "; the image is running in an untrusted state" if started
        else "; `go` was sent, so the core may be running in an untrusted state")


@pytest.mark.parametrize("success", [True, False])
def test_an_active_exception_is_named_before_another_failed_check(tmp_path, monkeypatch, success):
    """An exception can spoil the XPSR answer; the `tan reset` advice must still be there."""
    out = CLEAN_LOAD.replace("IPSR = 000 (NoException)", "IPSR = 00F (SysTick)").replace(
        "XPSR = 01000000\n", "XPSR = 0100000F\n")
    _setup(tmp_path, monkeypatch)
    if success:
        FakeJlink(monkeypatch, load_out=out)
    else:
        _failing_load(monkeypatch, stdout=out)
    rc, data, _i, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert rc == 1 and "did not confirm `WReg XPSR 0x01000000`: XPSR = 0100000F" in message
    assert message.index("IPSR = 00F") < message.index("`tan reset`") < message.index("did not confirm")


def test_the_load_script_is_the_one_the_bench_ran():
    """The sha256 is that of the script d870ffc40 generates for the blink image, before the
    three reads that prove the start (tan-cli#1703) and the one after `halt` (tan-cli#1743). A
    change here means that the recipe needs a new bench run."""
    image = ram_run.RamImage(0, 0x47EC, 0x2000A2C8, 0x47ED, 64, None)
    pre = ram_run.preamble(SERIAL, 4000, "Cortex-M55", ap_addr=ram_run.HE_AP_ADDR)
    script = ram_run.load_script(pre, "/t/image.bin", image)
    dhcsr = "mem32 0xE000EDF0, 0x1\n"
    script = script.replace(f"Regs\n{dhcsr}go\n{dhcsr}", "go\n", 1).replace(
        f"halt\n{dhcsr}", "halt\n", 1)
    assert "EDF0" not in script and hashlib.sha256(script.encode()).hexdigest() == (
        "9053f6c5c76a2893656c77a5cd9763e48984ce067d0758704dcd93d30458c0ed")


def _after_go(monkeypatch, dhcsr, **kw):
    return FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace(
        "E000EDF0 = 05110001", f"E000EDF0 = {dhcsr}"), **kw)


@pytest.mark.parametrize("dhcsr,core", [("05110001", "running"), ("01130003", "halted")])
def test_an_image_that_halts_right_after_the_start_warns(tmp_path, monkeypatch, dhcsr, core):
    """tan-cli#1703: a program may halt itself, so without --ram-console this is no failure."""
    _setup(tmp_path, monkeypatch)
    _after_go(monkeypatch, dhcsr)
    rc, data, issues, _l, _s = _run(tmp_path)
    entry = data["entries"][0]
    assert rc == 0
    assert entry["ram"]["loaded"] and entry["ram"]["coreAfterStart"] == core
    warned = [i for i in issues if i.code == "flash.ram-stopped-after-start"]
    if core == "running":
        assert "; running" in entry["message"] and not warned
        return
    assert "; started, then halted, so it is not running now" in entry["message"]
    [warning] = warned
    assert warning.severity == "warning" and warning.message == (
        "m55_he: the core halted right after the start, so the image is not running. If the "
        "program does not halt there itself, for example at a breakpoint, check that the image is "
        "built for this board, then run `tan reset` and try again.")


HALTED_ADVICE = (" If the program does not halt there itself, for example at a breakpoint, check "
                 "that the image is built for this board, then run `tan reset` and try again.")


@pytest.mark.parametrize("read_rc,tail", [(0, ""), (1, " The RAM console could not be read.")])
def test_a_halted_core_gives_no_console_result(tmp_path, monkeypatch, read_rc, tail):
    """The console still has `RESULT PASS`, which can be the text of the previous image."""
    _setup(tmp_path, monkeypatch)
    jl = _after_go(monkeypatch, "01130003", read_rc=read_rc)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed" and entry["message"].endswith(
        "The image was started, but the core stopped right after the start, so tan cannot tell "
        f"whether the console text is from this image.{HALTED_ADVICE}{tail}")
    assert _codes(issues)[0] == "flash.ram-failed"
    assert "flash.ram-stopped-after-start" not in _codes(issues)
    ram, console = entry["ram"], entry["ramConsole"]
    assert ram["loaded"] and ram["started"] and ram["coreAfterStart"] == "halted"
    assert not {"result", "resultLine"} & set(console) and jl.order[-1] == "read"
    assert ("RESULT PASS" in console.get("text", "")) == (read_rc == 0)


def test_a_halted_core_without_a_ram_console_in_the_image_fails_too(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, elf=make_elf())
    jl = _after_go(monkeypatch, "01130003")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and jl.order[-1] == "load"
    assert data["entries"][0]["message"].endswith(
        "The image was started, but the core stopped right after the start, and the image has no "
        f"RAM console to read.{HALTED_ADVICE}")


LOCKED_UP = ("The image was loaded and started, but the core locked up right after the start. "
             "Check that the image is built for this board, then run `tan reset` and try again.")


def test_a_core_that_locks_up_fails_the_run(tmp_path, monkeypatch):
    """The console still has `RESULT PASS`, which can be the text of the previous image."""
    _setup(tmp_path, monkeypatch)
    jl = _after_go(monkeypatch, "05190001")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert rc == 1 and entry["status"] == "failed" and entry["message"].endswith(
        f"{LOCKED_UP} The text in the RAM console can be from the previous image.")
    assert _codes(issues)[0] == "flash.ram-failed"
    assert "flash.ram-stopped-after-start" not in _codes(issues)
    assert entry["ram"]["loaded"] and entry["ram"]["started"]
    assert entry["ram"]["coreAfterStart"] == "locked-up"
    console = entry["ramConsole"]
    assert "RESULT PASS" in console["text"] and not {"result", "resultLine"} & set(console)
    assert jl.order[-1] == "read"


@pytest.mark.parametrize("console,tail", [
    (False, ""), (True, " The RAM console could not be read.")])
def test_a_core_that_locks_up_is_the_error_whatever_the_console_does(
        tmp_path, monkeypatch, console, tail):
    _setup(tmp_path, monkeypatch)
    _after_go(monkeypatch, "05190001", read_rc=1)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=console)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert data["entries"][0]["message"].endswith(LOCKED_UP + tail)


@pytest.mark.parametrize("dhcsr,words", [
    ("05190001", f"{LOCKED_UP} The RAM console is empty."),
    ("01130003", "The image was started, but the core stopped right after the start, and the RAM "
                 f"console is empty.{HALTED_ADVICE}")])
def test_an_empty_console_of_a_stopped_image_is_no_old_text(tmp_path, monkeypatch, dhcsr, words):
    """No text can be from the previous image then, and a longer --wait would not help."""
    _setup(tmp_path, monkeypatch)
    _after_go(monkeypatch, dhcsr, console=b"")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and data["entries"][0]["message"].endswith(words)
    assert _codes(issues)[0] == "flash.ram-failed"
    assert "flash.ram-console-empty" not in _codes(issues)


def test_a_core_that_was_reset_after_go_is_no_proven_start(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = _after_go(monkeypatch, "02110001")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    ram, message = data["entries"][0]["ram"], data["entries"][0]["message"]
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed" and jl.order[-1] == "load"
    assert "the core was reset after `go` (DHCSR = 0x02110001)" in message
    assert not {"started", "loaded", "coreAfterStart"} & set(ram)


def test_an_extra_line_after_go_is_told_when_the_values_prove_the_start(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace(
        "J-Link>go\n", "J-Link>go\nNo error detected.\n"))
    rc, data, issues, _l, _s = _run(tmp_path)
    entry = data["entries"][0]
    assert rc == 0, (data, issues)
    assert "; running (J-Link also printed after `go`: `No error detected.`)" in entry["message"]


def test_a_core_that_stays_halted_fails_the_run(tmp_path, monkeypatch):
    """J-Link reports no error, and a refusal in new words must not pass for a start."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 00130003"))
    rc, data, issues, _l, _s = _run(tmp_path)
    ram, message = data["entries"][0]["ram"], data["entries"][0]["message"]
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert "the core is still halted after `go` (DHCSR = 0x00130003)" in message
    assert not {"started", "loaded", "coreAfterStart"} & set(ram)


def test_a_failed_write_next_to_an_ok_fails_the_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace("O.K.\n", "Writing target memory failed.\nO.K.\n"))
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues) == ["flash.ram-failed"]
    assert "Writing target memory failed" in data["entries"][0]["message"]
    assert "started" not in data["entries"][0]["ram"]


def test_a_fallback_in_the_check_or_the_console_read_only_warns(tmp_path, monkeypatch):
    jl, (rc, data, issues, _l, _s) = _check_run(
        tmp_path, monkeypatch, _UNDER_RESET + core_check_out())
    assert rc == 0, (data, issues)
    assert data["entries"][0]["jlink"]["resetFallbacks"]["sessions"] == ["coreCheck"]
    assert "flash.ram-reset-fallback" in _codes(issues)
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    real = jl._spawn

    def spawn(argv, script, *a, **kw):
        out = real(argv, script, *a, **kw)
        if jl.kind(script) == "read":
            out.stdout = _UNDER_RESET + out.stdout
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    assert data["entries"][0]["jlink"]["resetFallbacks"]["sessions"] == ["consoleRead"]
    assert "flash.ram-reset-fallback" in _codes(issues)


# ── the load without a reset (tan-cli#1610) ─────────────────────────────────


@pytest.mark.parametrize(
    "ipsr,expected",
    [
        ("IPSR = 00F (SysTick)", "IPSR = 00F"),  # bench log over-stuck, 2026-12-18
        ("IPSR = 003 (HardFault)", "IPSR = 003"),
        ("IPSR = 15D (Interrupt)", "IPSR = 15D"),
        ("", "IPSR could not be read"),
    ],
)
def test_a_core_halted_in_an_exception_fails_the_run(tmp_path, monkeypatch, ipsr, expected):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace("IPSR = 000 (NoException)", ipsr))
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    message = data["entries"][0]["message"]
    assert expected in message and "untrusted state" in message and "`tan reset`" in message
    assert [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]  # no retry, no console read
    ram = data["entries"][0]["ram"]
    assert "loaded" not in ram and ram["started"] is True  # it runs, but is not trusted


def test_an_exception_in_a_session_that_never_started_the_image_says_so(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    cut = CLEAN_LOAD.replace("IPSR = 000 (NoException)", "IPSR = 003 (HardFault)").partition("O.K.\n")[0]
    _failing_load(monkeypatch, stdout=cut + "Writing target memory failed.\n\nScript processing completed.\n")
    rc, data, _i, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert rc == 1 and "IPSR = 003" in message and "running" not in message
    assert message.endswith(f"; the image was not started and RAM may be partly written{_CHANGED}")
    assert "started" not in data["entries"][0]["ram"]


def test_an_ipsr_printed_after_the_load_does_not_count():
    """Only the halt BEFORE `loadbin` says what the core was doing."""
    late = CLEAN_LOAD.replace("IPSR = 000 (NoException)", "").replace(
        "J-Link>exit\n", "J-Link>Regs\nIPSR = 000 (NoException)\nJ-Link>exit\n")
    assert "could not be read" in ram_load_check.exception_problem(late)


@pytest.mark.parametrize(
    "answer,broken,named",
    [
        ("MSPLIM_S = 00000000\n", "Unknown register\n", "`WReg MSPLIM_S 0x00000000`: Unknown register"),
        ("PSPLIM_S = 0x00000000\n", "PSPLIM_S = 0x20009D88\n", "`RReg PSPLIM_S`"),
        ("MSP_S = 20003000\n", "", "`WReg MSP_S 0x20003000`: no output"),
        ("Writing FFFFFFFF -> E000E1BC\n", "Could not write memory.\n", "`w4 0xE000E1BC 0xFFFFFFFF`"),
        ("Writing 0A000000 -> E000ED04\n", "", "`w4 0xE000ED04 0x0A000000`: no output"),
        ("XPSR = 01000000\n", "XPSR = 00000000\n", "`WReg XPSR 0x01000000`: XPSR = 00000000"),
        ("00000000 = 20003000 00000101 \n", "00000000 = 20040000 00000B59 \n", "vector table read back"),
        ("00000000 = 20003000 00000101 \n", "Could not read memory.\n", "vector table read back"),
    ],
)
def test_a_write_or_read_back_that_is_not_confirmed_fails(tmp_path, monkeypatch, answer, broken, named):
    out = CLEAN_LOAD.replace(answer, broken)
    assert out != CLEAN_LOAD
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=out)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues) == ["flash.ram-failed"]
    message = data["entries"][0]["message"]
    ending = (
        "; `go` was sent, so the core may be running in an untrusted state"
        if "vector table" in named else "; the image is running in an untrusted state"
    )
    assert named in message and message.endswith(ending)
    assert data["entries"][0]["ram"]["started"] is True


def test_a_short_register_answer_is_still_the_value():
    """J-Link prints CONTROL as two digits in its register dump."""
    short = CLEAN_LOAD.replace("CONTROL_S = 00000000\n", "CONTROL_S = 00\n")
    image = ram_run.plan_ram_image(ram_run.parse_elf(make_elf()), make_bin())
    assert short != CLEAN_LOAD and ram_load_check.takeover_problem(short, image) is None


def test_a_session_stopped_at_a_rejected_write_names_the_write(tmp_path, monkeypatch):
    """`-ExitOnError 1` stops Commander there and exits 1; the wrapper's stderr says nothing."""
    _setup(tmp_path, monkeypatch)
    cut = CLEAN_LOAD.partition("J-Link>WReg CONTROL_S")[0]
    _failing_load(monkeypatch, stdout=cut + (
        "J-Link>WReg CONTROL_S 0x00000000\nERROR: refused\n\nScript processing completed.\n"))
    rc, data, _i, _l, _s = _run(tmp_path)
    message = data["entries"][0]["message"]
    assert rc == 1 and message.endswith(f"; the image was not started{_CHANGED}")
    assert "did not confirm `WReg CONTROL_S 0x00000000`: ERROR: refused" in message


def test_every_ram_session_inhibits_connect_retries_before_the_pin(tmp_path, monkeypatch):
    """tan-cli#1661: every session with a `connect`, and always after `SelectEmuBySN` (ahead of
    it the setting has no effect) and before the access-port pin and `connect`. The DPIDR
    preflight has no `connect`, so it needs none of them (tan-cli#1693)."""
    _setup(tmp_path, monkeypatch, manifest=_manifest(
        "{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}"))
    monkeypatch.setattr(flash_ram, "he_ap_for", lambda _silicon: ram_run.HE_AP_ADDR)
    jl = FakeJlink(monkeypatch, emulators=[SERIAL])
    rc, *_ = _run(tmp_path, ram_console=True, probe_usb_path="3-4.3",
                  enumerate_probes=lambda: [JLinkProbe("3-4.3", SERIAL)])
    sessions = {jl.kind(s): s.splitlines() for s in jl.scripts if jl.kind(s) != "list"}
    assert rc == 0 and list(sessions) == ["preflight", "check", "halt", "load", "read"]
    assert sessions.pop("preflight") == [
        f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000", "SWDSelect", "SWDReadDP 0", "exit"]
    for kind, lines in sessions.items():
        assert lines.count("exec InhibitConnectRetries = 1") == 1, kind
        at = lines.index("exec InhibitConnectRetries = 1")
        pins = [i for i, ln in enumerate(lines) if "CORESIGHT" in ln]
        assert len(pins) == 2, kind
        assert lines.index(f"SelectEmuBySN {SERIAL}") < at < min([*pins, lines.index("connect")]), kind
    pre = ram_run.preamble(SERIAL, 4000, "Cortex-M55", ap_addr=ram_run.HE_AP_ADDR)
    assert pre == [
        f"SelectEmuBySN {SERIAL}", "si SWD", "speed 4000", "device Cortex-M55",
        "exec InhibitConnectRetries = 1",
        "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000",
        "exec CORESIGHT_SetIndexAHBAPToUse = 0", "connect",
    ]


def test_without_a_serial_the_inhibit_follows_si_swd(tmp_path, monkeypatch):
    """tan-cli#1661: this pins the order tan sends; it was not tested on hardware. A run without
    a selector names the only probe it found, in every session (tan-cli#1693)."""
    pre = ram_run.preamble(None, 4000, "Cortex-M55", ap_addr=ram_run.HE_AP_ADDR)
    assert pre == [
        "si SWD", "speed 4000", "device Cortex-M55", "exec InhibitConnectRetries = 1",
        "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000",
        "exec CORESIGHT_SetIndexAHBAPToUse = 0", "connect",
    ]
    _setup(tmp_path, monkeypatch, manifest=_manifest(
        "{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}"))
    jl = FakeJlink(monkeypatch)
    rc, *_ = _run(tmp_path)
    assert rc == 0 and [jl.kind(s) for s in jl.scripts] == ["preflight", "check", "halt", "load"]
    assert all(s.splitlines()[0] == f"SelectEmuBySN {SERIAL}" for s in jl.scripts)


def test_the_vector_table_read_is_not_a_watch_sample(tmp_path, monkeypatch):
    """The load session reads 0x0 before `go`; a watch on 0x0 must not report that read."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=CLEAN_LOAD.replace(
        "J-Link>exit\n", "J-Link>mem32 0x0, 0x2\n00000000 = 11111111 22222222 \nJ-Link>exit\n"))
    rc, data, issues, _l, _s = _run(tmp_path, ram_wait=0.0, ram_watch=("0x0:2",))
    assert rc == 0, (data, issues)
    assert [s["values"] for s in data["watch"]] == [["0x11111111", "0x22222222"]]


@pytest.mark.parametrize("attempts", [1, 2])
def test_a_fallback_in_the_core_check_is_reported_when_the_check_refuses(tmp_path, monkeypatch, attempts):
    """One attempt with `InhibitConnectRetries`, two without it (tan-cli#1661)."""
    _jl, (rc, data, issues, _l, _s) = _check_run(
        tmp_path, monkeypatch, _UNDER_RESET * attempts + "Cannot connect to target.\n")
    assert rc == 1 and _codes(issues)[:2] == [
        "flash.ram-core-unconfirmed", "flash.ram-reset-fallback"]
    assert data["entries"][0]["jlink"]["resetFallbacks"] == {
        "resetPin": 0, "connectUnderReset": attempts, "sessions": ["coreCheck"],
    }
    [warn] = [i for i in issues if i.code == "flash.ram-reset-fallback"]
    assert f"connect under reset x{attempts} (session: coreCheck)" in warn.message


def test_the_attach_marker_reads_both_jlink_wordings():
    for line in ("Failed to attach to CPU. Trying connect under reset.", _UNDER_RESET.strip()):
        assert jlink_output.attach_reset_marker(f"x\n  {line}\ny") == line
    assert jlink_output.attach_reset_marker(CLEAN_LOAD) is None
