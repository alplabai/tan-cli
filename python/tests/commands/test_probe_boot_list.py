# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: `tan probe boot-list`.

No hardware and no J-Link program: `jlink_runner.spawn` answers from an invented MRAM
(`tests.core.atoc_bytes`), with recorded text (`fixtures/jlink_transcripts`) for failures."""
from __future__ import annotations

import json
import re
import struct
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, jlink_runner, probe_cmd
from tan.commands.jlink_process import Spawned
from tan.core import probe_plan as pp
from tan.core.atoc_table import parse_atoc
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_probe import JLinkProbe
from tan.core.ram_run import KEEP_HALTED
from tests.core.atoc_bytes import ALP_HE, ALP_HP, DEVICE, HE, REGION, Prog, memory, package

SERIAL = "000000000000"  # as in the recordings
PROBE, OTHER = JLinkProbe("3-4.2", SERIAL), JLinkProbe("3-4.1", "000999000001")
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts" / "V9.74"
DONE = "Script processing completed.\n"
SIZE = REGION.end - REGION.mram_start
SAMPLE, HEALTHY, LOCKUP, RESTARTED = "mem32 0xE000EDF0, 0x1", 0x01010001, 0x02190001, 0x03110001
TRAILER, ROW = REGION.end - 16, REGION.end - REGION.atoc_start
PRESET = """schema_version: 2
silicon: {silicon}
memory_map:
  - {{ name: atoc, base: 0x{atoc:x}, size_kib: {kib} }}
  - {{ name: mram_main, base: 0x80000000, size_kib: 256 }}
"""


def mram(*progs, **kw):
    data, _report = package(*progs, **kw)
    return memory(data, *progs)


GOOD = mram(DEVICE, ALP_HE, ALP_HP)
ADVICE = (
    "Run the command again to rule out a read error. If the result is the same, save the memory "
    "with `tan probe dump 0x80000000 0x40000 --out FILE`. Then write a complete package with all "
    "programs of this board. `tan flash` writes only the programs of your project, and others, for "
    "example Linux, would no longer start.")


class Board:
    """The board, its probe and J-Link. `tricks`: session -> `Spawned` that ends it, or a
    function that runs after the session's reads."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path, self.memory, self.dpidr = tmp_path, GOOD, "0x4C013477"
        self.probes, self.serials = [PROBE], [SERIAL]
        self.tricks: dict[str, object] = {}
        self.sent: list[str] = []
        self.short = 0
        self.dhcsr: dict[str, tuple[int, ...]] = {}  # session -> its answers, else a core that runs
        self.sdk = tmp_path / "sdk"
        (self.sdk / "scripts").mkdir(parents=True)
        (self.sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
        (self.sdk / "metadata" / "e1m_modules").mkdir(parents=True)
        self.preset("E1M-AEN801")
        self.preset("E1M-AEN803")
        self.preset("E1M-V2N101", silicon="renesas:rzv2n:n44")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(probe_cmd, "find_jlink", lambda *_a: JlinkBinary("JLinkExe", "path"))
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)
        monkeypatch.setattr(flash_cmd, "enumerate_jlinks", self._enumerate)

    def preset(self, sku, silicon="alif:ensemble:e8", atoc=REGION.atoc_start, kib=32):
        path = self.sdk / "metadata" / "e1m_modules" / f"{sku}.yaml"
        path.write_text(PRESET.format(silicon=silicon, atoc=atoc, kib=kib), encoding="utf-8")

    def manifest(self, sku, silicon=None):
        build = self.tmp_path / "build"
        build.mkdir(exist_ok=True)
        chip = f", silicon: '{silicon}'" if silicon else ""
        (build / "system-manifest.yaml").write_text(
            f"schema_version: 1\nhw_info: {{sku: {sku}{chip}}}\nslices: []\nhelper_mcus: []\n"
            "boot_order: []\n", encoding="utf-8")

    def _enumerate(self):
        if isinstance(self.probes, Exception):
            raise self.probes
        return self.probes

    def _spawn(self, argv, script, timeout, exe, **_kw):
        self.sent.append(script)
        name = ("listing" if "ShowEmuList" in script else "id" if "SWDReadDP" in script
                else "list" if "savebin" in script else "trailer")
        trick = self.tricks.get(name)
        if isinstance(trick, Spawned):
            return trick
        if name == "listing":
            return Spawned("".join(
                f"J-Link[{i}]: Connection: USB, Serial number: {s}, ProductName: J-Link\n"
                for i, s in enumerate(self.serials)), returncode=0)
        out = f"S/N: {SERIAL}\nVTref=1.780V\n"
        if name == "id":
            return Spawned(f"{out}Read DP register 0 = {self.dpidr}\n{DONE}", returncode=0)
        out += (f"Found SW-DP with ID {self.dpidr}\nAP[3] (APAddr 0x00300000): AHB-AP\n"
                "AP[3]: Core found\nCPUID register: 0x411FD220\n")
        states = list(self.dhcsr.get(name, (HEALTHY, HEALTHY)))
        for line in script.splitlines():
            if line == SAMPLE:
                out += f"E000EDF0 = {states.pop(0):08X}\n" if states else ""
            elif line.startswith("savebin"):
                path, at, size = re.fullmatch(r'savebin "?(.+?)"? 0x(\w+) 0x(\w+)', line).groups()
                data = self.read(int(at, 16), int(size, 16))
                Path(path).write_bytes(data[: len(data) - self.short])
                if callable(trick):
                    trick()
            elif line.startswith("mem32"):
                at, count = (int(x.rstrip(","), 16) for x in line.split()[1:])
                words = struct.unpack(f"<{count}I", self.read(at, 4 * count))
                out += f"{at:08X} = " + " ".join(f"{w:08X}" for w in words) + "\n"
        if name == "trailer" and callable(trick):
            trick()
        return Spawned(out + DONE, returncode=0)

    def read(self, address, size):
        assert REGION.mram_start <= address and address + size <= REGION.end, hex(address)
        return self.memory[address - REGION.mram_start :][:size]

    def run(self, core=None, serial=None, usb=None, sdk=True, **kw):
        return probe_cmd._run(
            "boot-list", None, None, core, str(self.tmp_path / "build"), serial, usb, None,
            str(self.tmp_path), enumerate_probes=self._enumerate,
            sdk_root=str(self.sdk) if sdk else str(self.tmp_path / "none"), **kw)

    def sessions(self):
        return [s for s in self.sent if "ShowEmuList" not in s]

    def saved(self):
        """`(address, length)` of every package read."""
        found = [re.search(r"savebin .* 0x(\w+) 0x(\w+)$", s, re.M) for s in self.sent]
        return [(int(m[1], 16), int(m[2], 16)) for m in found if m]


@pytest.fixture
def board(tmp_path, monkeypatch):
    return Board(tmp_path, monkeypatch)


def codes(issues):
    return [i.code for i in issues]


def refused(result, code, state="unreadable"):
    """An error with this code; its message, which the text output shows too."""
    rc, data, issues, lines = result
    assert rc == 1 and codes(issues) == [code], issues
    assert data["bootList"]["state"] == state and data["bootList"]["entries"] == []
    assert data["bootList"]["reason"]
    assert lines[0] == f"probe boot-list: {issues[0].message}"
    return issues[0].message


# ── the four results ────────────────────────────────────────────────────────


def test_a_list_with_programs(board):
    loaded = Prog(b"RAMAPP", 0x62, load=0x50000000)
    deferred = Prog(b"PEER", 0x163, load=0x58000000, image=b"peer " * 9)
    only = Prog(b"DATA", 0x23, load=0x58000000, image=b"data " * 9)
    off = Prog(b"OFF", 0x03, image=b"off " * 9)
    board.memory = mram(DEVICE, ALP_HE, loaded, deferred, only, off)
    rc, data, issues, lines = board.run()
    assert rc == 0 and issues == [] and data["writes"] is False
    by_name = {e["name"]: e for e in data["bootList"]["entries"]}
    text = {line.split(":")[0]: line for line in lines}
    assert text["ALP-HE"] == (
        "ALP-HE: core M55_HE, stored at 0x80010000 (480 bytes), runs from there, starts at boot")
    at = by_name["RAMAPP"]["address"]
    assert text["RAMAPP"] == (
        f"RAMAPP: core M55_HP, stored at {at} (480 bytes), is copied to 0x50000000 (the address "
        "as the secure enclave sees it) and runs there, starts at boot")
    assert text["PEER"].endswith(", another program starts it later")
    assert text["DATA"].endswith(", is only loaded, not started")
    assert text["OFF"].endswith(
        ", is not started by this list, but another program, such as a boot loader, can start it")
    assert by_name["OFF"]["runsInPlace"] is None and by_name["DATA"]["runsInPlace"] is False
    assert text["DEVICE"].startswith("DEVICE: device configuration, not a program, stored at ")
    assert lines[-2:] == [
        "The boot list names 2 programs to start at boot: ALP-HE, RAMAPP.",
        "tan found no damage, and the signatures of all entries are valid. Not checked: whether the "
        "chip accepts the signing key; the stored bytes of ALP-HE (outside the memory that tan read, "
        "compressed or encrypted)."]
    assert len(lines) == 8
    assert [by_name[n]["start"] for n in ("DEVICE", "ALP-HE", "PEER", "DATA", "OFF")] == [
        None, "boot", "deferred", "load-only", "none"]


def test_the_json_contract(board):
    rc, data, _i, _l = board.run()
    got = data["bootList"]
    assert rc == 0 and got["state"] == "ok"
    start = 0x80040000 - got["packageSize"]
    assert got == {
        "state": "ok", "reason": None,
        "region": {"address": "0x80038000", "end": "0x80040000"},
        "packageAddress": f"0x{start:08X}", "packageSize": got["packageSize"],
        "entries": got["entries"]}
    assert got["entries"][1] == {
        "name": "ALP-HE", "kind": "program", "core": "M55_HE", "version": "1.0.0",
        "start": "boot", "address": "0x80010000", "size": 480, "runsInPlace": True,
        "loadAddressSecureEnclave": None, "compressed": False, "encrypted": False,
        "flags": "0x43", "imageCheck": "not-checked", "signature": "valid"}
    device = got["entries"][0]
    assert device["kind"] == "device-configuration" and device["runsInPlace"] is None
    assert device["imageCheck"] == "match"  # it is stored inside the package


@pytest.mark.parametrize("fill", [b"\x00", b"\xff"])
def test_an_empty_list_is_a_success(board, fill):
    board.memory = fill * SIZE
    rc, data, issues, lines = board.run()
    assert rc == 0 and issues == [] and lines == [
        "The boot list is empty: its memory reads as blank. A failed read can look the same. If the "
        "list is really empty, the board starts no program from it."]
    assert data["bootList"]["state"] == "empty" and data["bootList"]["entries"] == []
    assert data["bootList"]["reason"] == (
        "the atoc region reads as blank, and a failed read can look the same")
    assert board.saved() == [(REGION.atoc_start, ROW)]


def test_a_list_without_a_started_program(board):
    board.memory = mram(DEVICE)
    rc, _d, _i, lines = board.run()
    assert rc == 0 and lines[1] == (
        "The boot list was read, but it names no program to start at boot.")


def test_a_damaged_list(board):
    data = bytearray(GOOD)
    data[-0x20] ^= 1  # in the last entry
    board.memory = bytes(data)
    message = refused(board.run(), "probe.boot-list-damaged", "damaged")
    assert message == f"The boot list is damaged: the checksum of the list is wrong. {ADVICE}"


@pytest.mark.parametrize("blank", [b"\x00", b"\xff"])
def test_old_bytes_above_a_blank_end_are_no_valid_list(board, blank):
    board.memory = GOOD[:-16] + blank * 16
    message = refused(board.run(), "probe.boot-list-damaged", "damaged")
    assert message == (
        "There is no valid boot list: the last 16 bytes of its memory, which say where the list "
        f"is, are blank, but there are other bytes before them. {ADVICE}")


def test_a_format_tan_does_not_know(board):
    board.memory = mram(DEVICE, ALP_HE, signature=b"OEMTOC02")
    message = refused(board.run(), "probe.boot-list-unknown-format", "unknown-format")
    assert "its format is new to tan, or the list is damaged" in message
    assert message.index("Run the command again") < message.index("update tan")
    assert "`tan probe dump 0x80038000 0x8000 --out FILE`" in message


def test_a_list_that_cannot_be_read(board):
    board.tricks["trailer"] = Spawned(
        f"S/N: {SERIAL}\nFound SW-DP with ID 0x4C013477\nCould not read memory.\n{DONE}", returncode=0)
    assert refused(board.run(), "probe.read-failed") == (
        "The boot list could not be read: J-Link could not read the memory at 0x8003FFF0. Check the "
        "debug cable and the board's power, then run the command again.")
    assert board.saved() == []


@pytest.mark.parametrize("session", ["trailer", "list"])
@pytest.mark.parametrize("rc", [0, 1])
def test_a_failed_read_of_an_attached_core_names_the_possible_reset(board, session, rc):
    """tan-cli#1749."""
    text = (RECORDED / "connect.txt").read_text(encoding="utf-8")
    board.tricks[session] = Spawned(
        text.replace(DONE, f"Could not read memory.\n\n{DONE}"), returncode=rc)
    assert pp.PORT_MAY_BE_STUCK in refused(board.run(), "probe.read-failed")


def bad_entry(board, state="damaged"):
    """A bad list whose own checksum is right: `(message, entries)`."""
    rc, data, issues, lines = board.run()
    got = data["bootList"]
    assert rc == 1 and codes(issues) == [f"probe.boot-list-{state}"] and got["state"] == state
    assert got["reason"] in issues[0].message
    assert lines[:2] == [f"probe boot-list: {issues[0].message}", "The list has these entries:"]
    names = [e["name"] for e in got["entries"]]
    assert names and [line.split(": ")[0] for line in lines[2 : 2 + len(names)]] == names
    return issues[0].message, got["entries"]


def damaged_entry(board, *progs):
    board.memory = mram(*progs)
    return bad_entry(board)


def in_certificates(name, offset, progs=(DEVICE, ALP_HE, ALP_HP)):
    """The MRAM with one wrong bit at `offset` in the certificates of the entry `name`."""
    data = bytearray(mram(*progs))
    entries = parse_atoc(bytes(data), REGION.mram_start, REGION).entries
    [start] = [e.object_address - REGION.mram_start for e in entries if e.name == name]
    data[start + offset] ^= 1
    return bytes(data)


def test_a_program_whose_stored_bytes_are_damaged(board):
    message, entries = damaged_entry(board, DEVICE, Prog(b"m55_he", 0x43, digest=b"\1" * 32))
    assert "damaged: m55_he: the stored bytes are not the signed ones. Run" in message
    assert [e["imageCheck"] for e in entries] == ["match", "mismatch"]


@pytest.mark.parametrize("offset", [
    16, 420, 456,  # first key certificate: modulus, another field, signature
    856, 1260, 1296,  # second key certificate
    1696, 2100, 2156,  # content certificate
])
def test_one_wrong_bit_in_the_certificates_of_one_entry(board, offset):
    """As on a real board with 150 wrong bytes in one certificate: the checksum of the list was
    right and both M55 cores stayed off."""
    board.memory = in_certificates("ALP-HP", offset)
    message, entries = bad_entry(board)
    assert message == (
        f"The boot list is damaged: ALP-HP: the signature of a certificate is not valid. {ADVICE}")
    assert [e["signature"] for e in entries] == ["valid", "valid", "invalid"]


def test_certificates_that_do_not_belong_together(board):
    message, entries = damaged_entry(board, DEVICE, replace(ALP_HE, broken_link=True))
    assert "damaged: ALP-HE: the certificates do not belong together. Run" in message
    assert [e["signature"] for e in entries] == ["valid", "invalid"]


def test_every_finding_is_named(board):
    message, _entries = damaged_entry(
        board, DEVICE, replace(ALP_HE, broken_link=True), Prog(b"m55_hp", 0x42, digest=b"\1" * 32))
    assert ("damaged: ALP-HE: the certificates do not belong together; m55_hp: the stored bytes are "
            "not the signed ones. Run") in message


def test_entries_signed_with_different_keys_are_not_damaged(board):
    board.memory = mram(DEVICE, replace(ALP_HE, key=b"other"), replace(ALP_HP, key_certs=0))
    rc, data, issues, lines = board.run()
    assert rc == 0 and issues == []
    assert [e["signature"] for e in data["bootList"]["entries"]] == ["valid"] * 3
    assert "Not checked: whether the chip accepts the signing key" in lines[-1]


@pytest.mark.parametrize("offset", [4, 840 + 12, 1680 + 12])
def test_an_unknown_certificate_header(board, offset):
    """The version of the first, the flags of the second and of the content certificate."""
    board.memory = in_certificates("ALP-HE", offset)
    message, entries = bad_entry(board, "unknown-format")
    assert "ALP-HE: a certificate has a header tan has not seen before. Run the command again" in message
    assert [e["signature"] for e in entries] == ["valid", "not-checked", "valid"]


def test_damage_counts_more_than_an_unknown_header(board):
    unknown = in_certificates("ALP-HE", 4)
    broken = bytearray(unknown)
    entries = parse_atoc(unknown, REGION.mram_start, REGION).entries
    broken[entries[2].object_address - REGION.mram_start + 16] ^= 1
    board.memory = bytes(broken)
    _message, entries = bad_entry(board)
    assert [e["signature"] for e in entries] == ["valid", "not-checked", "invalid"]


# ── the state of the core during the reads (tan-cli#1755) ───────────────────

DOUBTS = [
    ("trailer", (LOCKUP, HEALTHY), "is in lockup"), ("list", (HEALTHY, LOCKUP), "is in lockup"),
    ("list", (HEALTHY, RESTARTED), "restarted during the read"), ("trailer", (HEALTHY,), "did not show"),
]


@pytest.mark.parametrize("session,states,cause", DOUBTS)
def test_a_damaged_list_that_was_read_badly_is_no_reason_to_write_one(board, session, states, cause):
    data = bytearray(GOOD)
    data[-0x20] ^= 1
    board.memory, board.dhcsr[session] = bytes(data), states
    rc, data, issues, lines = board.run()
    assert rc == 1 and codes(issues) == ["probe.boot-list-damaged", "probe.read-unreliable"]
    assert [i.severity for i in issues] == ["error", "warning"]
    assert data["bootList"]["state"] == "damaged"
    said = issues[0].message
    assert "could not be read reliably" in said and cause in said and said in lines[0]
    assert "do not replace it because of this result" in said and "write a complete package" not in said
    assert ("--out FILE --halt --core m55_he`" in said) is (cause != "did not show")


@pytest.mark.parametrize("session,states,cause", DOUBTS)
@pytest.mark.parametrize("memory,state", [(GOOD, "ok"), (b"\0" * SIZE, "empty")])
def test_a_list_that_was_read_badly_keeps_its_result(board, session, states, cause, memory, state):
    board.memory, board.dhcsr[session] = memory, states
    rc, data, issues, lines = board.run()
    assert rc == 0 and codes(issues) == ["probe.read-unreliable"] and issues[0].severity == "warning"
    assert data["bootList"]["state"] == state and cause in issues[0].message
    assert lines[-1] == f"probe boot-list: {issues[0].message}"


def test_a_list_that_changed_while_the_core_restarted(board):
    board.tricks["trailer"] = lambda: setattr(board, "memory", mram(DEVICE))
    board.dhcsr["list"] = (HEALTHY, RESTARTED)
    rc, _d, issues, _ = board.run()
    assert rc == 1 and codes(issues) == ["probe.read-failed", "probe.read-unreliable"]


def test_an_old_reset_is_no_reason_to_doubt_the_list(board):
    board.dhcsr["trailer"] = (RESTARTED, HEALTHY)
    rc, data, issues, _ = board.run()
    assert rc == 0 and issues == []
    assert data["coreState"]["trailer"] == {"dhcsr": ["0x03110001", "0x01010001"], "reliable": True}


# ── what is read ────────────────────────────────────────────────────────────


def test_a_package_that_starts_far_below_the_row(board):
    big = Prog(b"m55_he", 0x43, image=b"large program " * 9000)
    board.memory = mram(DEVICE, big)
    rc, data, issues, _ = board.run()
    assert rc == 0 and issues == []
    [(address, length)] = board.saved()
    assert address < REGION.atoc_start - 0x10000 and address + length == REGION.end
    assert int(data["bootList"]["packageAddress"], 16) == address
    assert data["bootList"]["entries"][1]["imageCheck"] == "match"


@pytest.mark.parametrize("start,size", [
    (0x7FFF0000, 0x50000),  # below the MRAM, ends at its end
    (0x50000000, 0x30040000), (0x80030000, 0x8000), (0x80030000, 0x20000),
    (0xFFFFFFF0, 0x80040010), (REGION.end, 0), (0x12345678, 0x9ABCDEF0),
])
def test_a_trailer_that_points_outside_is_refused_not_read(board, start, size):
    board.memory = GOOD[:-8] + struct.pack("<2I", start, size)
    message = refused(board.run(), "probe.boot-list-damaged", "damaged")
    assert "the last 16 bytes do not describe a boot list" in message
    assert board.saved() == [(REGION.atoc_start, ROW)]


def test_three_sessions_and_only_reads(board):
    _rc, data, _i, _l = board.run()
    chip, trailer, both = board.sessions()
    assert list(data["scripts"]) == ["dpGate", "trailer", "bootList"]
    assert "connect" not in chip.split()
    last = f"mem32 0x{TRAILER:X}, 0x4"
    assert trailer.splitlines()[-6:] == ["connect", KEEP_HALTED, SAMPLE, last, SAMPLE, "exit"]
    assert both.splitlines()[-7] == "connect"
    end = both.splitlines()[-6:]
    assert end[:2] == [KEEP_HALTED, SAMPLE] and end[2].startswith("savebin ")
    assert end[3:] == [last, SAMPLE, "exit"]
    for script in (chip, trailer, both):
        assert not set(pp.script_verbs(script)) & (set(pp.FORBIDDEN_VERBS) - {"savebin"})
        assert f"SelectEmuBySN {SERIAL}" in script  # without a selector the listing chose it
    assert len(board.sent) == 6  # the probe check before each session
    assert not list(board.tmp_path.rglob("region.bin"))


# ── the two reads belong together ───────────────────────────────────────────

CHANGED = ("The boot list could not be read reliably: it changed while tan read it. Make sure that "
           "no program writes it, then run the command again.")


@pytest.mark.parametrize("when", ["trailer", "list"])
def test_a_list_that_changes_meanwhile(board, when):
    """After the first read, and after the package but before the last look at the trailer."""
    def change():
        board.memory = mram(DEVICE, replace(ALP_HE, version=0x01010000))

    board.tricks[when] = change
    assert refused(board.run(), "probe.read-failed") == CHANGED


@pytest.mark.parametrize("command,sessions", [("mem32", 2), ("savebin", 3)])
def test_another_chip_in_a_later_session(board, monkeypatch, command, sessions):
    """The chip ID is checked in each session, not only in the first."""
    def spawn(argv, script, *a, **kw):
        if command in script:
            board.dpidr = "0x0BE12477"
        return board._spawn(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    refused(board.run(), "probe.dpidr-mismatch")
    assert len(board.sessions()) == sessions


def test_a_short_file_is_not_decoded(board):
    board.short = 4
    assert "instead of" in refused(board.run(), "probe.read-failed")


# ── probe, power, J-Link: as every other verb ───────────────────────────────


def test_no_probe(board):
    board.probes = []
    rc, data, issues, _ = board.run(usb="3-4.2")
    assert rc == 1 and codes(issues) == ["flash.probe-not-found"] and board.sent == []
    assert data["connection"]["cause"] == "no-probe"


def test_several_probes_are_listed_and_none_is_chosen(board):
    board.probes, board.serials = [PROBE, OTHER], [SERIAL, OTHER.serial]
    rc, data, issues, _ = board.run()
    assert rc == 1 and codes(issues) == ["flash.probe-ambiguous"] and board.sessions() == []
    assert "3-4.1" in issues[0].message and "3-4.2" in issues[0].message
    assert data["connection"]["cause"] == "several-probes"


def test_another_chip_is_never_attached(board):
    board.dpidr = "0x0BE12477"
    message = refused(board.run(), "probe.dpidr-mismatch")
    assert len(board.sessions()) == 1 and message == (
        "The connected chip reports the ID 0x0BE12477, but tan expects 0x4C013477 (the ID of every E1M AEN "
        "board, and only those have this boot list). Check that an E1M AEN board is connected; if several "
        "boards are connected, choose the probe with --probe-serial, or on Linux with --probe-usb-path.")


@pytest.mark.parametrize("session,recording,rc,code,cause", [
    ("id", "no-power", 0, "probe.dpidr-unread", "no-target-power"),
    ("id", "probe-busy", 0, "probe.failed", "probe-busy"),
    ("trailer", "probe-busy", 0, "probe.read-failed", "probe-busy"),
    ("list", "probe-busy", 0, "probe.read-failed", "probe-busy"),
])
def test_recorded_failures(board, session, recording, rc, code, cause):
    text = (RECORDED / f"{recording}.txt").read_text(encoding="utf-8")
    board.tricks[session] = Spawned(text, returncode=rc)
    result = board.run()
    refused(result, code)
    assert result[1]["connection"]["cause"] == cause


@pytest.mark.parametrize("session,tries", [("id", 3), ("trailer", 1), ("list", 1)])
def test_a_crash(board, session, tries):
    """Only the session without `connect` is repeated after a crash of unknown place."""
    board.tricks[session] = Spawned("SEGGER J-Link Commander V9.74\nJ-Link>si SWD\n", returncode=139)
    result = board.run()
    rc, data, issues, _ = result
    assert rc == 1 and data["connection"]["cause"] == "jlink-crashed"
    assert data["bootList"]["state"] == "unreadable"
    assert sum(a["outcome"].startswith("crashed") for a in data["connection"]["attempts"]) == tries


# ── which board, before any J-Link start ────────────────────────────────────


@pytest.mark.parametrize("sku,silicon,sdk", [
    ("E1M-V2N101", None, True), ("E1M-V2N101", "renesas:rzv2n:n44", False)])
def test_a_build_for_another_board(board, sku, silicon, sdk):
    board.manifest(sku, silicon)
    rc, data, issues, _ = board.run(sdk=sdk)
    assert rc == 2 and codes(issues) == ["probe.board-unsupported"] and board.sent == []
    assert sku in issues[0].message and "E1M AEN" in issues[0].message and "bootList" not in data


@pytest.mark.parametrize("sku,sdk", [(None, False), ("E1M-AEN801", False), ("E1M-AEN999", True)])
def test_no_metadata_for_the_board(board, sku, sdk):
    if sku:
        board.manifest(sku, "alif:ensemble:e8")
    rc, _d, issues, _ = board.run(sdk=sdk)
    assert rc == 2 and codes(issues)[-1] == "probe.part-unresolved" and board.sent == []
    assert "--sdk-root" in issues[-1].message


def test_modules_that_differ_need_a_build(board):
    board.preset("E1M-AEN301", atoc=REGION.atoc_start - 0x8000, kib=64)
    rc, _d, issues, _ = board.run()
    assert rc == 2 and codes(issues) == ["probe.part-unresolved"] and board.sent == []
    assert "keep the boot list at different places" in issues[0].message
    board.manifest("E1M-AEN803")
    assert board.run()[0] == 0


def test_the_help_warns_first():
    text = " ".join((probe_cmd.probe.__doc__ or "").split())
    assert "`boot-list`: It can restart a board whose M55 cores are off." in text


def test_the_cli(board):
    args = ["probe", "boot-list", "--project", str(board.tmp_path), "--sdk-root", str(board.sdk)]
    done = CliRunner().invoke(app, [*args, "--format", "json"])
    doc = json.loads(done.stdout)
    assert done.exit_code == 0 and doc["ok"] is True and doc["data"]["verb"] == "boot-list"
    assert [e["name"] for e in doc["data"]["bootList"]["entries"]] == ["DEVICE", "ALP-HE", "ALP-HP"]
    assert "ALP-HE: core M55_HE" in CliRunner().invoke(app, args).stdout
    extra = CliRunner().invoke(app, [*args[:2], hex(HE), *args[2:], "--format", "json"])
    assert extra.exit_code == 2
    assert json.loads(extra.stdout)["issues"][0]["code"] == "probe.bad-argument"
