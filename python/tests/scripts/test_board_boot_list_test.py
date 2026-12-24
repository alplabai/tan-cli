# SPDX-License-Identifier: Apache-2.0
"""`python/scripts/board_boot_list_test.py` (tan-cli#1712). The real `tan` runs in this process
against the simulated board and J-Link of the Flow D tests. A good board must pass, and every
planted fault must fail the run: a wrong "good" is the worst fault of this script."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, flash_sector_guard, jlink_notes, jlink_runner, probe_cmd
from tan.commands.flash_old_records import Refused
from tan.commands.jlink_process import Spawned
from tan.core.atoc_region import AtocRegion
from tan.core.jlink_binary import JlinkBinary
from tan.core.setools import SignedSlot0
from tests.commands.conftest import (  # noqa: F401 -- fixtures
    _no_visible_jlinks, _own_flash_backup_store, _write_session_of_a_test_double)
from tests.commands.fake_board import SECTOR, Board
from tests.commands.flow_d_transcripts import starts
from tests.commands.test_flash_sector_guard import JLink
from tests.core import atoc_bytes
from tests.core.atoc_bytes import DEVICE, Prog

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

CHIP, START, END = "0x4C013477", 0x80000000, 0x80080000
REGION = AtocRegion(START, 0x80078000, END)
HE_AT, HP_AT, LINUX_AT = 0x80010000, 0x80020000, 0x80030000
AREA, AREA_END = 0x80050000, 0x80060000
#: The programs on the board. Linux's device tree is at the place of m55_he, as on a real board.
LINUX = (Prog(b"A32_DTB", 0x00, b"device tree " * 99, address=HE_AT),
         Prog(b"A32_APP", 0x40, b"linux " * 5000, address=LINUX_AT))
PROBE = "V10.16 (Compiled)\nFirmware: J-Link V13 compiled Aug 26 2026 13:07:02\nS/N: 600000042\n"
READ_BANNER = (f"SEGGER J-Link Commander {PROBE}VTref=1.780V\nFound SW-DP with ID {CHIP}\n"
               "AP[3] (APAddr 0x00300000): AHB-AP\nAP[3]: Core found\nCPUID register: 0x411FD220\n")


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


class Bench:
    """`fault(n, envelope)` changes the JSON of flash `n`, counted over all flashes; `after(n)` runs
    after it. `memory(n, data)` changes what read-back `n` gives. `stops`: a later tan, which stops
    by itself; with `obeys` False it says nothing and writes."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.board = tmp_path, Board()
        self.content = _whole(DEVICE, *LINUX)
        for at in range(0, len(self.content), SECTOR):
            self.board.sectors[START + at] = bytearray(self.content[at : at + SECTOR])
        self.fault = self.after = self.memory = lambda *_a: None
        self.commands, self.flashes, self.reads = [], 0, 0
        self.stops, self.stopping, self.obeys = False, False, True
        save = flash_sector_guard.SectorGuard._save

        def stop_or_save(guard, *args, **kwargs):
            block = guard.boot_list._report["bootList"]
            if self.stopping and self.obeys and block["decision"]["verdict"] == "ask":
                self.stopped = True
                raise Refused(None, "stopped")
            return save(guard, *args, **kwargs)

        monkeypatch.setattr(flash_sector_guard.SectorGuard, "_save", stop_or_save)
        self.link = JLink(monkeypatch, board=self.board, after=self._banner)
        monkeypatch.setattr(jlink_runner, "spawn", self._probe)
        monkeypatch.setattr(jlink_runner, "_sleep", lambda _s: None)
        monkeypatch.setattr(jlink_notes, "_sleep", lambda _s: None)
        monkeypatch.setattr(probe_cmd, "find_jlink", lambda *_a: JlinkBinary(str(self.exe), "path"))
        monkeypatch.setattr(flash_cmd, "sign_slot0", self._sign)
        monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)
        monkeypatch.setattr(brt, "run_program", self._tan)
        monkeypatch.setattr(brt.StopRequests, "install", lambda _self: None)
        monkeypatch.setattr(tempfile, "tempdir", str(self._folder("temp")))
        monkeypatch.setattr(atoc_bytes, "REGION", atoc_bytes.REGION)
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, str(self._folder("home")))
        monkeypatch.setenv("ALP_FLASH_REQUIRE_DPIDR", "1")
        monkeypatch.delenv("ALP_FLASH_FORCE", raising=False)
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
        rows = [("he_slot0", HE_AT, 64, "m55_he"), ("hp_slot0", HP_AT, 64, "m55_hp"),
                ("atoc", REGION.atoc_start, 32, "m55_he"), ("mram_main", START, 512, "m55_he")]
        (folder / "E1M-AEN803.yaml").write_text(
            "schema_version: 2\nsilicon: alif:ensemble:e8\nmemory_map:\n" + "".join(
                f"  - {{ name: {n}, base: 0x{base:x}, size_kib: {kib}, "
                f"accessible_from: [{core}] }}\n" for n, base, kib, core in rows))

    def _project(self, name):
        build = self.tmp / name / "build"
        build.mkdir(parents=True)
        slices = []
        for core, at in (("m55_he", HE_AT), ("m55_hp", HP_AT)):
            (build / f"{core}.bin").write_bytes(f"{name} {core} ".encode() * 200)
            slices.append({
                "core_id": core, "os": "zephyr", "output_artefact": f"{core}.bin", "status": "ok",
                "flash_method": "alif_mram_jlink", "flash_args": {
                    "jlink_flash_device": "PART", "jlink_device": "Cortex-M55",
                    "expect_dpidr": CHIP, "slot0_load_address": hex(at)}})
        (build / "system-manifest.yaml").write_text(json.dumps({
            "schema_version": 1, "hw_info": {"sku": "E1M-AEN803", "silicon": "alif:ensemble:e8"},
            "slices": slices, "helper_mcus": [], "boot_order": []}))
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
        for path, at, size in re.findall(r'^savebin "?(.+?)"? 0x(\w+),? 0x(\w+)', script, re.M):
            self.reads += 1
            data = self.board.read(int(at, 16), int(size, 16))
            Path(path).write_bytes(self.memory(self.reads, data) or data)
        dp = f"Read DP register 0 = {CHIP}\n" if "SWDReadDP" in script else ""
        return Spawned(f"{READ_BANNER}{dp}Script processing completed.\n", returncode=0)

    def _tan(self, argv, out, err, _limit, _stop, *, writes=False, on_start=lambda _pid: None):
        on_start(1)
        args = argv[1:]
        self.commands.append(args)
        if args == ["--version"]:
            out.write_text("tan 0.9.0\n")
            return brt.Ended(0.1, 0)
        if writes and self.stops:  # a later tan: it stops by itself, before it saves a record
            self.stopping = "--atoc-unqueryable" not in args
            args = [*args, "--confirm", "--atoc-unqueryable"]
        self.stopped = False
        result = CliRunner().invoke(app, args)
        self.stopping = False
        text, code = result.stdout, result.exit_code
        if writes:
            self.flashes += 1
            envelope = json.loads(text)
            if self.stopped:  # the code that a later tan uses for this
                envelope["issues"] = [
                    {**i, "code": blj.STOP_CODE if i["severity"] == "error" else i["code"]}
                    for i in envelope["issues"]]
            code = self.fault(self.flashes, envelope) or code
            text = json.dumps(envelope)
            self.after(self.flashes)
        out.write_text(text, encoding="utf-8")
        err.write_text(f"{result.exception!r}")
        return brt.Ended(0.1, code)

    # -- the script --

    def run(self, *args):
        out = self.tmp / "out"
        given = [part for p in self.projects for part in ("--project", p)]
        code = blt.main(["--tan", str(self.exe), "--sdk-root", str(self.tmp / "sdk"), *given,
                         "--output", str(out), *args])
        record = json.loads((out / "results.json").read_text(encoding="utf-8"))
        return code, record, (out / "summary.md").read_text(encoding="utf-8")

    def holds(self):
        return self.board.read(START, END - START)


REAL = ("--replace-programs", "--reference")
SPOT = ("--area", "0x80050000-0x80060000")
#: The first flashes of B5 (and B4) alone: a good list, a flash over it, a bad list, the first run.
FIRST_BAD = 4


@pytest.fixture
def bench(tmp_path, monkeypatch):
    # The real counts are in `test_the_counts_are_those_of_the_design`.
    monkeypatch.setattr(blt, "RUNS", {"B1": 3, "B2": 4, "B3": 2, "B4": 2, "B5": 2})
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


# ── a good board ────────────────────────────────────────────────────────────


def test_the_counts_are_those_of_the_design():
    assert blt.RUNS == {"B1": 20, "B2": 20, "B3": 5, "B4": 10, "B5": 15}


@pytest.mark.parametrize("flags", ["both", "none"])
def test_all_groups_pass_on_a_good_board(bench, flags):
    bench.stops, blt.RUNS["B5"] = flags == "none", 5
    code, record, text = bench.run(*_real(bench), *SPOT, "--flags", flags)
    assert code == 0 and "Board boot list test: PASS" in text, text
    assert bench.holds() == bench.content
    stages = [r["stage"] for r in record["runs"]]
    assert {name: stages.count(name) for name in blt.RUNS} == blt.RUNS
    counted = [c for c in bench.commands if c[0] == "flash" and "--dry-run" not in c]
    assert any("--atoc-unqueryable" not in c for c in counted) == (flags == "none")
    assert not any("--ram" in c or "--raw" in c for c in bench.commands)
    assert _written(bench)[1] == len(counted) - (0 if flags == "both" else 2 + 2 + 2 + 5)


def test_some_groups_alone_are_no_pass(bench):
    code, _record, text = bench.run(*_area("B4"))
    assert code == 3 and "PARTIAL" in text
    assert _written(bench)[0] <= {*range(AREA, AREA_END, SECTOR)} and bench.holds() == bench.content


def test_one_wrong_word_in_a_read_back_is_read_again(bench):
    bench.memory = lambda n, data: b"wrong" + data[5:] if n == 3 else None
    assert bench.run(*_area("B4"))[0] == 3
    assert bench.reads == 5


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
    ("B2", 2), ("B3", 1), ("B4", FIRST_BAD), ("B5", FIRST_BAD)])
def test_one_wrong_nothing_lost_fails_the_test(bench, group, number):
    bench.fault = _at(number, _set("bootList/decision/verdict", "nothing-lost"))
    given = _real(bench, group) if group in blt.REAL else _area(group)
    code, record, text = bench.run(*given)
    assert code == 1 and "FAIL" in text and "WRONG `nothing-lost`" in text
    assert len([r for r in record["runs"] if r["stage"] == group]) == 1  # no more runs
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
    ("jlink/reset", "del", 1), ("jlink/haltCheck/tries", "del", 2), ("jlink/haltCheck/tries", 2, 1),
    ("jlink/oldDataRetry", {}, 1), ("jlink/preTargetCrashRetries", [{}], 1)])
def test_a_missing_or_unknown_value_is_never_a_pass(bench, path, value, code):
    bench.fault = _at(FIRST_BAD, _set(path, value))
    found, _record, text = bench.run(*_area())
    assert found == code and ("INCOMPLETE" if code == 2 else "FAIL") in text, text


@pytest.mark.parametrize("path, value", [
    ("bootList/entries", []), ("bootList/decision/lost", []),
    ("bootList/decision/lost", ["m55_hp", "x"]),
    ("bootList/decision/overwritten", ["m55_he"]), ("bootList/decision/notJudged", ["m55_he"])])
def test_the_lost_program_must_be_named_exactly(bench, path, value):
    bench.fault = _at(2, _set(path, value))
    assert bench.run(*_real(bench, "B2"))[0] == 1


def test_linux_must_be_named_and_the_whole_list_compared(bench):
    def fewer(envelope):
        envelope["data"]["entries"][0]["bootList"]["decision"]["lost"].remove("A32_APP")

    bench.fault = _at(1, fewer)
    assert bench.run(*_real(bench, "B3"))[0] == 1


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
    """The flags are left out, but this tan does not stop."""
    bench.stops, bench.obeys = True, False
    given = _real(bench, group) if group in blt.REAL else _area(group)
    code, _record, text = bench.run(*given, "--flags", "none")
    assert code == 1 and "tan did not stop because of the boot list" in text


def test_a_stop_that_changed_the_board_fails_at_once(bench):
    """The next flash writes the same place, so a later compare would not see it."""
    bench.stops = True
    bench.after = lambda n: n == 1 and bench.board.poke(HE_AT + 16, b"written")
    code, _record, text = bench.run(*_real(bench, "B3"), "--flags", "none")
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
    last = {"B1": 1 + 3, "B5": 2 + 2 * 2}[given]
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
    assert f"THE BOARD DOES NOT HOLD ITS OLD CONTENT. {blt.LEAVE}" in said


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
    assert code == 2 and "interrupted by the user" in text and "B5: 1 of 2 runs were done" in text
    assert bench.holds() == bench.content


# ── refused before the first write ──────────────────────────────────────────


def _refused(bench, *args):
    code, _record, text = bench.run(*args)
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
    assert bench.run(*_area("B4"), "--area-content", str(content))[0] == 3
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


@pytest.mark.parametrize("change, why", [
    (lambda a: a.pop("expect_dpidr"), "could not check the chip ID"),
    (lambda a: a.update(confirm=True), "already give the options")])
def test_a_project_that_does_not_fit_is_refused(bench, change, why):
    path = Path(bench.projects[0], "build", "system-manifest.yaml")
    manifest = json.loads(path.read_text())
    change(manifest["slices"][0]["flash_args"])
    path.write_text(json.dumps(manifest))
    assert why in _refused(bench, *SPOT, "--flags", "none")


def test_two_projects_with_the_same_program_are_refused(bench):
    bench.projects[1] = bench.projects[0]
    assert "do not write other data" in _refused(bench, *_real(bench, "B1"))


def test_the_summary_holds_nothing_private(bench):
    _code, _record, text = bench.run(*_area("B4"))
    assert "600000042" not in text and str(bench.tmp) not in text and bench.tmp.name not in text
