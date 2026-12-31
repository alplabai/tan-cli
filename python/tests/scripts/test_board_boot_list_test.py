# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_boot_list_test.py` (tan-cli#1712). The real `tan` runs in this process
against the simulated board and J-Link of the Flow D tests. A good board must pass, and every
planted fault must fail the run: a wrong "good" is the worst fault of this script."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import struct
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, flash_sector_guard, jlink_notes, jlink_runner, probe_cmd
from tan.commands.flash_old_records import Refused
from tan.commands.jlink_process import Spawned
from tan.core import atoc_table
from tan.core.atoc_region import AtocRegion
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_probe import JLinkProbe
from tan.core.setools import SignedSlot0
from tan.core.system_manifest import (
    SliceRunResult, overlay_run_results_raw, parse_system_manifest_raw,
    serialize_system_manifest_raw)
from tests.commands.conftest import (  # noqa: F401 -- fixtures
    _no_visible_jlinks, _own_flash_backup_store, _write_session_of_a_test_double)
from tests.commands.fake_board import SECTOR, Board
from tests.commands.flow_d_transcripts import starts
from tests.commands.test_flash_other_core import Resets
from tests.core import atoc_bytes
from tests.core.atoc_bytes import DEVICE, Prog, startable
from tests.core.jlink_pin import honour_pin

pytestmark = pytest.mark.skipif(sys.platform == "darwin", reason="the script does not run on macOS")

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_spec = importlib.util.spec_from_file_location(
    "board_boot_list_test", _SCRIPTS / "board_boot_list_test.py")
assert _spec and _spec.loader
sys.path.insert(0, str(_SCRIPTS))
blt = importlib.util.module_from_spec(_spec)
sys.modules["board_boot_list_test"] = blt
_spec.loader.exec_module(blt)
sys.path.remove(str(_SCRIPTS))
blj, brt = sys.modules["board_boot_list_judge"], blt.brt
ble = sys.modules["board_boot_list_end"]
#: Does this tan ask by itself? The bench stops an older one in its place.
ASKS = importlib.util.find_spec("tan.commands.flash_boot_question") is not None

CHIP, START, END = "0x4C013477", 0x80000000, 0x80080000
REGION = AtocRegion(START, 0x80078000, END)
HE_AT, HP_AT, LINUX_AT = 0x80010000, 0x80020000, 0x80030000
AREA, AREA_END = 0x80050000, 0x80060000
#: What tan's planner wrote for a project with both M55 cores; the parity tests keep it true.
PLANNED = (Path(__file__).resolve().parents[1] / "fixtures" / "planner_oracle" / "emits"
           / "examples" / "aen" / "aen-analog-validate" / "system-manifest.yaml")
MODULE = "E1M-AEN801.yaml"
#: The programs on the board. Linux's device tree is at the place of m55_he, as on a real board. The
#: programs of the other cores are inside the package and are copied to RAM.
LINUX = (replace(DEVICE, image=b"an older configuration " * 9),
         Prog(b"A32_DTB", 0x00, b"device tree " * 99, address=HE_AT),
         Prog(b"A32_APP", 0x40, b"linux " * 5000, address=LINUX_AT),
         Prog(b"HP_APP", 0x62, b"hp program " * 90, load=0x50000000),
         Prog(b"HE_APP", 0x63, b"he program " * 90, load=0x58000000))
PROBE = "V10.16 (Compiled)\nFirmware: J-Link V13 compiled Aug 26 2026 13:07:02\nS/N: 600000042\n"
READ_BANNER = (f"SEGGER J-Link Commander {PROBE}VTref=1.780V\nFound SW-DP with ID {CHIP}\n"
               "AP[3] (APAddr 0x00300000): AHB-AP\nAP[3]: Core found\nCPUID register: 0x411FD220\n")


SAMPLE, RUNNING, LOCKUP, HALTED = "mem32 0xE000EDF0, 0x1", 0x01010001, 0x02190001, 0x00130003


def _package(progs):
    old, atoc_bytes.REGION = atoc_bytes.REGION, REGION
    try:
        return atoc_bytes.package(*progs)
    finally:
        atoc_bytes.REGION = old


def _whole(*progs):
    data = bytearray(END - START)
    package = _package(progs)[0]
    data[-len(package):] = package
    for p in progs:
        if p.address is not None:
            data[p.address - START : p.address - START + len(p.image)] = p.image
    return bytes(data)


def _slice(manifest, core="m55_he"):
    return next(s for s in manifest["slices"] if s["core_id"] == core)


def _program(at, code):
    """The ELF and the `.bin` of a program at `at`, with the LOAD segments of a real Zephyr build:
    memory without content first, then the code, then data that runs in the DTCM."""
    data = b"initial data" * 8
    rows = [(0, 0x20000100, 0x20000100, 0, 0x6034), (0x118, at, at, len(code), len(code)),
            (0x118 + len(code), 0x20000000, at + len(code), len(data), len(data))]
    head = b"\x7fELF\x01\x01\x01" + bytes(9) + struct.pack(
        "<HHIIIIIHHHHHH", 2, 40, 1, at + 0x101, 52, 0, 0x5000400, 52, 32, len(rows), 40, 0, 0)
    head += b"".join(struct.pack("<8I", 1, *row, 7, 8) for row in rows)
    return head.ljust(0x118, b"\0") + code + data, code + data


class Bench:
    """`fault(n, envelope)` changes the JSON of flash `n`, counted over all flashes; `after(n)` runs
    after it. `memory(n, data)` changes what read-back `n` gives. `obeys` False: tan does not stop
    for its question. `needless`: the flash in which it stops without a reason. `refuses`: the
    flash that fails before it writes. `reset_fault(envelope)` is `fault` for `tan reset`.
    `dhcsr(n)`: what read `n` of that word gives. When the program that the HE core runs is
    replaced, the core crashes, and every read without a halt has wrong words until a reset that
    starts a program from that place, or the power cycle, as measured. `stays_halted()`: the core does
    not run on after a dump with a halt. `after_crash`: how many flashes came then.
    `said(text)` changes what J-Link prints in a `tan probe`, which starts it one or more times.
    `hp_crashes`: how many came after the program of m55_hp was replaced while it ran."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.board = tmp_path, Board()
        self.content = _whole(*LINUX)
        self.refuses, self.runs_slot, self.crashed, self.after_crash = 0, False, False, 0
        self.runs_hp, self.hp_crashed, self.hp_crashes = False, False, 0
        self.reset_fault = lambda _envelope: None
        monkeypatch.setattr(ble, "START_S", 0)
        for at in range(0, len(self.content), SECTOR):
            self.board.sectors[START + at] = bytearray(self.content[at : at + SECTOR])
        self.fault = self.after = self.memory = lambda *_a: None
        self.dhcsr, self.core_reads = lambda _n: RUNNING, 0
        self.stays_halted, self.said = lambda: False, lambda text: text
        self.commands, self.flashes, self.reads = [], 0, 0
        self.stopping, self.obeys, self.needless = False, True, 0
        save = flash_sector_guard.SectorGuard._save

        def stop_or_save(guard, *args, **kwargs):
            block = guard.boot_list._report["bootList"]
            if self.flashes + 1 == self.refuses:
                raise Refused(None, "no room for the record")
            asks = self.stopping and self.obeys and block["decision"]["verdict"] == "ask"
            if asks and not ASKS or self.flashes + 1 == self.needless:
                self.stopped = True
                raise Refused(None, "stopped")
            return save(guard, *args, **kwargs)

        monkeypatch.setattr(flash_sector_guard.SectorGuard, "_save", stop_or_save)
        starts = lambda: "M55_HP" in [e.core for e in blj.table_of(self.holds(), REGION).entries]  # noqa: E731
        self.link = Resets(
            monkeypatch, starts, board=self.board, after=self._banner, emulators=("600000042",))
        monkeypatch.setattr(jlink_runner, "spawn", self._probe)
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(jlink_notes, "_sleep", lambda _s: None)
        monkeypatch.setattr(probe_cmd, "find_jlink", lambda *_a: JlinkBinary(str(self.exe), "path"))
        monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [JLinkProbe("1-2", "600000042")])
        monkeypatch.setattr(flash_cmd, "sign_slot0", self._sign)
        monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)
        monkeypatch.setattr(brt, "run_program", self._tan)
        # tan keeps the 10 newest transcripts by name, and `-10` sorts before `-2`. Only here are
        # there more than 10 flashes in one second, so that tan would remove the newest one.
        monkeypatch.setattr(flash_cmd, "_LOG_KEEP", 1000)
        monkeypatch.setattr(brt.StopRequests, "install", lambda _self: None)
        monkeypatch.setattr(tempfile, "tempdir", str(self._folder("temp")))
        monkeypatch.setattr(atoc_bytes, "REGION", atoc_bytes.REGION)
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, str(self._folder("home")))
        monkeypatch.setenv("ALP_FLASH_REQUIRE_DPIDR", "1")
        for name in ("ALP_FLASH_FORCE", ble.PLACE_ENV):
            monkeypatch.delenv(name, raising=False)
        tools = self._folder("tools")
        self.exe = tools / ("JLinkExe.exe" if os.name == "nt" else "JLinkExe")
        for name in (self.exe.name, "app-gen-toc", "app-gen-toc.exe"):
            (tools / name).write_text("\x7fELF", encoding="utf-8")
            (tools / name).chmod(0o755)
        monkeypatch.setenv("PATH", str(tools))
        config = tools / "build" / "config"
        config.mkdir(parents=True)
        (config / "app-device-config.json").write_text('{"metadata": {"device": "PART"}}')
        monkeypatch.setenv("SETOOLS_DIR", str(tools))
        self._sdk()
        self.projects = [self._project(name) for name in ("one", "two")]
        (tmp_path / "reference.bin").write_bytes(self.content)

    def _folder(self, name):
        folder = self.tmp / name
        folder.mkdir(exist_ok=True)
        return folder

    def _sdk(self):
        folder = self.tmp / "sdk" / "metadata" / "e1m_modules"
        folder.mkdir(parents=True)
        (self.tmp / "sdk" / "scripts").mkdir()
        (self.tmp / "sdk" / "scripts" / "alp_project.py").write_text("")
        both = "m55_he, m55_hp"  # the rows and cores of the real file, with smaller places
        rows = [("mcuboot", START, 64, both), ("he_slot0", HE_AT, 64, "m55_he"),
                ("hp_slot0", HP_AT, 64, "m55_hp"), ("reserved", 0x80058000, 32, both),
                ("storage", 0x80060000, 96, "m55_he"), ("atoc", REGION.atoc_start, 32, both),
                ("mram_main", START, 512, f"a32_cluster, {both}"),
                ("sram_ipc", 0x023E0000, 64, both)]
        (folder / MODULE).write_text(
            "schema_version: 2\nsilicon: alif:ensemble:e8\nmemory_map:\n" + "".join(
                f"  - {{ name: {n}, base: 0x{base:x}, size_kib: {kib}, "
                f"accessible_from: [{core}] }}\n" for n, base, kib, core in rows))

    def _project(self, name):
        """What `tan build` leaves: the manifest of the planner, with the results that tan adds and
        in tan's own format. Only the place of m55_hp differs, because this memory is small. A real
        board.yaml without the Linux core gives that core as a `yocto` slice which was skipped."""
        build = self.tmp / name / "build"
        results = [SliceRunResult("a32_cluster", "skipped", reason="slice has no command")]
        manifest = parse_system_manifest_raw(PLANNED.read_text(encoding="utf-8"))
        _slice(manifest, "a32_cluster").update(
            os="yocto", flash_method="yocto_wic_to_sd_or_emmc", flash_args={"target": "x-a32"})
        for core, at in (("m55_he", HE_AT), ("m55_hp", HP_AT)):
            folder = build / f"{core}-zephyr" / "build"
            (folder / "zephyr").mkdir(parents=True)
            elf, data = _program(at, startable(at, f"{name} {core} ".encode() * 2000))  # more than one sector
            (folder / "zephyr" / "zephyr.elf").write_bytes(elf)  # first, as the linker does
            (folder / "zephyr" / "zephyr.bin").write_bytes(data)
            results.append(SliceRunResult(
                core, "ok", str(folder / "zephyr" / "zephyr.elf"), str(folder)))
            _slice(manifest, core)["flash_args"]["slot0_load_address"] = f"0x{at:08x}"
        overlay_run_results_raw(manifest, results)
        (build / "system-manifest.yaml").write_text(
            serialize_system_manifest_raw(manifest), encoding="utf-8")
        return str(build.parent)

    # -- the programs around tan --

    def _sign(self, _dir, _tool, artefact, entry, address, *, on_scratch=None, extra_slices=(),
              **_k):
        folder = Path(tempfile.mkdtemp())
        on_scratch(str(folder))
        slices = ((entry, artefact, address), *extra_slices)
        progs = [Prog(core.encode(), 0x43 if core == "m55_he" else 0x42, Path(path).read_bytes(),
                      address=int(at, 16)) for core, path, at in slices]
        data, said = _package((DEVICE, *progs))
        (folder / "AppTocPackage.bin").write_bytes(data)
        (folder / "app-package-map.txt").write_text("".join(
            f"0x0 0x20 32 APP TOC entry for {n} obj_address {at}\n" for n, at in said.entries)
            + f" - APP Package total size: {said.package_size} bytes\n")
        return SignedSlot0(str(folder / "AppTocPackage.bin"), hex(END - len(data)), len(data),
                           str(folder), said, None)

    def _banner(self, _n, script, _board, text):
        text = starts(text, (CHIP,)).replace("V10.16\n", PROBE, 1)
        return text.replace("J-Link>r\n", "J-Link>r\nReset delay: 0 ms\nReset type: PIN\n")

    def _probe(self, _argv, script, *_a, **_k):
        if "ShowEmuList" in script:
            return Spawned("J-Link[0]: Connection: USB, Serial number: 600000042, "
                           "ProductName: J-Link\n", returncode=0)
        lines, halted = script.splitlines(), False
        assert not {"halt", "r", "g", "reset"} & {*lines} and "loadbin" not in script
        runs = LOCKUP if self.crashed else RUNNING
        if lines.count(SAMPLE) == 1:  # `tan probe read` of this word
            self.core_reads += 1
            runs = self.dhcsr(self.core_reads)
        out = honour_pin(script, READ_BANNER)
        for line in lines:
            out += f"J-Link>{line}\n"
            if line in ("h", "go"):
                halted = line == "h" or self.stays_halted()
            elif line == SAMPLE:
                out += f"E000EDF0 = {HALTED if halted else runs:08X}\n"
            elif line.startswith("SWDReadDP"):
                out += f"Read DP register 0 = {CHIP}\n"
            elif found := re.fullmatch(r'savebin "?(.+?)"? 0x(\w+),? 0x(\w+)', line):
                self.reads += 1
                at, size = int(found[2], 16), int(found[3], 16)
                data = self.board.read(at, size)
                if self.crashed and not halted:
                    data = bytes(4) + data[4:]
                Path(found[1]).write_bytes(self.memory(self.reads, data) or data)
                out += f"Reading {size} bytes from addr 0x{at:08X} into file...O.K.\n"
        return Spawned(self.said(f"{out}Script processing completed.\n"), returncode=0)

    def _tan(self, argv, out, err, _limit, stop, *, writes=False, on_start=lambda _pid: None):
        on_start(1)
        args = argv[1:]
        self.commands.append(args)
        if args == ["--version"]:
            out.write_text("tan 0.9.0\n")
            return brt.Ended(0.1, 0)
        if not writes and stop.count >= 2:  # as `run_program` does it
            out.write_text("")
            return brt.Ended(0.1, stopped=True)
        flash = writes and args[0] == "flash"
        self.stopping = flash and blt.YES not in args
        if self.stopping and not (ASKS and self.obeys):
            args = [*args, blt.YES]
        self.stopped, slot = False, self.board.read(HE_AT, SECTOR)
        hp_slot = self.board.read(HP_AT, SECTOR)
        result = CliRunner().invoke(app, args)
        self.stopping = False
        text, code = result.stdout, result.exit_code
        if args[0] == "reset":
            envelope = json.loads(text)
            self.link.reset()  # `tan reset` has another way to J-Link
            self._start()
            code = self.reset_fault(envelope) or code
            text = json.dumps(envelope)
        if flash:
            self.flashes += 1
            self.after_crash += self.crashed
            self.hp_crashes += self.hp_crashed
            by_bench = self.stopped
            self.stopped |= f'"{blj.STOP_CODE}"' in text
            if "--no-reset" in args:
                self.hp_crashed |= self.runs_hp and self.board.read(HP_AT, SECTOR) != hp_slot
                self.crashed |= self.runs_slot and self.board.read(HE_AT, SECTOR) != slot
            elif not self.stopped:
                assert "--core" not in args  # else the reset must come after the last read-back
                self._start()
            envelope = json.loads(text)
            if by_bench:  # the code of a tan that asks
                envelope["issues"] = [
                    {**i, "code": blj.STOP_CODE if i["severity"] == "error" else i["code"]}
                    for i in envelope["issues"]]
            code = self.fault(self.flashes, envelope) or code
            text = json.dumps(envelope)
            self.after(self.flashes)
        out.write_text(text, encoding="utf-8")
        err.write_text(f"{result.exception!r}")
        return brt.Ended(0.1, code)

    def _start(self):
        """After a reset the programs in the list run."""
        names = blj.raw_names(self.holds(), REGION)
        self.runs_slot, self.runs_hp = "m55_he" in names, "m55_hp" in names
        self.crashed, self.hp_crashed = self.crashed and not self.runs_slot, False

    # -- the script, and the person at the bench --

    def power_cycle(self):
        self.link.reset()
        self.runs_slot = self.crashed = self.runs_hp = self.hp_crashed = False

    def run(self, *args, name="out"):
        out = self.tmp / name
        given = [part for p in self.projects for part in ("--project", p)]
        code = blt.main(["--tan", str(self.exe), "--sdk-root", str(self.tmp / "sdk"), *given,
                         "--output", str(out), *args])
        record = json.loads((out / "results.json").read_text(encoding="utf-8"))
        return code, record, (out / "summary.md").read_text(encoding="utf-8")

    def holds(self):
        return self.board.read(START, END - START)


BY_PROBE = ("--probe-serial", "600000042")
REAL = (*BY_PROBE, "--replace-programs", "--reference")
SPOT = ("--area", "0x80050000-0x80060000")
#: The first flashes of B5 (and B4) alone: a good list, a flash over it, a bad list, the first run.
FIRST_BAD = 4
#: The first flash of B2 with one program alone: after the preparation and two flashes of both.
ALONE = 4


@pytest.fixture
def bench(tmp_path, monkeypatch):
    return Bench(tmp_path, monkeypatch)


def _real(bench, *groups):
    return [*REAL, str(bench.tmp / "reference.bin"), *(p for g in groups for p in ("--group", g))]


def _area(*groups):
    return [*SPOT, *(p for g in groups or ("B5",) for p in ("--group", g))]


def _written(bench):
    """The 16 KiB sectors that J-Link wrote, and how often it wrote."""
    loads = [int(at, 16) for script in bench.link.scripts
             for at in re.findall(r"^loadbin .* 0x(\w+),", script, re.M)]
    return set(loads), sum("loadbin" in s for s in bench.link.scripts)


def _compare(bench, said, *more, name="compare"):
    """Run the command that the script printed, and maybe other options after it."""
    line = next(t for t in said.splitlines() if " --compare " in t)
    writes, out = _written(bench)[1], bench.tmp / name
    code = blt.main([*line.split()[2:], *more, "--output", str(out)])  # no spaces in these paths
    assert _written(bench)[1] == writes
    return code, (out / "summary.md").read_text(encoding="utf-8")


# ── a good board ────────────────────────────────────────────────────────────


def test_all_groups_on_a_good_board(bench, capsys):
    """This is the gate, and only the compare after it says PASS."""
    code, record, text = bench.run(*_real(bench), *SPOT)
    assert code == 4 and "OPEN: way back written and read back; compare still open" in text, text
    assert "PASS" not in text and bench.holds() == bench.content
    stages = [r["stage"] for r in record["runs"]]
    assert {name: stages.count(name) for name in blt.RUNS} == {
        "B1": 1, "B2": 4, "B3": 2, "B4": 2, "B5": 5}
    # With the real list: `+` wrote it.
    assert [f"{r['stage']} {r['number']}{'+' * bool(r['held'])}" for r in record["runs"]
            if r["kind"] != "dump"][-12:] == [
        "B3 1", "B3 2+", "start of B1, reset 1", "B1 1+", "B1, reset 1", "B2 1+", "B2 2+", "B2 3",
        "B2 4+", "B2, reset 4", "way back 1+", "way back 2+"]
    counted = [c for c in bench.commands if c[0] == "flash" and "--dry-run" not in c]
    assert [blt.YES in c for c in counted][-9:] == [
        False, True, False, False, False, False, True, True, True]
    assert not any("--confirm" in c for c in counted)
    assert not any("--ram" in c or "--raw" in c for c in bench.commands)
    assert _written(bench)[1] == 10 + 7 == len(counted) - (1 + 1 + 2 + 5)
    assert "or may have written | 7 in the real places, 10 in the area |" in text
    assert "in B2, B4 and B5 | runs: 8, halted: 0, not judged: 0 |" in text
    assert re.fullmatch(r"20\d\d-.*Z", record["startedAt"])
    # No flash had to stop a core that had crashed, and nothing touches the board after the last.
    assert bench.crashed and bench.after_crash == bench.hp_crashes == 0
    assert bench.commands[-1][0] == "flash" and "--no-reset" in bench.commands[-1]
    said = capsys.readouterr().out
    assert "cannot see data that no boot list names" in said and "wait 10 seconds" in said
    bench.power_cycle()
    code, text = _compare(bench, said)
    assert code == 0 and "Board boot list test: PASS" in text and blt.GATE not in text, text


def test_both_programs_are_flashed_two_times_in_a_row(bench):
    """Two programs on the board, and both again: only that shows a false question about them."""
    _code, record, _text = bench.run(*_real(bench, "B2"))
    seen = []
    for run in (r for r in record["runs"] if r["stage"] == "B2"):
        block = json.loads(Path(run["output"]).read_text())["data"]["entries"][0]["bootList"]
        seen.append((sum(e["kind"] == "program" for e in block["entries"]),
                     block["decision"]["verdict"], run["output"]))
    assert [s[:2] for s in seen] == [
        (1, "nothing-lost"), (2, "nothing-lost"), (2, "ask"), (2, "ask")]


def test_some_groups_alone_are_no_pass(bench, capsys):
    code, _record, text = bench.run(*_area("B4"))
    assert code == 4 and blt.GATE in text and not bench.crashed
    assert _written(bench)[0] <= {*range(AREA, AREA_END, SECTOR)} and bench.holds() == bench.content
    code, text = _compare(bench, capsys.readouterr().out)
    assert code == 3 and "PARTIAL" in text and blt.GATE in text


def test_one_wrong_word_in_a_read_back_is_read_again(bench):
    bench.memory = lambda n, data: b"wrong" + data[5:] if n == 3 else None
    code, _record, text = bench.run(*_area("B4"))
    assert code == 4 and "| Sectors that a second read showed to be right | 1 |" in text
    assert bench.reads == 2 + 2 * 2 + 1 + 1  # before, after each stop its two places, at the end


# ── tan is wrong ────────────────────────────────────────────────────────────


def _set(path, value):
    """Change one value of the first flash in the JSON; `del`: take it out."""
    def change(envelope):
        *parents, last = path.split("/")
        target = envelope["data"]["entries"][0]
        for key in parents:
            target = target[key]
        if value == "del":
            del target[last]
        else:
            target[last] = value
    return change


def _at(number, change):
    return lambda n, envelope: change(envelope) if n == number else None


@pytest.mark.parametrize("group, number", [
    ("B2", ALONE), ("B3", 1), ("B4", FIRST_BAD), ("B5", FIRST_BAD)])
def test_one_wrong_nothing_lost_fails_the_test(bench, group, number):
    bench.fault = _at(number, _set("bootList/decision/verdict", "nothing-lost"))
    given = _real(bench, group) if group in blt.REAL else _area(group)
    code, record, text = bench.run(*given)
    assert code == 1 and "FAIL" in text and "WRONG `nothing-lost`" in text
    last = [r["result"] for r in record["runs"] if r["stage"] == group]
    assert last == ["ok"] * 2 * (group == "B2") + ["failed"]  # no more runs
    assert bench.holds() == bench.content  # the write itself was good, so the old content is back


@pytest.mark.parametrize("path, value, code", [
    ("bootList", "del", 1), ("bootList/state", "del", 1), ("bootList/state", "ok", 1),
    ("bootList/state", "not-read", 1), ("bootList/state", "new-word", 1),
    ("bootList/decision", None, 1), ("bootList/decision/verdict", "del", 1),
    ("bootList/decision/because", "del", 1), ("bootList/decision/because", "not-judged", 1),
    ("bootList/decision/lost", "del", 1), ("bootList/decision/lost", ["m55_he"], 1),
    ("bootList/region", None, 1), ("bootList/region/end", "0x80080000", 1),
    ("bootList/entries", "del", 1),
    ("jlink/idCheck", "del", 1), ("jlink/freshReadback", "del", 1), ("jlink/readback", "del", 1),
    ("jlink/reset", "del", 1), ("jlink/haltCheck/tries", "del", 2),
    # A repeat that the list of the sessions does not show: how many there were is not known.
    ("jlink/haltCheck/tries", 2, 2), ("jlink/oldDataRetry", {}, 2),
    ("jlink/preTargetCrashRetries", [{}], 2)])
def test_a_missing_or_unknown_value_is_never_a_pass(bench, path, value, code):
    # Flash 2 writes, over the good list.
    bench.fault = _at(2 if path.startswith("jlink") else FIRST_BAD, _set(path, value))
    found, _record, text = bench.run(*_area())
    assert found == code and ("INCOMPLETE" if code == 2 else "FAIL") in text, text


@pytest.mark.parametrize("path, value", [
    ("bootList/entries", []), ("bootList/decision/lost", []),
    ("bootList/decision/lost", ["m55_hp", "x"]),
    ("bootList/decision/overwritten", ["m55_he"]), ("bootList/decision/notJudged", ["m55_he"])])
def test_the_lost_program_must_be_named_exactly(bench, path, value):
    bench.fault = _at(ALONE, _set(path, value))
    assert bench.run(*_real(bench, "B2"))[0] == 1


@pytest.mark.parametrize("change", [
    lambda d: d.update(lost=["A32_DTB", "A32_APP"], overwritten=[]),
    lambda d: d["lost"].remove("A32_APP"), lambda d: d["lost"].remove("HE_APP"),
    lambda d: d["lost"].remove("DEVICE"), lambda d: d["lost"].append("m55_he"),
    lambda d: d.update(overwritten=[]), lambda d: d.update(notJudged=["m55_he"])])
def test_every_lost_program_of_the_reference_must_be_named(bench, change):
    bench.fault = _at(1, lambda e: change(e["data"]["entries"][0]["bootList"]["decision"]))
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and "tan did not name exactly the programs that are lost" in text
    assert bench.holds() == bench.content


def test_a_name_that_tan_decodes_wrong_fails(bench, monkeypatch):
    """The names of the expectation do not come from tan, which has the same fault in both."""
    entry = atoc_table.AtocEntry
    monkeypatch.setattr(atoc_table, "AtocEntry", lambda **k: entry(
        **{**k, "name": k["name"].replace("A32_APP", "A32_XPP")}))
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and "tan reads the boot list wrong" in text and bench.flashes == 0


@pytest.mark.parametrize("given", [(*SPOT, "--group", "B4"), (*REAL, "reference.bin")])
def test_a_program_that_tan_does_not_see_stops_before_a_write(bench, monkeypatch, given):
    """It could be in the area."""
    decode = blj.core.decode

    def fewer(*args):
        table = decode(*args)
        return replace(table, entries=tuple(e for e in table.entries if e.name != "A32_APP"))

    monkeypatch.setattr(blj.core, "decode", fewer)
    monkeypatch.chdir(bench.tmp)
    code, _record, text = bench.run(*given, *(SPOT if given[0] != SPOT[0] else ()))
    assert code == 1 and "tan reads the boot list wrong" in text and bench.flashes == 0


def test_a_list_that_tan_read_wrong_fails(bench):
    bench.fault = _at(
        1, lambda e: e["data"]["entries"][0]["bootList"]["entries"][1].update(size=4))
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and "the entries are not those of the list on the board" in text


def test_a_question_without_a_reason_fails(bench):
    bench.fault = _at(2, _set("bootList/decision/verdict", "ask"))
    code, _record, text = bench.run(*_real(bench, "B1"))
    assert code == 1 and "the decision is `ask`, not `nothing-lost`" in text


@pytest.mark.parametrize("group", ["B2", "B3", "B5"])
def test_a_tan_that_writes_without_the_option_fails(bench, group):
    """It was a good write, so the old content still comes back."""
    bench.obeys = False
    code, _record, text = bench.run(*(_real(bench, group) if group in blt.REAL else _area(group)))
    assert code == 1 and "tan did not stop because of the boot list" in text
    assert bench.holds() == bench.content and bench.hp_crashes == 0


@pytest.mark.parametrize("group, number", [("B1", 2), ("B2", 2), ("B2", 3), ("B4", 2)])
def test_a_tan_that_asks_without_need_fails(bench, group, number):
    """It wrote nothing, so the old content still comes back."""
    bench.needless = number
    code, _record, text = bench.run(*(_real(bench, group) if group in blt.REAL else _area(group)))
    assert code == 1 and "tan stopped, but it had no reason to ask" in text
    assert bench.holds() == bench.content and bench.hp_crashes == 0


def test_a_tan_that_stops_with_the_answer_fails(bench):
    bench.needless = 2
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and "tan stopped, but it had no reason to ask" in text


@pytest.mark.parametrize("number", [1, 6])
def test_a_stop_in_a_flash_that_must_write_ends_the_run(bench, number):
    """The first one, and one of the way back. No later flash can count on it."""
    bench.needless = number
    code, record, _text = bench.run(*_real(bench, "B2"))
    assert code == 1 and record["runs"][-1]["kind"] == "flash" and bench.flashes == number


def test_a_stop_that_changed_the_board_fails_at_once(bench):
    """The next flash writes the same place, so a later compare would not see it."""
    bench.after = lambda n: n == 1 and bench.board.poke(HE_AT + 16, b"written")
    code, _record, text = bench.run(*_real(bench, "B3"))
    assert code == 1 and bench.flashes == 1
    assert "the flash memory is not what this test wrote" in text


def test_a_repeat_that_nothing_names_is_not_a_pass(bench):
    bench.fault = _at(2, lambda e: e["issues"].append(
        {"code": "flash.session-retried", "severity": "warning", "message": ""}))
    code, _record, text = bench.run(*_real(bench, "B1"))
    assert code == 2 and "hidden retries are not known in every run" in text


def test_only_one_second_read_of_a_bad_list_is_right(bench):
    def twice(envelope):
        envelope["data"]["entries"][0]["jlink"]["sessionRetries"] *= 2

    bench.fault = _at(FIRST_BAD, twice)
    code, _record, text = bench.run(*_area())
    assert code == 1 and "hidden retries: 1, none is allowed" in text


# ── the memory, and a write that is not good ────────────────────────────────


@pytest.mark.parametrize("at", [START + 0x70000, HE_AT + 0x3000, AREA + 0x8000, REGION.end - 8])
@pytest.mark.parametrize("given", ["B1", "B5"])
def test_other_memory_after_a_group_fails_and_ends_the_run(bench, capsys, at, given):
    last = {"B1": 1 + 1, "B5": 2 + 2 * 5}[given]
    bench.after = lambda n: n == last and bench.board.poke(
        at, bytes([bench.board.read(at, 1)[0] ^ 1]))
    code, record, text = bench.run(*(_real(bench, given) if given == "B1" else _area(given)))
    assert code == 1 and bench.flashes == last and "| NO |" in text
    assert record["finished"] is False and blt.LEAVE in capsys.readouterr().out


@pytest.mark.parametrize("change, returns", [
    (lambda e: e.update(exitCode=1), None), (lambda e: e.update(exitCode=1, ok=False), 1),
    (lambda e: e["data"].update(entries=[]), None), (lambda e: e.clear(), None),
    (lambda e: e["issues"].append({"code": "flash.failed", "severity": "error"}), None),
    (lambda e: e["data"].update(connection={"cause": "jlink-not-stopped"}), None)])
@pytest.mark.parametrize("group", ["B1", "B5"])
def test_a_write_that_may_have_started_ends_the_run(bench, capsys, group, change, returns):
    bench.fault = lambda n, e: (change(e), returns)[1] if n == 2 else None
    code, record, text = bench.run(*(_real(bench, group) if group == "B1" else _area(group)))
    assert code == 1 and bench.flashes == 2, text
    assert record["runs"][-1]["kind"] == "flash"  # also no read-back
    said = capsys.readouterr().out
    assert "THE OLD CONTENT IS NOT BACK." in said and blt.LEAVE in said
    assert str(bench.tmp / "out" / "before.bin") in said and "--compare" not in said


def test_a_session_over_the_limit_stops_the_run(bench, monkeypatch):
    slow = blt.Test._keep_transcripts

    def late(test, *args):
        kept = slow(test, *args)
        test.longest = 26 if bench.flashes >= 3 else 24
        return kept

    monkeypatch.setattr(blt.Test, "_keep_transcripts", late)
    code, record, text = bench.run(*_real(bench, "B2"), "--session-limit", "25")
    assert code == 2 and sum(r["stage"] == "B2" for r in record["runs"]) == 2
    assert "a J-Link session took longer than --session-limit (25 s): up to 26 s" in text
    assert bench.holds() == bench.content  # every write was good, so the way back was done


def test_the_time_without_a_new_transcript_limits_a_session(bench, tmp_path, monkeypatch):
    test = object.__new__(blt.Test)
    test.longest, paths = 0, []
    for ended in (110, 140, 145):
        paths.append(tmp_path / f"{ended}.log")
        paths[-1].write_text("")
        os.utime(paths[-1], (ended, ended))
    monkeypatch.setattr(blt.time, "time", lambda: 150)
    test._keep_transcripts({"data": [{"transcript": str(p)} for p in paths]}, tmp_path / "x", 100)
    assert test.longest == 30


def test_another_jlink_version_fails(bench):
    real = bench._banner
    bench.link.after = lambda n, s, b, text: real(n, s, b, text).replace(
        "V10.16 (C", "V9.74 (C" if n > 6 else "V10.16 (C")
    code, _record, text = bench.run(*_area())
    assert code == 1 and "the J-Link version changed" in text


def test_ctrl_c_puts_the_old_content_back_and_is_no_pass(bench, monkeypatch):
    stops = []
    init = brt.StopRequests.__init__
    monkeypatch.setattr(
        brt.StopRequests, "__init__", lambda self: (init(self), stops.append(self))[0])
    bench.after = lambda n: n == 4 and setattr(stops[0], "count", 1)
    code, _record, text = bench.run(*_area())
    assert code == 2 and "interrupted by the user" in text and "B5: 1 of 5 runs were done" in text
    assert bench.holds() == bench.content


# ── refused before the first write ──────────────────────────────────────────


def _refused(bench, *args, **name):
    code, _record, text = bench.run(*args, **name)
    assert code == 2 and _written(bench)[1] == 0 and "INCOMPLETE" in text
    return text


@pytest.mark.parametrize("area, why", [
    ("0x80034000-0x80044000", "names something in this area"),
    ("0x8000C000-0x80018000", "names something in this area"),
    ("0x80070000-0x80080000", "not inside the flash memory below the boot list"),
    ("0x80050000-0x80058000", "at least three of them"),
    ("0x80050100-0x80060100", "whole 16 KiB sectors")])
def test_an_area_that_is_not_free_is_refused(bench, area, why):
    assert why in _refused(bench, "--area", area)


def test_an_area_that_is_not_blank_needs_a_file_with_its_content(bench):
    bench.board.poke(AREA + 0x9000, b"data")
    bench.content = bench.holds()
    content = bench.tmp / "area.bin"
    content.write_bytes(bench.content[AREA - START : AREA_END - START])
    assert bench.run(*_area("B4"), "--area-content", str(content))[0] == 4
    assert bench.holds() == bench.content


@pytest.mark.parametrize("file, why", [
    (None, "the area is not blank"), (b"x", "does not hold what the given file has")])
def test_an_area_with_other_data_is_refused(bench, file, why):
    bench.board.poke(AREA + 0x9000, b"data")
    (bench.tmp / "area.bin").write_bytes(file or b"")
    given = ["--area-content", str(bench.tmp / "area.bin")] if file else []
    assert why in _refused(bench, *SPOT, *given)


def test_a_bad_list_on_the_board_is_refused(bench):
    bench.board.poke(END - 16, bytes(4))
    assert "nobody can tell which memory is free" in _refused(bench, *SPOT)


def test_a_board_without_the_reference_is_refused(bench):
    bench.board.poke(START + 0x70000, b"other")
    assert "the board does not hold the reference file" in _refused(bench, *_real(bench, "B1"))


def test_real_groups_need_their_options(bench, capsys):
    for args in (["--group", "B1"], ["--group", "B1", "--replace-programs"], ["--group", "B4"]):
        with pytest.raises(SystemExit):
            bench.run(*args)
    assert "they need --replace-programs and --reference" in capsys.readouterr().err
    assert bench.commands == []


NO_ID = "could not check the chip ID"


@pytest.mark.parametrize("core, change, why", [
    ("m55_he", lambda a: a.pop("expect_dpidr"), NO_ID),
    ("m55_hp", lambda a: a.pop("expect_dpidr"), NO_ID),
    ("m55_he", lambda a: a.pop("jlink_flash_device"), NO_ID),
    ("m55_he", lambda a: a.update(jlink_flash_device=None), NO_ID),
    ("m55_he", lambda a: a.pop("jlink_device"), NO_ID),
    ("m55_hp", lambda a: a.update(atoc_unqueryable=True), "already gives the answer")])
def test_a_project_that_does_not_fit_is_refused(bench, core, change, why):
    path = Path(bench.projects[0], "build", "system-manifest.yaml")
    manifest = yaml.safe_load(path.read_text())
    change(_slice(manifest, core)["flash_args"])
    path.write_text(yaml.safe_dump(manifest))
    assert why in _refused(bench, *SPOT)


@pytest.mark.parametrize("where", ["build", "metadata"])
def test_a_chip_whose_sector_size_was_not_measured_is_refused(bench, where):
    path = (Path(bench.projects[0], "build", "system-manifest.yaml") if where == "build"
            else bench.tmp / "sdk" / "metadata" / "e1m_modules" / MODULE)
    path.write_text(path.read_text().replace("alif:ensemble:e8", "alif:ensemble:e7"))
    assert "the size of a flash sector was not measured" in _refused(bench, *SPOT)


@pytest.mark.parametrize("group, at, size", [
    ("B4", AREA - 1, 1), ("B4", AREA_END - 1, 2), ("B1", START - 1, 1), ("B1", END - 1, 2)])
def test_a_write_outside_the_allowed_memory_is_refused(bench, monkeypatch, group, at, size):
    """The script looks at the addresses itself, also when tan has nothing against them."""
    real = blt.read_image

    def outside(*args):
        image = real(*args)
        return replace(image, sizes={**image.sizes, at: size})

    monkeypatch.setattr(blt, "read_image", outside)
    given = _real(bench, group) if group in blt.REAL else _area(group)
    assert "outside the memory that this test may use" in _refused(bench, *given)


def test_only_all_groups_are_the_gate():
    test = object.__new__(blt.Test)
    for left_out in (None, *blt.RUNS):
        test.report = SimpleNamespace(
            planned={g: n for g, n in blt.RUNS.items() if g != left_out})
        assert test.is_gate() == (left_out is None)


def test_two_projects_with_the_same_program_are_refused(bench):
    bench.projects[1] = bench.projects[0]
    assert "do not write other data" in _refused(bench, *_real(bench, "B1"))


def test_the_summary_holds_nothing_private(bench):
    _code, _record, text = bench.run(*_area("B4"))
    assert "600000042" not in text and str(bench.tmp) not in text and bench.tmp.name not in text
