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

from tan.commands import flash_ram, jlink_runner
from tan.commands.jlink_process import Spawned
from tan.core import ram_run
from tan.core.jlink_binary import JlinkBinary
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, DONE, SERIAL, FakeJlink, _codes, _connect_banner, _manifest, _run, _setup, make_elf,
)
from tests.core.atoc_bytes import ALP_HE, DEVICE, REGION, Prog, memory, package
from tests.core.ram_elf import BANKS, elf
from tests.core.ram_fault_answers import USAGE_FAULT

STOP, UNKNOWN = "flash.ram-memory-used-by-a32", "flash.ram-a32-unknown"
BOOTLOAD = Prog(b"BOOTLOAD", 0x40, image=b"linux " * 9)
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
SESSIONS = ["preflight", "check", "trailer", "bootList", "load"]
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
            return "bootList"
        return "trailer" if f"mem32 0x{REGION.end - 16:X}," in script else super().kind(script)

    def _spawn(self, argv, script, timeout, exe, **kw):
        kind = self.kind(script)
        if kind in self.tricks:
            self._record(argv, script, exe)
            return self.tricks[kind]
        if kind not in ("trailer", "bootList"):
            return super()._spawn(argv, script, timeout, exe, **kw)
        self._record(argv, script, exe)
        out = f"S/N: {SERIAL.lstrip('0')}\n{_connect_banner()}"
        for line in script.splitlines():
            if line.startswith("savebin"):
                path, at, size = re.fullmatch(r'savebin "?(.+?)"? 0x(\w+) 0x(\w+)', line).groups()
                Path(path).write_bytes(self._read(int(at, 16), int(size, 16)))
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
    assert board.sessions() == SESSIONS[:-1]  # no load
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
    assert own == ["preflight", "coreCheck", "trailer", "bootList", "ram-load"]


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
    assert rc == 0 and board.sessions() == SESSIONS
    assert warning(issues) == WARNED.format(OUTSIDE, why)
    assert any(WARNED.format(OUTSIDE, why) in line for line in lines)
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", state) and shared["reason"]


@pytest.mark.parametrize("session", ["trailer", "bootList"])
def test_a_list_that_cannot_be_read_is_a_warning(tmp_path, monkeypatch, session):
    setup(tmp_path, monkeypatch)
    board = Board(monkeypatch, GOOD)
    board.tricks[session] = Spawned(
        stdout=f"S/N: {SERIAL.lstrip('0')}\n{_connect_banner()}Could not read memory.\n", returncode=1)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions()[-1] == "load" and entry["ram"]["loaded"]
    assert warning(issues) == WARNED.format(OUTSIDE, "the boot list of the board could not be read")
    shared = entry["ram"]["sharedMemory"]
    assert (shared["a32"], shared["bootListState"]) == ("unknown", "unreadable")
    assert [f["session"] for f in entry["jlink"]["failedSessions"]] == [session]


def test_without_the_metadata_nothing_is_read(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, preset=False)
    board = Board(monkeypatch, GOOD)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "load"]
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
    assert entry["message"].endswith("Nothing was loaded.") and data["connection"]["cause"] == "wrong-chip"


# ── nothing changes for an image in the TCM ─────────────────────────────────


def test_an_image_in_the_tcm_reads_no_boot_list(tmp_path, monkeypatch):
    """Also with the DTCM at its global address, which the SoC metadata gives."""
    setup(tmp_path, monkeypatch, elf(sections=((0x20000000, 0x40000), (0x58800000, 0x40000))))
    board = Board(monkeypatch, mram(BOOTLOAD))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and board.sessions() == ["preflight", "check", "load"]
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
