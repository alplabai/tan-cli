# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1699: `tan flash --ram` of an image that uses memory outside the core's TCM, on a
board whose boot list may start a program on the A32 cores. No hardware: `FakeJlink` answers,
and the boot list comes from an invented MRAM (`tests.core.atoc_bytes`)."""
from __future__ import annotations

import json
import re
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from tan.commands import flash_cmd, flash_ram, flash_ram_memory, jlink_runner
from tan.commands.jlink_process import Spawned
from tan.core import jlink_session as js
from tan.core import ram_run
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_output import read
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, DONE, SERIAL, FakeJlink, _codes, _connect_banner, _manifest, _run, _setup, make_elf,
)
from tests.commands.test_model_device_live import invoke
from tests.core.atoc_bytes import ALP_HE, DEVICE, REGION, Prog, memory, package
from tests.core.jlink_crash_transcripts import PRE_TARGET_CRASH
from tests.core.jlink_pin import honour_pin
from tests.core.ram_elf import BANKS, elf
from tests.core.ram_fault_answers import USAGE_FAULT

STOP, UNKNOWN = "flash.ram-memory-used-by-a32", "flash.ram-a32-unknown"
BOOTLOAD = Prog(b"BOOTLOAD", 0x40, image=b"linux " * 9)
KERNEL = Prog(b"A32_APP", 0x01, image=b"kernel " * 9)
OUTSIDE = "memory outside the core's own ITCM and DTCM (SRAM0 0x02010000-0x0208FFFF)"
STOPPED = (
    f"ram_run[m55_he]: Nothing was loaded: this image uses {OUTSIDE}, where the A32 program in the "
    "boot list of this board (BOOTLOAD, normally Linux) can keep data. Build the image for ITCM and "
    "DTCM only, or flash a boot package without that program, restart the board and try again.")
CAUSE = (f". The image also uses {OUTSIDE}, so a program that runs on the A32 cores, for example "
         "Linux, is a possible cause.")
WARNED = (
    "This image uses {}, and tan cannot tell whether a program on the A32 cores, normally Linux, uses "
    "it too, because {}. If this board can run Linux, do not trust this run: restart the board and "
    "build the image for ITCM and DTCM only.")
SESSIONS = ["preflight", "check", "trailer", "bootList", "halt", "load"]
#: When the live list does not tell, tan reads it again behind the halt.
TWO_LISTS = [*SESSIONS[:-1], "bootListHalted", "load"]
HALT_PROOF = "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 00130003\n"
PIN = "exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000"
SRAM0_ELF = elf(sections=((0x02010000, 0x80000),))


def mram(*progs):
    data, _report = package(*progs)
    return memory(data, *progs)


class Board(FakeJlink):
    """`FakeJlink` with an MRAM. `tricks`: session -> `Spawned` that ends it."""

    def __init__(self, monkeypatch, mram_bytes, **kw):
        super().__init__(monkeypatch, **kw)
        self.mram, self.tricks = mram_bytes, {}

    def kind(self, script):
        if "savebin" in script:
            return "bootListHalted" if "\nhalt\n" in script else "bootList"
        return "trailer" if f"mem32 0x{REGION.end - 16:X}," in script else super().kind(script)

    def _spawn(self, argv, script, timeout, exe, **kw):
        kind = self.kind(script)
        if kind in self.tricks:
            self._record(argv, script, exe)
            return self.tricks[kind]
        if kind not in ("trailer", "bootList", "bootListHalted"):
            return super()._spawn(argv, script, timeout, exe, **kw)
        self._record(argv, script, exe)
        out = f"S/N: {SERIAL.lstrip('0')}\n{honour_pin(script, _connect_banner())}"
        for line in script.splitlines():
            if line.startswith("savebin"):
                path, at, size = re.fullmatch(r'savebin "?(.+?)"? 0x(\w+) 0x(\w+)', line).groups()
                Path(path).write_bytes(self._read(int(at, 16), int(size, 16)))
            elif line.startswith("mem32 0xE000EDF0"):
                out += HALT_PROOF
            elif line == "halt":
                out += "J-Link>halt\nOK\n"
            elif line.startswith("mem32"):
                at, count = (int(x.rstrip(","), 16) for x in line.split()[1:])
                words = struct.unpack(f"<{count}I", self._read(at, 4 * count))
                out += f"{at:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"
        return Spawned(stdout=out + DONE, returncode=0)

    def _read(self, address, size):
        return self.mram[address - REGION.mram_start :][:size]

    def sessions(self):
        return [self.kind(s) for s in self.scripts]


def setup(tmp_path, monkeypatch, image=SRAM0_ELF, *, preset=True, **kw):
    _setup(tmp_path, monkeypatch, elf=image, **kw)

    def apertures(_ctx, core, silicon_out=None):
        if silicon_out is not None:
            silicon_out.append("alif:ensemble:e8")
        return ram_run.apertures_for(core, BANKS)

    monkeypatch.setattr(flash_ram, "_load_apertures", apertures)
    monkeypatch.setattr(jlink_runner, "find_jlink", lambda *_a: JlinkBinary("JLinkExe", "path"))
    metadata = tmp_path / "sdk" / "metadata"
    (metadata / "e1m_modules").mkdir(parents=True)
    (metadata / "socs" / "alif" / "ensemble").mkdir(parents=True)
    (metadata / "socs" / "alif" / "ensemble" / "e8.json").write_text(json.dumps(
        {"cores": [{"id": "a32_cluster"}, {"id": "m55_he", "dtcm_global_base": 0x58800000}]}),
        encoding="utf-8")
    if preset:
        (metadata / "e1m_modules" / "S.yaml").write_text(
            "schema_version: 2\nsilicon: alif:ensemble:e8\nmemory_map:\n"
            f"  - {{ name: atoc, base: 0x{REGION.atoc_start:x}, size_kib: 32 }}\n"
            f"  - {{ name: mram_main, base: 0x{REGION.mram_start:x}, size_kib: 256 }}\n",
            encoding="utf-8")


def run(tmp_path, **kw):
    rc, data, issues, lines, _s = _run(tmp_path, enumerate_probes=lambda: None, **kw)
    entry = data["entries"][0]
    return rc, entry, issues, lines, data


def warning(issues):
    [found] = [i for i in issues if i.code == UNKNOWN]
    assert found.severity == "warning"
    return found.message


# ── the outcomes ────────────────────────────────────────────────────────────


def test_a_board_that_starts_an_a32_program_is_not_loaded(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, mram(DEVICE, ALP_HE, BOOTLOAD))
    rc, entry, issues, lines, _d = run(tmp_path)
    assert rc == 1 and entry["status"] == "failed" and entry["message"] == STOPPED
    assert [i.code for i in issues if i.severity == "error"] == [STOP]
    assert board.sessions() == SESSIONS[:-2]  # no halt and no load
    assert "loaded" not in entry["ram"] and any(STOPPED in line for line in lines)
    assert entry["ram"]["sharedMemory"] == {
        "ranges": [{"address": "0x02010000", "size": 0x80000}], "a32": "in-list",
        "bootListState": "ok", "reason": None,
        "programs": [{"name": "BOOTLOAD", "core": "A32_0", "start": "boot"}]}


def test_a_board_without_an_a32_program_is_loaded(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, mram(DEVICE, ALP_HE))
    rc, entry, issues, _l, data = run(tmp_path)
    assert rc == 0 and board.sessions() == SESSIONS and entry["ram"]["loaded"]
    assert not {STOP, UNKNOWN} & set(_codes(issues))
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"], shared["programs"]) == ("not-in-list", "ok", [])
    own = [a["session"] for a in data["connection"]["attempts"] if "before" not in a["session"]]
    assert own == ["preflight", "coreCheck", "trailer", "bootList", "haltCheck", "ram-load"]


def _broken(data):
    """One byte of the list's checksum."""
    return data[:-16] + bytes([data[-16] ^ 1]) + data[-15:]


GOOD = mram(DEVICE, ALP_HE)


@pytest.mark.parametrize("content,state,why", [
    (bytes(len(GOOD)), "empty",
     "the boot list of the board reads as empty, and a failed read can look the same"),
    (_broken(GOOD), "damaged", "the boot list of the board is damaged"),
    (mram(replace(DEVICE, pad=b"abcd")), "unknown-format",
     "the boot list of the board has a format that tan does not know"),
    (mram(DEVICE, replace(BOOTLOAD, flags=0x4F)), "ok",
     "the boot list of the board does not say which core runs BOOTLOAD"),
])
def test_a_list_that_does_not_tell_is_a_warning(tmp_path, monkeypatch, content, state, why):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, content)
    rc, entry, issues, lines, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == TWO_LISTS
    assert warning(issues) == WARNED.format(OUTSIDE, why)
    assert any(WARNED.format(OUTSIDE, why) in line for line in lines)
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", state) and shared["reason"]


@pytest.mark.parametrize("session", ["trailer", "bootList"])
def test_a_list_that_cannot_be_read_in_a_good_session_is_a_warning(tmp_path, monkeypatch, session):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    board.tricks[session] = Spawned(
        stdout=f"{ATTACHED}Could not read memory.\nCPU could not be halted\n{DONE}", returncode=0)
    board.tricks["bootListHalted"] = Spawned(
        stdout=(f"{honour_pin(PIN, ATTACHED)}J-Link>halt\n{HALT_PROOF}Could not read memory.\n"
                f"{HALT_PROOF}{DONE}"), returncode=0)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions()[-1] == "load" and entry["ram"]["loaded"]
    assert warning(issues) == WARNED.format(OUTSIDE, "the boot list of the board could not be read")
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", "unreadable")
    assert entry["jlink"]["resetFailures"] == ["CPU could not be halted"]  # of these sessions too


ATTACHED = f"S/N: {SERIAL.lstrip('0')}\n{_connect_banner()}"
FAILED = "ram_run[m55_he]: Nothing was loaded: the session that reads the boot list of the board failed"
RESET = ("ram_run[m55_he]: Nothing was loaded: J-Link reset the board while it connected ({}) to "
         f"read the boot list, so tan no longer knows what the board runs. {js.BOARD_WAS_RESET} "
         "Run the command again.")
MAY_RESET = RESET.format("reset pin x1").replace("J-Link reset", "J-Link may have reset").replace(
    js.BOARD_WAS_RESET, js.BOARD_MAY_BE_RESET)


@pytest.mark.parametrize("session", ["trailer", "bootList"])
@pytest.mark.parametrize("ending,said", [
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\nCould not find core in Coresight setup\n{DONE}", returncode=0),
     f"{FAILED}: J-Link found no core. Check the debug cable"),
    (Spawned(f"{ATTACHED}Using fallback: Reset pin\n{DONE}", returncode=0), MAY_RESET),
    (Spawned(f"{ATTACHED}Attach to CPU failed. Executing connect under reset.\n{DONE}", returncode=0),
     RESET.format("connect under reset x1")),
    (Spawned(ATTACHED, returncode=139), f"{FAILED}. The J-Link program crashed (exit 139). Run the command "
     "again"),
    (Spawned(ATTACHED, returncode=-9, timed_out=True, killed=True),
     f"{FAILED}. The J-Link program did not finish within "),
    (Spawned(f"{ATTACHED}Could not read memory.\n", returncode=1), f"{FAILED}: "),
    (Spawned("Cannot connect to target.\nAttach to CPU failed. Executing connect under reset.\n",
             returncode=1),
     RESET.format("connect under reset x1").replace("Run the", (
         "J-Link could not connect to the core either. Run the"))),
    # The endings below have exit status 0 and `Script processing completed.`
    (Spawned(f"Connecting to J-Link ...FAILED\n{DONE}", returncode=0),
     f"{FAILED}: J-Link reported `Connecting to J-Link ...FAILED`. "),
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\n{DONE}", returncode=0), f"{FAILED}: J-Link found no core. "),
    (Spawned(f"{ATTACHED}J-Link connection lost\n{DONE}", returncode=0),
     f"{FAILED}: J-Link reported `J-Link connection lost`. "),
    (Spawned(f"S/N: {SERIAL.lstrip('0')}\n{_connect_banner('0x00200000')}{DONE}", returncode=0),
     f"{FAILED}: J-Link attached to the M55-HP core. "),
], ids=["no-core", "reset-pin", "under-reset", "crash", "time-limit", "exit-1", "reset-and-no-core",
        "probe-not-opened", "no-banner", "connection-lost", "hp-core"])
def test_a_failed_session_loads_nothing(tmp_path, monkeypatch, session, ending, said):
    """After it the core check is no proof any more, and Linux may be starting."""
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    board.tricks[session] = ending
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and board.sessions()[-1] == session  # no load
    assert entry["message"].startswith(said) and "tan-boot-list" not in entry["message"]
    assert [i.code for i in issues if i.severity == "error"] == ["flash.ram-core-unconfirmed"]
    assert UNKNOWN not in _codes(issues)
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", "unreadable")


@pytest.mark.parametrize("content,names", [
    (_broken(mram(DEVICE, ALP_HE, BOOTLOAD)), ["BOOTLOAD"]),
    (_broken(mram(BOOTLOAD, KERNEL, ALP_HE)), ["BOOTLOAD", "A32_APP"]),
    (mram(replace(BOOTLOAD, version=0x01000001), ALP_HE), ["BOOTLOAD"]),
])
def test_a_refused_list_that_shows_an_a32_program_stops_the_run(tmp_path, monkeypatch, content, names):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, content)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and board.sessions() == SESSIONS[:-2]
    assert [i.code for i in issues if i.severity == "error"] == [STOP]
    assert f"({', '.join(names)}, normally Linux)" in entry["message"]
    shared = entry["ram"]["sharedMemory"]
    assert shared["a32"] == "in-list" and shared["bootListState"] in ("damaged", "unknown-format")
    assert [p["name"] for p in shared["programs"]] == names


def test_a_list_that_changed_during_the_read_and_shows_an_a32_program(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, mram(BOOTLOAD))
    trailer = f"{REGION.end - 16:08X} = 00000000 00000000 00000000 00000000\n"
    board.tricks["trailer"] = Spawned(f"{ATTACHED}{trailer}{DONE}", returncode=0)
    rc, _entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and STOP in _codes(issues) and "load" not in board.sessions()


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_a_recorded_good_session_proves_the_core(version):
    recorded = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts" / version / "connect.txt"
    assert flash_ram_memory.unproven_core(read(recorded.read_text(encoding="utf-8"))) is None


@pytest.mark.parametrize("text,warned", [
    (PRE_TARGET_CRASH.replace("600000000", SERIAL.lstrip("0")), False),
    (ATTACHED, True),  # the crash may have lost the echo of `loadbin`
])
def test_the_warning_is_left_out_only_when_nothing_was_loaded(tmp_path, monkeypatch, text, warned):
    setup(tmp_path, monkeypatch, preset=False)
    board = Board(monkeypatch, GOOD)
    board.tricks["load"] = Spawned(text, returncode=139)
    rc, entry, issues, _l, _d = run(tmp_path)
    # The halt check left the core halted, so tan lets it run when the load never reached it.
    assert rc == 1 and board.sessions()[-1] == ("load" if warned else "release")
    assert (UNKNOWN in _codes(issues)) == warned
    assert "A32" not in entry["message"]


@pytest.mark.parametrize("sent", [True, False])
def test_the_a32_is_a_cause_only_after_loadbin(tmp_path, monkeypatch, sent):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    load = 'J-Link>loadbin "x" 0x0, noreset\n' if sent else ""
    board.tricks["load"] = Spawned(f"{ATTACHED}{load}Something new.\n", returncode=1)
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and (CAUSE in entry["message"]) == sent
    assert ("A32" in entry["message"]) == sent


# ── memory that only `zephyr.dts` names (tan-cli#1734) ──────────────────────

RPC_DTS = (Path(__file__).parents[1] / "fixtures" / "zephyr_dts" / "aen803_m55_he_aen_alp_rpc.dts"
           ).read_text(encoding="utf-8")
SHM = [{"address": "0x02010000", "size": 0x10000}]
SHM_WORDS = OUTSIDE.replace("0x0208FFFF", "0x0201FFFF")
SOURCE = " The build's zephyr.dts names this memory (`zephyr,ipc-shm` or `memory-region`)."


def rpc_setup(tmp_path, monkeypatch, dts=RPC_DTS):
    """An image in the TCM only, as `aen-alp-rpc` is, with `dts` beside its ELF file."""
    setup(tmp_path, monkeypatch, elf())
    (tmp_path / "build" / "zephyr.dts").write_text(dts, encoding="utf-8")


def test_memory_that_only_the_devicetree_names_stops_the_run(tmp_path, monkeypatch):
    rpc_setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, mram(DEVICE, ALP_HE, BOOTLOAD))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and board.sessions() == SESSIONS[:-2]
    assert entry["message"] == (
        f"ram_run[m55_he]: Nothing was loaded: this image uses {SHM_WORDS}, where the A32 program in "
        f"the boot list of this board (BOOTLOAD, normally Linux) can keep data.{SOURCE} To run this "
        "image, flash a boot package without that program, restart the board and try again; if the "
        "program does not use this memory, take it out of the devicetree and build again.")
    assert [i.code for i in issues if i.severity == "error"] == [STOP]
    assert entry["ram"]["sharedMemory"]["ranges"] == SHM


def test_a_dry_run_shows_the_devicetree_ranges(tmp_path, monkeypatch):
    rpc_setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    rc, entry, _i, _l, _d = run(tmp_path, dry_run=True)
    assert rc == 0 and board.sessions() == []
    assert entry["ram"]["sharedMemory"]["ranges"] == SHM


def test_a_devicetree_without_such_nodes_changes_nothing(tmp_path, monkeypatch):
    rpc_setup(tmp_path, monkeypatch, "/dts-v1/;\n/ { chosen { }; };\n")
    board = Board(monkeypatch, mram(DEVICE, ALP_HE, BOOTLOAD))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "halt", "load"]
    assert not {STOP, UNKNOWN} & set(_codes(issues))
    assert entry["ram"]["sharedMemory"]["a32"] == "not-read"


@pytest.mark.parametrize("make,why", [
    (lambda p: p.write_text("junk"), "it does not start with /dts-v1/"),
    (lambda p: p.mkdir(), "it is not a file of a usable size"),
    (lambda p: p.write_bytes(b"\xff\xfe" * 100), "it does not start with /dts-v1/"),
])
def test_a_devicetree_that_cannot_be_used_is_a_warning(tmp_path, monkeypatch, make, why):
    setup(tmp_path, monkeypatch, elf())
    make(tmp_path / "build" / "zephyr.dts")
    board = Board(monkeypatch, mram(DEVICE, ALP_HE, BOOTLOAD))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "halt", "load"]
    assert warning(issues) == (
        "tan cannot tell which memory this image uses, because the zephyr.dts of the build cannot be "
        f"used: {why}. If this board can run Linux, do not trust this run: restart the board and build "
        "the image again.")
    assert entry["ram"]["sharedMemory"]["a32"] == "unknown"


def test_an_elf_without_a_section_table_is_a_warning(tmp_path, monkeypatch):
    data = bytearray(elf())
    struct.pack_into("<I", data, 32, 0)
    struct.pack_into("<H", data, 48, 0)
    setup(tmp_path, monkeypatch, bytes(data))
    board = Board(monkeypatch, GOOD)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "halt", "load"]
    assert warning(issues) == (
        "tan cannot tell which memory this image uses, because its ELF file has no section table. If "
        "this board can run Linux, do not trust this run: restart the board and build the image again "
        "with its section table.")
    shared = entry["ram"]["sharedMemory"]
    assert (shared["ranges"], shared["a32"]) == ([], "unknown")
    assert shared["reason"] == "its ELF file has no section table"


def test_a_model_run_on_the_device_stops_too(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, manifest=_manifest().replace("zephyr_west_flash", "ram_run_only"))
    (tmp_path / "board.yaml").write_text("som: {sku: S}\n", encoding="utf-8")
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: None)
    board = Board(monkeypatch, mram(DEVICE, BOOTLOAD))
    code, doc = invoke("run", "--device", "--confirm", "--project", str(tmp_path), "--core", "m55_he",
                       "--sdk-root", str(tmp_path / "sdk"))
    assert code == 1 and "load" not in board.sessions(), doc
    [error] = [i for i in doc["issues"] if i["severity"] == "error"]
    assert (error["code"], error["message"]) == (STOP, STOPPED)


def test_without_the_metadata_nothing_is_read(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, preset=False)
    board = Board(monkeypatch, GOOD)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "halt", "load"]
    assert warning(issues) == WARNED.format(
        OUTSIDE, "the alp-sdk metadata does not say where the board keeps its boot list")
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", None)
    assert shared["reason"] == "there is no usable alp-sdk metadata for S"


@pytest.mark.parametrize("session", ["trailer", "bootList"])
def test_another_chip_in_the_boot_list_session_stops_the_run(tmp_path, monkeypatch, session):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    board.tricks[session] = Spawned(
        stdout=f"S/N: {SERIAL.lstrip('0')}\nFound SW-DP with ID 0x0BE12477\n{DONE}", returncode=0)
    rc, entry, _i, _l, data = run(tmp_path)
    assert rc == 1 and board.sessions()[-1] == session
    assert "Nothing was loaded. [" in entry["message"] and data["connection"]["cause"] == "wrong-chip"


# ── nothing changes for an image in the TCM ─────────────────────────────────


def test_an_image_in_the_tcm_reads_no_boot_list(tmp_path, monkeypatch):
    """Also with the DTCM at its global address, which the SoC metadata gives."""
    setup(tmp_path, monkeypatch, elf(sections=((0x20000000, 0x40000), (0x58800000, 0x40000))))
    board = Board(monkeypatch, mram(BOOTLOAD))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "halt", "load"]
    assert not {STOP, UNKNOWN} & set(_codes(issues))
    assert entry["ram"]["sharedMemory"] == {
        "ranges": [], "a32": "not-read", "bootListState": None, "programs": [], "reason": None}


# ── runs that must not touch the board ──────────────────────────────────────


@pytest.mark.parametrize("kw,status", [
    ({"dry_run": True}, "ok"), ({"dry_run": True, "confirm_flag": False}, "ok"),
    ({"confirm_flag": False}, "planned"),
])
def test_a_preview_starts_nothing(tmp_path, monkeypatch, kw, status):
    setup(tmp_path, monkeypatch)
    monkeypatch.delenv("ALP_FLASH_FORCE", raising=False)
    board = Board(monkeypatch, mram(BOOTLOAD))
    _rc, entry, issues, _l, _d = run(tmp_path, **kw)
    assert entry["status"] == status and board.order == []
    assert not {STOP, UNKNOWN} & set(_codes(issues))
    assert (f"; the image uses {OUTSIDE}, so tan reads the board's boot list before it loads"
            in entry["message"])
    assert entry["ram"]["sharedMemory"] == {
        "ranges": [{"address": "0x02010000", "size": 0x80000}], "a32": "not-read",
        "bootListState": None, "programs": [], "reason": None}


def test_no_consent_passes_the_stop(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, manifest=_manifest("{jlink_flash_device: PART, confirm: true}"))
    monkeypatch.setenv("ALP_FLASH_FORCE", "1")
    board = Board(monkeypatch, mram(BOOTLOAD))
    rc, _entry, issues, _l, _d = run(tmp_path, assume_he=True)
    assert rc == 1 and STOP in _codes(issues) and "load" not in board.sessions()


# ── a run that fails after the load ─────────────────────────────────────────

CONSOLE = {"ram_console_buf": (0x20001000, 0x40)}


def _with_console(shared):
    """`make_elf` has the console symbol; the segment is in SRAM0 or in the DTCM."""
    data = bytearray(make_elf(symbols=CONSOLE, extra_segments=((0x02010000 if shared else 0x20002000, 0),)))
    struct.pack_into("<I", data, 52 + 32 + 20, 0x80000 if shared else 0x100)  # its p_memsz
    return bytes(data)


@pytest.mark.parametrize("shared", [True, False])
@pytest.mark.parametrize("kw,start", [
    ({"core": USAGE_FAULT}, "ram_run[m55_he]: The program was loaded and started, but then it crashed"),
    ({"console": b"RESULT FAIL: 1\n"}, "ram_run[m55_he]: the image was loaded and ran, but its RAM console"),
])
def test_a_failed_program_names_the_a32_as_a_possible_cause(tmp_path, monkeypatch, kw, start, shared):
    setup(tmp_path, monkeypatch, _with_console(shared))
    Board(monkeypatch, GOOD, **kw)
    rc, entry, _i, _l, _d = run(tmp_path, ram_console=True)
    assert rc == 1 and entry["message"].startswith(start)
    assert entry["message"].endswith(CAUSE) == shared
    assert ("A32" in entry["message"]) == shared


@pytest.mark.parametrize("shared", [True, False])
def test_a_load_that_does_not_read_back_names_it_too(tmp_path, monkeypatch, shared):
    setup(tmp_path, monkeypatch, _with_console(shared))
    Board(monkeypatch, GOOD, load_out=CLEAN_LOAD.replace(
        "00000000 = 20003000 00000101", "00000000 = 11111111 22222222"))
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and "the load session failed" in entry["message"]
    assert entry["message"].endswith(CAUSE) == shared


def test_a_j_link_crash_does_not_blame_the_a32(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    board.tricks["load"] = Spawned(stdout=_connect_banner(), returncode=139)
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and "crashed" in entry["message"] and "A32" not in entry["message"]


@pytest.mark.parametrize("line,said", [
    ("Attach to CPU failed. Executing connect under reset.\n",
     " J-Link reset the board in the core check, so Linux may just be starting."),
    ("Using fallback: Reset pin\n",
     " J-Link may have reset the board in the core check, so Linux may just be starting."),
    ("", ""),
])
def test_after_a_reset_in_the_core_check_linux_may_just_be_starting(
        tmp_path, monkeypatch, line, said):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, bytes(len(GOOD)))
    board.tricks["check"] = Spawned(
        f"{honour_pin(PIN, ATTACHED)}{line}{DONE}", returncode=0)
    rc, _e, issues, _l, _d = run(tmp_path)
    assert rc == 0 and warning(issues) == WARNED.format(
        OUTSIDE, "the boot list of the board reads as empty, and a failed read can look the same"
    ) + said
