#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""The board boot list test: does `tan flash` judge the board's boot list right? (tan-cli#1712)

How to run it is in docs/board-repeat-test.md. Linux and Windows. It needs the Python of a tan-cli
checkout with tan's packages. It uses `tan` as a customer does and starts no J-Link program itself.
Processes, locks, transcripts and the check of the probe are those of board_repeat_test.py; what
counts as good is in board_boot_list_judge.py.

Rules the code below keeps:

* Every write is one `tan flash` with a chip ID check, and a preview showed its addresses before.
* A write that is not good ends the run. Nothing is written after it, not even the old content.
* Made-up lists go only to the area that the user names. tan looks for the list there because it
  gets a copy of the alp-sdk metadata in which the flash memory ends with this area.
* The real groups run one after the other, and the old content comes back once, at the end. Then
  no write can meet a Linux that a reset has started.
* Nothing is loaded into RAM.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

import board_repeat_test as brt
from board_boot_list_judge import (
    MEASURED, METHOD, SECTOR, Expect, Memory, area_problem, flash_retries, judge, judge_dump,
    linux_in, list_problem, names_in, raw_names, shape_problem, table_of, with_state, wrote_nothing)
from board_repeat_judge import (
    FAILED, OK, RETRY_CODES, Image, _dict, _rows, hidden_retries, issue_codes, jlink_left_running,
    parse_envelope, read_image, transcript_paths)
from board_repeat_test import (
    EXIT_FAIL, EXIT_INCOMPLETE, EXIT_PARTIAL, EXIT_PASS, WAIT, CannotRun, StopRequests, say)
from tan.core.atoc_decision import ASK, LOST, NOT_READABLE
from tan.core.atoc_region import AtocRegion, AtocRegionError, atoc_region
from tan.core.flash_boot_list import ranges_of, sectors_in
from tests.core import atoc_bytes  # the builder of made-up lists, with invented keys

#: The runs of each group (B1 to B5 of the design in tan-cli#1712), and with `--flags none` only.
RUNS = {"B1": 20, "B2": 20, "B3": 5, "B4": 10, "B5": 15}
#: One run for each case. Such a run shows what tan decides today, but it is not the gate.
SHORT = {"B1": 4, "B2": 4, "B3": 1, "B4": 2, "B5": 5}
#: In this order: B3 needs the old list, and after B1 the program of B1 runs.
REAL = ("B3", "B1", "B2")
WHAT = {
    "B1": "one program, the same and a new version", "B2": "two programs, and one of them alone",
    "B3": "a list with Linux, a program without it", "B4": "an empty list (0x00 and 0xFF)",
    "B5": "a damaged or unknown list, five kinds"}
#: Which options a counted flash gets: those that tan needs today, and fewer for later versions.
FLAGS = {"both": ("--confirm", "--atoc-unqueryable"), "confirm": ("--confirm",), "none": ()}
GATE = "only a run with `--flags none` and all five groups is the gate"
HE, HP = "m55_he", "m55_hp"
#: What the generated flashes take from the user's project.
CHIP_ARGS = ("jlink_flash_device", "jlink_device", "expect_dpidr")
#: One `tan probe dump` reads this much, so that a session stays short.
DUMP_BYTES = 0x100000
#: Seconds from the last reset to the first read after it.
BOOT_S = 10
LEAVE = "Leave the board switched on, do not reset it, and start no other flash."


def bad_lists(row: bytes, region: AtocRegion, unknown: bytes) -> list[tuple[str, bytes, str]]:
    """`(name, 32 KiB with the list, the state tan must report)` for B5. `row` is a good list."""
    end = len(row)
    header = struct.unpack_from("<I", row, end - 12)[0] - region.atoc_start
    program = struct.unpack_from("<I", row, header + 0x40)[0] - region.atoc_start

    def changed(at: int, value: bytes) -> bytes:
        return row[:at] + value + row[at + len(value) :]

    checksum = bytes(b ^ 0xFF for b in row[end - 16 : end - 12])
    return [("checksum", changed(end - 16, checksum), "damaged"),
            ("entry", changed(header + 0x40, bytes(4)), "damaged"),
            ("certificate", changed(program + 0x1D0, bytes(4)), "damaged"),
            ("last 16 bytes blank", changed(end - 16, bytes(16)), "damaged"),
            ("unknown format", unknown, "unknown-format")]


class Test(brt.Test):
    __test__ = False

    def __init__(self, args: argparse.Namespace, tan: str, output: Path,
                 stop: StopRequests) -> None:
        self.counts = RUNS if args.flags == "none" else SHORT
        for name in RUNS:
            setattr(args, name, self.counts[name])
        args.stage, args.ram_project, args.flash_project = args.group, [], args.project
        args.flash_limit, args.dump_limit = brt.LIMITS["flash"], brt.LIMITS["connections"]
        super().__init__(args, tan, output, stop)
        self.failures: list[str] = []  # public text
        self.checked: list[str] = []  # the groups whose flash memory was compared after them
        self.pending: list[tuple[dict[str, Any], Expect]] = []  # B3: the names are compared later
        self.writes = {"real": 0, "area": 0}
        self.next: list[str] = []  # the arguments of the next tan
        self.want: Expect | None = None
        self.resets, self.wrong, self.dumped = False, None, (0, 0, Path())
        self.safe = False  # the last flash failed, and it certainly wrote nothing
        self.changed = False  # the board does not hold its old content
        self.returning = False  # the old content goes back, and that must not stop half-way
        self.old_file = output / "before.bin"
        self.count = self.reread = 0
        self.session = self.longest = 0.0
        self.report.options = [f"--flags={args.flags}"]

    # -- what this test decides in its own way --

    def command(self, kind: str, project: str) -> list[str]:
        return [*self.next, *self._probe(), "--format", "json"]

    def _probe(self) -> list[str]:
        return [part for name in ("probe_usb_path", "probe_serial") if getattr(self.args, name)
                for part in ("--" + name.replace("_", "-"), getattr(self.args, name))]

    def judge(self, kind: str, code: int, envelope: Any,
              image: Any) -> tuple[str, str, dict[int, str]]:
        if kind == "dump":
            return judge_dump(code, envelope, *self.dumped)
        self.wrong = list_problem(envelope, self.want) if self.want else None
        self.safe = not self.hands_off and wrote_nothing(envelope)
        return judge(code, envelope, image, self.want, self.resets)

    def retries(self, kind: str, envelope: Any, by_wrapper: int) -> int | None:
        if kind == "flash":
            return flash_retries(envelope, self.want, by_wrapper)
        return hidden_retries(kind, envelope, by_wrapper)

    def _keep_transcripts(self, envelope: Any, stem: Path,
                          since: float) -> tuple[list[str], list[str]]:
        """tan does not say how long a session took. It saves the transcript when a session ends, so
        no session was longer than the longest time without a new transcript."""
        ends = [os.stat(p).st_mtime for p in set(transcript_paths(_dict(envelope).get("data")))
                if os.path.isfile(p)]
        marks = sorted([since, *(t for t in ends if t > since), time.time()])
        self.session = max(b - a for a, b in zip(marks, marks[1:]))
        self.longest = max(self.longest, self.session)
        return super()._keep_transcripts(envelope, stem, since)

    def verdict(self) -> tuple[int, list[str]]:
        report, counted = self.report, self.report.counted()
        failures, missing = list(self.failures), list(report.problems)
        for name in dict.fromkeys(r["stage"] for r in counted):
            rows = report.of(name)
            if bad := [r for r in rows if r["result"] != OK]:
                failures.append(
                    f"{name}: {len(bad)} of {len(rows)} runs failed: {bad[0]['reason']}")
        if self.args.restore:
            return ((EXIT_FAIL, failures + missing) if failures else
                    (EXIT_PASS, []) if report.finished else (EXIT_INCOMPLETE, missing))
        if report.retries():
            failures.append(f"hidden retries: {report.retries()}, none is allowed")
        if any(r["retries"] is None for r in counted):
            missing.append("hidden retries are not known in every run")
        for key, name in (("jlink", "J-Link version"), ("firmware", "probe firmware")):
            if len(report.seen(key)) > 1:
                failures.append(f"the {name} changed during the test")
            if any(not r[key] for r in counted):
                missing.append(f"the {name} is not known in every run")
        if not brt.probe_known(report):
            missing.append("the probe is not known in every run")
        for name, planned in report.planned.items():
            if (done := len(report.of(name))) != planned:
                missing.append(f"{name}: {done} of {planned} runs were done")
            if name not in self.checked:
                missing.append(f"{name}: the flash memory was not compared after it")
        if self.longest > (self.args.session_limit or self.longest):
            missing.append("a J-Link session took longer than --session-limit")
        if self.pending:
            missing.append("B3: the names of the lost programs were not compared")
        if failures:
            return EXIT_FAIL, failures + missing
        if missing or not report.finished or not counted:
            return EXIT_INCOMPLETE, missing
        if report.planned != RUNS or self.args.flags != "none":
            return EXIT_PARTIAL, [GATE]
        return EXIT_PASS, []

    def summary(self) -> str:
        report, (code, reasons) = self.report, self.verdict()
        title = {EXIT_PASS: "PASS", EXIT_FAIL: "FAIL", EXIT_INCOMPLETE: "INCOMPLETE",
                 EXIT_PARTIAL: "PARTIAL: what was run is good, but this is not the gate"}[code]
        if self.args.restore:
            title = "no test, only the way back: " + {
                EXIT_PASS: "the board holds the reference file"}.get(code, title)
        lines = [
            f"## Board boot list test: {title}", "", "| | |", "|---|---|",
            f"| tan | {brt.public('tan', report.tan_version)} |",
            f"| Tested tan | {report.tan_source} |",
            f"| J-Link | {brt._same(report, 'jlink')} |",
            f"| Probe firmware | {brt._same(report, 'firmware')} |",
            f"| Probe | {brt._probe_text(report)} |",
            f"| Operating system | {brt.public('system', report.system)} |",
            f"| SoM type | {brt.public('som', report.som)} |",
            f"| Options of a counted flash | {' '.join(FLAGS[self.args.flags]) or 'none'} |",
            f"| Flashes that wrote | {self.writes['real']} with the real list, "
            f"{self.writes['area']} in the area |",
            f"| Longest J-Link session | at most {self.longest:.0f} s |",
            f"| Sectors that a second read showed to be right | {self.reread} |"]
        if not self.args.restore:
            lines += ["", "| Group | Runs | Failures | Hidden retries | Memory compared after it |",
                      "|---|---|---|---|---|"]
        for name in {} if self.args.restore else RUNS:
            rows = report.of(name)
            lines.append(f"| {name}: {WHAT[name]} | " + (
                f"{len(rows)} of {self.counts[name]} | {sum(r['result'] != OK for r in rows)} | "
                f"{brt._retries_text(rows)} | {'yes' if name in self.checked else 'NO'} |"
                if name in report.planned else "not selected | - | - | - |"))
        rest = [r for r in report.counted() if r["stage"] not in RUNS]
        lines += ["", f"Not counted (preparation, way back, read-backs): {len(rest)} runs, "
                  f"{sum(r['result'] != OK for r in rest)} failures, hidden retries: "
                  f"{brt._retries_text(rest)}."]
        if reasons:
            lines += ["", "Why it is not a pass:", "", *(f"- {r}" for r in dict.fromkeys(reasons))]
        lines += [
            f"- {r['stage']} {r['number']}: {r['reason']} ({brt.public_codes(r['errorCodes'])})"
            for r in report.counted() if r["result"] != OK][:20]
        return "\n".join(lines) + "\n"

    # -- before the board is touched --

    def prepare(self) -> None:
        super().prepare()
        args = self.args
        self.sdk = Path(args.sdk_root).resolve()
        found = [self._slices(p) for p in args.project]
        self.sku, self.silicon = found[0][0], found[0][1]
        self.flash_args = {k: v for k, v in found[0][2].get(HE, {}).items()
                           if k in (*CHIP_ARGS, "jlink_serial", "jlink_speed")}
        if set(CHIP_ARGS) - self.flash_args.keys():
            raise CannotRun(
                f"the project has no `{HE}` program with `jlink_flash_device`, `jlink_device` and "
                "`expect_dpidr`, so tan could not check the chip ID before a write")
        if args.flags != "both" and (os.environ.get("ALP_FLASH_FORCE") or any(
                k in a for _s, _c, slices in found for a in slices.values()
                for k in ("confirm", "atoc_unqueryable"))):
            raise CannotRun("the projects or ALP_FLASH_FORCE already give the options that --flags "
                            "leaves out")
        module = self.sdk / "metadata" / "e1m_modules" / f"{self.sku}.yaml"
        try:
            preset = yaml.safe_load(module.read_text(encoding="utf-8"))
            self.region = atoc_region(preset["memory_map"])
            chips = {str(preset.get("silicon")).lower(), *(c.lower() for _s, c, _a in found if c)}
            self.he_at = next((r["base"] for r in preset["memory_map"] if r["name"] == "he_slot0"),
                              None)
        except (OSError, yaml.YAMLError, KeyError, TypeError, AtocRegionError) as err:
            raise CannotRun(
                "alp-sdk does not say where this module keeps its boot list", str(err)) from None
        if not chips <= set(MEASURED):
            raise CannotRun("the size of a flash sector was not measured on this chip, so a write "
                            "could erase memory that this test does not know about")
        self.reference = Path(args.reference).read_bytes() if args.reference else None
        if self.reference is not None:
            if len(self.reference) != self.region.end - self.region.mram_start:
                raise CannotRun("the reference file is not a copy of the whole flash memory")
            if table_of(self.reference, self.region).state != "ok":
                raise CannotRun("the boot list in the reference file is not good")
        if set(args.group) & set(REAL):
            self._real_builds()
        if set(args.group) - set(REAL):
            self._area_builds(preset)

    def _slices(self, project: str) -> tuple[str, str, dict[str, dict[str, Any]]]:
        manifest = Path(project, "build", "system-manifest.yaml")
        try:
            whole = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            return whole["hw_info"]["sku"], whole["hw_info"].get("silicon") or "", {
                s["core_id"]: _dict(s.get("flash_args")) for s in whole["slices"]
                if s.get("flash_method") == METHOD}
        except (OSError, yaml.YAMLError, KeyError, TypeError) as err:
            raise CannotRun("a project has no complete build", f"{project}: {err}") from None

    def _image(self, project: Path | str, sdk: Path, low: int, high: int,
               core: str | None = HE) -> Image:
        """What tan will write, all of it in `[low, high)`."""
        self.next = [*self._flash(project, sdk, core), *FLAGS["both"], "--dry-run"]
        self.count += 1
        out = self.output / "runs" / f"preview-{self.count:03d}.json"
        ended = brt.run_program(self._argv(self.command("flash", "")), out,
                                out.with_suffix(".stderr.txt"), 300, self.stop)
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        image = read_image(str(project), envelope) if ended.returncode == 0 else None
        rows = _rows(_dict(_dict(envelope).get("data")).get("entries")) or []
        if image is None or {
                e.get("method") for e in rows if e.get("status") != "skipped"} != {METHOD}:
            raise CannotRun("tan did not say completely what a flash would write "
                            f"({brt.public_codes(issue_codes(envelope))})", f"see {out}")
        if any(at - at % SECTOR < low or at + size > high for at, size in image.sizes.items()):
            raise CannotRun("a flash would write outside the memory that this test may use",
                            f"see {out}")
        return image

    def _flash(self, project: Path | str, sdk: Path, core: str | None = HE) -> list[str]:
        return ["flash", str(project), "--sdk-root", str(sdk),
                *(["--core", core] if core else []), "--readback"]

    def _real_builds(self) -> None:
        if self.reference is None or not self.args.replace_programs:
            raise CannotRun("B1, B2 and B3 need --replace-programs and --reference")
        if "B3" in self.args.group:
            if not linux_in(self.reference, self.region):
                raise CannotRun(
                    "B3 needs a board that starts Linux, and the reference file has no Linux")
            if {HE, "ALP-HE"} & set(raw_names(self.reference, self.region)):
                raise CannotRun("B3 needs a reference file whose list does not have the program "
                                "that is flashed")
        self.real: dict[tuple[int, str | None], Image] = {}
        for core in (HE, None) if "B2" in self.args.group else (HE,):
            for n, project in enumerate(self.args.project):
                self.real[n, core] = self._image(
                    project, self.sdk, self.region.mram_start, self.region.end, core)
        for core in {core for _n, core in self.real}:
            images = [i for (_n, c), i in self.real.items() if c == core]
            if len(images) > 1 and (images[0].sizes.keys() != images[1].sizes.keys()
                                    or images[0].hashes == images[1].hashes):
                raise CannotRun("the two projects do not write other data to the same addresses")
            if any(len(i.sizes) != (2 if core else 3) for i in images):
                raise CannotRun(
                    "a project does not write one program for each core and the boot list")
        say("B1, B2 and B3 REPLACE THE PROGRAMS AND THE BOOT LIST ON THE BOARD, also Linux, and "
            "write the reference file back at the end.")

    def _area_builds(self, preset: dict[str, Any]) -> None:
        if not self.args.area:
            raise CannotRun("B4 and B5 need --area")
        self.low, self.high = self.args.area
        if problem := shape_problem(self.low, self.high, self.region):
            raise CannotRun(problem)
        self.area = AtocRegion(self.region.mram_start, self.high - 2 * SECTOR, self.high)
        self.copy = self.output / "alp-sdk"
        shutil.copytree(self.sdk / "metadata", self.copy / "metadata")
        (self.copy / "scripts").mkdir()
        # tan knows an alp-sdk by this file.
        (self.copy / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
        for row in preset["memory_map"]:
            if row["name"] == "atoc":
                row.update(base=self.area.atoc_start, size_kib=2 * SECTOR // 1024)
            elif row["name"] == "mram_main":
                row["size_kib"] = (self.high - self.area.mram_start) // 1024
        (self.copy / "metadata" / "e1m_modules" / f"{self.sku}.yaml").write_text(
            yaml.safe_dump(preset), encoding="utf-8")
        atoc_bytes.REGION = self.area
        program = atoc_bytes.Prog(HE.encode(), 0x43, b"never started " * 700, address=self.low)
        package, said = atoc_bytes.package(atoc_bytes.DEVICE, program)
        row = bytes(2 * SECTOR - len(package)) + package
        other = atoc_bytes.package(atoc_bytes.DEVICE, program, signature=b"OEMTOC02")[0]
        self.lists = bad_lists(row, self.area, bytes(2 * SECTOR - len(other)) + other)
        for name, bad, state in self.lists:
            whole = bytes(self.area.atoc_start - self.area.mram_start) + bad
            if table_of(whole, self.area).state != state:
                raise CannotRun(f"the made-up list \"{name}\" is not {state}")
        self.good = program.image.ljust(self.area.atoc_start - self.low, b"\0") + row
        text = "".join(f"0x0 0x20 32 APP TOC entry for {name} obj_address {at}\n"
                       for name, at in said.entries)
        text += f" - APP Package total size: {said.package_size} bytes\n"
        build = self._project(
            "good", [(self.low, program.image)], self.high - len(package), package, text)
        self.good_image = self._image(build, self.copy, self.low, self.high)

    def _project(self, name: str, program: list[tuple[int, bytes]], at: int, data: bytes,
                 said: str = "") -> Path:
        """A build folder for one flash: `data` as the boot package, and at most one program. tan
        writes both in one session, so this can also put back any two parts of the memory."""
        project = self.output / "builds" / name
        build = project / "build"
        build.mkdir(parents=True)
        (build / "package.bin").write_bytes(data)
        args = {**self.flash_args, "atoc": "package.bin", "atoc_address": f"0x{at:08x}"}
        for address, image in program:
            (build / "app.bin").write_bytes(image)
            args["slot0_load_address"] = f"0x{address:08x}"
        if said:
            (build / "app-package-map.txt").write_text(said, encoding="latin-1")
        (build / "system-manifest.yaml").write_text(json.dumps({
            "schema_version": 1, "hw_info": {"sku": self.sku, "silicon": self.silicon},
            "slices": [{
                "core_id": HE, "os": "zephyr", "status": "ok", "flash_method": METHOD,
                "flash_args": args, "output_artefact": "app.bin" if program else "package.bin"}],
            "helper_mcus": [], "boot_order": []}), encoding="utf-8")
        return project

    # -- one tan each --

    def _in_time(self) -> None:
        limit = self.args.session_limit
        if limit is not None and self.session > limit and not self.returning:
            raise CannotRun(f"a J-Link session took longer than --session-limit ({limit:g} s): "
                            f"up to {self.session:.0f} s")

    def flash_once(self, stage: str, number: int, image: Image, sdk: Path, *,
                   core: str | None = HE, want: Expect | None = None, flags: str = "both",
                   resets: bool = False) -> dict[str, Any]:
        """One write, or one flash that must stop. Raises `CannotRun` when it failed. A wrong
        decision is a failure too, but then the old content can go back."""
        self.next = [*self._flash(image.project, sdk, core), *FLAGS[flags],
                     *([] if resets else ["--no-reset"])]
        self.want, self.resets, self.wrong, self.safe = want, resets, None, False
        before, self.changed = self.changed, True
        run = self.tan_run(stage, number, image.project, kind="flash", image=image)
        if run["result"] == FAILED and self.safe:
            self.hands_off, self.changed = False, before
            raise CannotRun("a flash failed before it wrote anything", f"see {run['output']}")
        if run["result"] != OK:
            raise CannotRun(
                f"a flash is not good, and it may have written. {LEAVE}", f"see {run['output']}")
        self.memory.wrote(image, {int(at, 16): digest for at, digest in run["held"].items()})
        self.writes["real" if sdk == self.sdk else "area"] += bool(run["held"])
        if self.wrong:
            run.update(result=FAILED, reason=self.wrong)
            self.save()
        say(f"{stage} {number}: {run['result']} {run['reason']}")
        self._in_time()
        if want is not None and want.stops:
            # tan says that it wrote nothing. The next flash would hide a write, so look now.
            self.compare(stage, image)
        return run

    def read(self, address: int, size: int) -> bytes:
        self.count += 1
        path = self.output / "runs" / f"memory-{self.count:03d}-{address:08X}.bin"
        self.next = ["probe", "dump", f"0x{address:08X}", f"0x{size:X}", "--out", str(path),
                     "--core", HE, "--project", self.args.project[0], "--sdk-root", str(self.sdk)]
        self.dumped = (address, size, path)
        run = self.tan_run("read-back", self.count, self.args.project[0], kind="dump")
        if run["result"] != OK:
            self.hands_off |= run["result"] == brt.CHANGED  # never write to another board
            raise CannotRun("the flash memory could not be read back", f"see {run['output']}")
        self._in_time()
        return path.read_bytes()

    def _read_into(self, whole: bytes, sectors: list[int]) -> bytes:
        """`whole` with these sectors read from the board."""
        out = bytearray(whole)
        for at, size in ranges_of(sectors):
            for part in range(at, at + size, DUMP_BYTES):
                data = self.read(part, min(DUMP_BYTES, at + size - part))
                offset = part - self.region.mram_start
                out[offset : offset + len(data)] = data
        return bytes(out)

    def read_all(self) -> bytes:
        size = self.region.end - self.region.mram_start
        return self._read_into(bytes(size), sectors_in([(self.region.mram_start, self.region.end)]))

    def differing(self, whole: bytes) -> tuple[bytes, list[int]]:
        """`whole` and the sectors in which the board is not as expected. A read of a running board
        can have wrong words, so such a sector is read once more, and that read decides."""
        first = self.memory.differing(whole)
        if not first:
            return whole, []
        whole = self._read_into(whole, first)
        wrong = self.memory.differing(whole)
        if good := len(set(first) - set(wrong)):
            self.reread += good
            say(f"{good} sectors had wrong words in the first read and are right in the second one")
        return whole, wrong

    def compare(self, name: str, image: Image | None = None) -> None:
        """The whole flash memory, or only what a flash of `image` would have changed."""
        if image is None:
            whole = self.read_all()
        else:
            places = [*image.sizes.items(), *((at, size) for at, size, _d in self.memory.signed)]
            whole = self._read_into(
                bytes(self.memory.data), sectors_in([(at, at + size) for at, size in places]))
        whole, wrong = self.differing(whole)
        if wrong:
            found = ("the flash memory is not what this test wrote: "
                     f"{len(wrong)} sectors differ in two reads, the first at 0x{wrong[0]:08X}")
            self.failures.append(f"{name}: {found}")
            self.hands_off = True
            raise CannotRun(f"{found}. {LEAVE}")
        if image is None and not self.memory.accept(whole):
            self.report.problems.append(
                f"{name}: a part of an earlier boot list was not compared")

    def bring(self, stage: str, target: bytes, sdk: Path) -> None:
        """Write what differs from `target`, the list last. The program that can be running comes
        in the last session together with the list, so that no session has to stop a core whose
        program is already gone."""
        parts = ranges_of(self.memory.sectors_to_write(target))
        blobs = [(at, target[at - self.region.mram_start :][:size]) for at, size in parts]
        low, high = self.region.mram_start, self.region.end
        if sdk != self.sdk:
            low, high = self.low, self.high
        elif self.he_at is not None:
            blobs[:-1] = sorted(blobs[:-1], key=lambda b: b[0] <= self.he_at < b[0] + len(b[1]))
        for step in [[b] for b in blobs[:-2]] + ([blobs[-2:]] if blobs else []):
            self.count += 1
            project = self._project(f"{self.count:03d}", step[:-1], *step[-1])
            self.flash_once(stage, self.count, self._image(project, sdk, low, high), sdk)

    def way_back(self, sdk: Path) -> None:
        """tan read each of these writes back with the core halted. Only after that, the reset: the
        core still runs in the memory that was replaced, and a full read of a core that has crashed
        has wrong words."""
        flashes, self.returning = len(self.report.runs), True
        self.bring("way back", self.before, sdk)
        if sdk == self.sdk and len(self.report.runs) > flashes:
            self.reset()
        self.compare("way back")
        self.changed = self.returning = False

    def reset(self) -> None:
        self.next = ["reset", "--project", self.args.project[0]]
        out = self.output / "runs" / "reset.json"
        # `writes`: a reset that is cut off could hold the board in reset, so it is never stopped.
        ended = brt.run_program(self._argv(self.command("reset", "")), out,
                                out.with_suffix(".stderr.txt"), 300, self.stop, writes=True)
        envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
        self.hands_off |= ended.returncode is None or jlink_left_running(envelope)
        if (ended.returncode != 0 or _dict(envelope).get("command") != "reset"
                or _dict(envelope).get("ok") is not True or self.hands_off):
            raise CannotRun("the old content is written back and every write was good, but the "
                            "reset after it is not confirmed", f"see {out}")
        if RETRY_CODES & set(issue_codes(envelope)):
            self.failures.append("way back: the J-Link session of the reset was repeated")
        time.sleep(BOOT_S)

    # -- the groups --

    def begin(self) -> None:
        """The content of the board, read two times or equal to the reference."""
        whole = self.read_all()
        self.before = self.reference or whole
        self.memory = Memory(self.region.mram_start, bytearray(self.before), [])
        if self.reference is None:
            wrong = self.memory.differing(self.read_all())
        else:
            wrong = self.differing(whole)[1]
        if wrong:
            raise CannotRun("the board does not hold the reference file" if self.reference
                            else "two reads of the flash memory are not equal")
        self.old_file.write_bytes(self.before)
        if set(self.args.group) - set(REAL):
            file = self.args.area_content
            content = Path(file).read_bytes() if file else None
            if problem := area_problem(self.low, self.high, self.before, self.region, content):
                raise CannotRun(problem)
        say("This test cannot see data that no boot list names, such as files that a program has "
            "saved. Before a write it only knows what the board's list says. The whole old content "
            f"is in {self.old_file}")

    def restore(self) -> None:
        """Only the way back. The board can hold anything, so nothing is compared before."""
        self.old_file, self.before = Path(self.args.reference).resolve(), self.reference
        self.memory = Memory(self.region.mram_start, bytearray(self.read_all()), [])
        say("THIS REPLACES EVERYTHING IN THE FLASH MEMORY THAT DIFFERS FROM THE REFERENCE FILE.")
        self.way_back(self.sdk)
        self.report.finished = True

    def runs(self, name: str) -> range:
        return range(1, self.counts[name] + 1)

    def group_linux(self, name: str) -> None:
        only, stops, image = self.args.flags, self.args.flags != "both", self.real[0, HE]
        want = with_state(Expect(
            self.region, verdict=ASK, because=LOST, names=None, stops=stops), self.before)
        for n in self.runs(name):
            if self.over():
                return
            run = self.flash_once(name, n, image, self.sdk, want=want, flags=only)
            self.pending.append((run, want))
        if stops and not self.over():
            want = replace(want, stops=False)
            run = self.flash_once(f"{name} with the option", 1, image, self.sdk, want=want)
            self.pending.append((run, want))

    def compare_names(self) -> None:
        """The new list was read back, so now it is known which programs it does not have."""
        if self.over():
            return
        names = names_in(self.before, bytes(self.memory.data), self.real[0, HE], self.region)
        for run, want in self.pending:
            envelope = parse_envelope(Path(run["output"]).read_text(encoding="utf-8"))
            if problem := list_problem(envelope, replace(want, names=names)):
                run.update(result=FAILED, reason=problem)
        self.pending = []
        self.save()

    def group_real(self, name: str) -> None:
        only, stops = self.args.flags, self.args.flags != "both"
        good = Expect(self.region, programs=frozenset({HE}))
        both = replace(good, programs=frozenset({HE, HP}))
        asks = replace(both, verdict=ASK, because=LOST, names=([HP], [], []), stops=stops)
        first = HE if name == "B1" else None
        self.flash_once(f"{name} preparation", 1, self.real[0, first], self.sdk, core=first,
                        resets=True)
        alone = False  # the list on the board has only m55_he
        for n in self.runs(name):
            if self.over():
                return
            if name == "B1":  # the same program again, then the other one
                version, core, want = n // 2 % 2, HE, good
            elif n % 3 == 2:
                version, core, want = n % 2, HE, asks
            else:  # two times in a row
                version, core, want = n % 2, None, good if alone else both
            self.flash_once(name, n, self.real[version, core], self.sdk, core=core, want=want,
                            flags=only, resets=True)
            alone = want is asks and not stops

    def control(self) -> None:
        """With the good list tan must find nothing to ask. So a question in B4 and B5 comes from
        the list."""
        start = self.region.mram_start
        self.with_good = (
            self.before[: self.low - start] + self.good + self.before[self.high - start :])
        self.bring("area preparation", self.with_good, self.copy)
        self.flash_once("good list", 1, self.good_image, self.copy, flags=self.args.flags,
                        want=with_state(Expect(self.area), self.with_good[: self.high - start]))

    def group_area(self, name: str) -> None:
        only, stops = self.args.flags, self.args.flags != "both"
        lists = self.lists if name == "B5" else [
            ("0x00", bytes(2 * SECTOR), "empty"), ("0xFF", b"\xff" * 2 * SECTOR, "empty")]
        good, at = self.with_good, self.area.atoc_start - self.region.mram_start
        for n in self.runs(name):
            if self.over():
                return
            _name, row, state = lists[(n - 1) % len(lists)]
            self.bring(f"{name} preparation", good[:at] + row + good[at + len(row) :], self.copy)
            want = Expect(self.area, state, ASK, NOT_READABLE, stops=stops)
            self.flash_once(name, n, self.good_image, self.copy, flags=only, want=with_state(
                want, bytes(self.memory.data[: self.high - self.region.mram_start])))

    def over(self) -> bool:
        """No more counted runs. The old content still goes back."""
        return bool(self.stop.count) or any(r["result"] != OK for r in self.report.counted())

    def _groups(self, names: list[str], sdk: Path) -> None:
        for name in names:
            if self.over():
                break
            {"B1": self.group_real, "B2": self.group_real, "B3": self.group_linux}.get(
                name, self.group_area)(name)
            self.compare(name)
            self.checked.append(name)
            if name == "B3":
                self.compare_names()
        self.way_back(sdk)

    def _go(self) -> None:
        self.report.system = brt.system_name()
        self.prepare()
        if self.args.restore:
            self.restore()
            return
        self.begin()
        if (area := [g for g in self.args.group if g not in REAL]) and not self.over():
            self.control()
            self._groups(area, self.copy)
        if (real := [g for g in REAL if g in self.args.group]) and not self.over():
            self._groups(real, self.sdk)
        self.report.finished = not self.over()

    def run(self) -> int:
        code = super().run()
        if self.changed:
            say(f"THE BOARD DOES NOT HOLD ITS OLD CONTENT. The old content is in {self.old_file}")
            if self.hands_off:
                say(f"{LEAVE} {WAIT}")
            else:
                say("Every write so far was good. This command writes the old content back:\n  "
                    + self.restore_command())
        return code

    def restore_command(self) -> str:
        """Without --session-limit: the way back must not stop half-way because it is slow."""
        args = self.args
        argv = [sys.executable, os.path.abspath(__file__), "--restore",
                "--reference", str(self.old_file), "--project", args.project[0],
                "--sdk-root", str(Path(args.sdk_root).resolve()), "--tan", self.tan, *self._probe()]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def _area(text: str) -> tuple[int, int]:
    if not re.fullmatch(r"0x[0-9A-Fa-f]{8}-0x[0-9A-Fa-f]{8}", text):
        raise argparse.ArgumentTypeError("write it as 0xSTART-0xEND with 8 digits each; END is the "
                                         "first address after the area")
    low, high = (int(part, 16) for part in text.split("-"))
    return low, high


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 < value < 3600:
        raise argparse.ArgumentTypeError("give a number of seconds")
    return value


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Check on a real board that `tan flash` judges the boot list right.",
        epilog="Exit code: 0 all groups passed with --flags none, 1 fail, 2 could not run or "
               "incomplete, 3 what was run is good, but it was not the whole test. See "
               "docs/board-repeat-test.md.", allow_abbrev=False)
    p.add_argument("--tan", default="tan", help="the tan program to test (default: tan)")
    p.add_argument("--group", action="append", choices=list(RUNS),
                   help="run only this group; repeatable (default: B4 and B5, and all with "
                        "--replace-programs)")
    p.add_argument("--replace-programs", action="store_true",
                   help="allow B1, B2 and B3, which REPLACE the programs and the boot list on the "
                        "board")
    p.add_argument("--reference", metavar="FILE",
                   help="a copy of the whole flash memory; B1, B2, B3 and --restore need it")
    p.add_argument("--restore", action="store_true",
                   help="run no test, only write --reference back to the board and reset it")
    p.add_argument("--area", type=_area, metavar="START-END",
                   help="free flash memory for the made-up lists of B4 and B5; it is written")
    p.add_argument("--area-content", metavar="FILE",
                   help="what the area holds now, if it is not blank")
    p.add_argument("--flags", choices=list(FLAGS), default="both",
                   help="the options of a counted flash: both (--confirm --atoc-unqueryable; tan "
                        "writes, only its decision is judged, and one run for each case), confirm, "
                        "or none (tan must stop by itself; all runs)")
    p.add_argument("--project", action="append", required=True, metavar="DIR",
                   help="a built project for m55_he; B1 and B2 need two that differ, B2 also with "
                        "m55_hp")
    p.add_argument("--sdk-root", required=True, metavar="DIR", help="the alp-sdk of the projects")
    p.add_argument("--session-limit", type=_seconds, metavar="S",
                   help="stop after a tan command in which a J-Link session can have taken longer")
    p.add_argument("--probe-usb-path",
                   help="passed to tan, for a bench with several probes (Linux)")
    p.add_argument("--probe-serial", help="passed to tan, for a bench with several probes")
    p.add_argument("--output", metavar="DIR",
                   help="new folder for the results (default: board-boot-list-test-<time>)")
    return p


def _check(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Choose the groups, and refuse options that do not fit together."""
    if args.restore:
        if args.group or args.area or args.replace_programs or not args.reference:
            p.error("--restore needs --reference and takes no group, --area or --replace-programs")
        args.group = []
        return
    chosen = set(args.group or (RUNS if args.replace_programs else ("B4", "B5")))
    args.group = [g for g in RUNS if g in chosen]
    if chosen & set(REAL) and not (args.replace_programs and args.reference):
        p.error("B1, B2 and B3 replace the programs on the board: they need --replace-programs and "
                "--reference")
    if chosen - set(REAL) and not args.area:
        p.error("B4 and B5 need --area")
    if len(args.project) > 2 or (chosen & {"B1", "B2"} and len(args.project) != 2):
        p.error("B1 and B2 need --project twice, with two projects that differ")


def main(argv: list[str] | None = None) -> int:
    if sys.platform not in ("linux", "win32"):
        say("The board boot list test does not run here: it is untested on this system.")
        return EXIT_INCOMPLETE
    p = parser()
    args = p.parse_args(argv)
    args.given = sys.argv[1:] if argv is None else argv
    _check(p, args)
    tan = shutil.which(args.tan)
    if tan is None:
        p.error(f"no program named {args.tan!r} was found")
    args.project = [str(Path(d).resolve()) for d in args.project]
    output = Path(args.output or time.strftime(
        "board-boot-list-test-%Y%m%dT%H%M%SZ", time.gmtime())).resolve()
    os.environ["ALP_FLASH_REQUIRE_DPIDR"] = "1"  # tan refuses a write without a chip ID check
    stop = StopRequests()
    stop.install()
    try:
        if output.exists() and any(output.iterdir()):
            p.error("the --output folder is not empty")
        (output / "runs").mkdir(parents=True, exist_ok=True)
        return Test(args, os.path.abspath(tan), output, stop).run()
    except OSError as err:
        say(f"Cannot go on: {err}")
        return EXIT_INCOMPLETE


if __name__ == "__main__":
    sys.exit(main())
