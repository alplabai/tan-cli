# SPDX-License-Identifier: Apache-2.0
"""How the board boot list test puts the old content of a board back (tan-cli#1712): the writes, the
power cycle after them, `--restore`, and the marker that a write with an unknown result leaves.

`board_boot_list_test.py` is the program; `Test` there adds the groups to `WayBack`."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import board_repeat_test as brt
from board_boot_list_judge import SECTOR, Memory, judge_dump, raw_names, table_of
from board_repeat_judge import OK, jlink_left_running, parse_envelope
from board_repeat_test import WAIT, CannotRun, StopRequests, say
from tan.core.flash_backup import StoreError, default_store
from tan.core.flash_boot_list import ranges_of, sectors_in

HE, HP = "m55_he", "m55_hp"
#: Seconds from the power cycle to the first read, and between two tries to read after it.
BOOT_S, AGAIN_S = 10, 5
LEAVE = "Leave the board switched on, do not reset it, and start no other flash."
FORGET = "--forget-unclear-write"


# ── the marker ──────────────────────────────────────────────────────────────


def marker() -> Path:
    """In tan's own state folder, beside the records of its flashes."""
    try:
        return default_store(os.environ).parent / "board-boot-list-test-unclear.json"
    except StoreError as err:
        raise CannotRun("tan has no folder for its state", str(err)) from None


def check_marker() -> None:
    path = marker()
    if os.path.lexists(path):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = "it cannot be read"
        raise CannotRun(
            "an earlier run stopped and nobody knows what the board holds: leave the board on, "
            "read its whole flash memory with `tan probe dump`, compare it with the file that the "
            f"marker names as `oldContent`, and run this script with {FORGET} when both are equal "
            "or when you decide to go on without that", f"{path}: {text}")


class Forget(argparse.Action):
    """Remove the marker and do nothing else."""

    def __call__(self, parser: argparse.ArgumentParser, *_args: Any) -> None:
        try:
            path = marker()
            there = path.read_text(encoding="utf-8", errors="replace")
            path.unlink()
        except FileNotFoundError:
            parser.exit(0, "There is no marker.\n")
        except (CannotRun, OSError) as err:
            parser.exit(2, f"The marker could not be removed: {err}\n")
        parser.exit(0, f"The marker is removed. It said:\n{there}\n")


# ── the power cycle ─────────────────────────────────────────────────────────


def cycle_argv(command: str) -> list[str]:
    windows = os.name == "nt"  # there a backslash is a part of a path
    parts = shlex.split(command, posix=not windows)
    return [p.strip('"') for p in parts] if windows else parts


def cycle_problem(args: argparse.Namespace) -> str | None:
    """Why the power cycle at the end of this run could not be done, or `None`."""
    if args.power_cycle_command is None:
        if sys.stdin is not None and sys.stdin.isatty():
            return None
        return ("this run ends with a power cycle of the board: start it in a terminal, or give "
                "--power-cycle-command")
    try:
        argv = cycle_argv(args.power_cycle_command)
    except ValueError:
        argv = []
    return None if argv and shutil.which(argv[0]) else (
        "the program of --power-cycle-command was not found")


class WayBack(brt.Test):
    """What `Test` and `--restore` share. The fields are those of `Test`."""

    def _go(self) -> None:
        try:
            self._steps()
        except BaseException as err:
            self.hands_off |= self.writing
            if self.hands_off and self.changed:
                self._mark(err)
            raise

    def _mark(self, err: BaseException) -> None:
        """Before anything else is saved, so that a full disk or a second error cannot prevent it.
        An older marker stays."""
        args = self.args
        body = {"probe": args.probe_usb_path or args.probe_serial or self.serial or "not known",
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "unclear": str(err) if isinstance(err, CannotRun) else type(err).__name__,
                "run": str(self.output), "oldContent": str(self.old_file)}
        try:
            path = marker()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(body, indent=1) + "\n")
        except FileExistsError:
            pass
        except (CannotRun, OSError) as problem:
            say(f"The marker that stops the next run could not be written: {problem}")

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
        """tan reads each of these writes back with the core halted. After the real programs a full
        read needs a power cycle first: the core crashed when its program was replaced, `tan reset`
        does not bring it back, and a read of a crashed core has wrong words."""
        self.returning = True
        if sdk == self.sdk and self.memory.sectors_to_write(self.before):
            self.stop_hp()
        self.bring("way back", self.before, sdk)
        if sdk == self.sdk:
            self.changed, self.unproven = False, True
            self.power_cycle()
        self.compare("way back")
        self.changed = self.unproven = self.returning = False

    def stop_hp(self) -> None:
        """When the list on the board starts m55_hp, flash m55_he alone, with a reset. So nothing
        runs from the memory of m55_hp when that is written."""
        whole = bytes(self.memory.data)
        if self.real and table_of(whole, self.region).state == "ok" and HP in raw_names(
                whole, self.region):
            self.flash_once("way back, m55_hp off", 1, self.real[0, HE], self.sdk, resets=True)

    def power_cycle(self) -> None:
        command, detail = self.args.power_cycle_command, ""
        if command:
            out = self.output / "runs" / "power-cycle.txt"
            say("Every write is good. Now the board is switched off and on.")
            # Its own StopRequests: Ctrl-C must not end it while the board is off.
            ended = brt.run_program(cycle_argv(command), out, out.with_suffix(".stderr.txt"), 300,
                                    StopRequests())
            good, detail = ended.returncode == 0, f"see {out}"
        else:
            stops = self.stop.count
            say("Every write is good. SWITCH THE BOARD OFF, wait 10 seconds, switch it on again, "
                "and then press Enter.")
            try:
                input()
                good = self.stop.count == stops
            except (EOFError, KeyboardInterrupt):
                good = False
        if not good:
            raise CannotRun("the power cycle at the end is not confirmed", detail)
        self.wait_for_board()

    def wait_for_board(self) -> None:
        """Small reads until one is good. They are no runs of the test."""
        out = self.output / "runs" / "after-power-cycle.json"
        data, start = out.with_suffix(".bin"), self.region.mram_start
        for wait in (BOOT_S, *[AGAIN_S] * 10):
            time.sleep(wait)
            data.unlink(missing_ok=True)
            self.next = self._dump(start, SECTOR, data)
            ended = brt.run_program(self._argv(self.command("dump", "")), out,
                                    out.with_suffix(".stderr.txt"), self.args.dump_limit, self.stop)
            envelope = parse_envelope(out.read_text(encoding="utf-8", errors="replace"))
            if ended.returncode is None or jlink_left_running(envelope):
                break
            if judge_dump(ended.returncode, envelope, start, SECTOR, data)[0] == OK:
                return
        raise CannotRun("the board does not answer after the power cycle", f"see {out}")

    # -- `--restore` --

    def restore(self) -> None:
        """Only the way back, and only over memory that the test with these options writes."""
        self.old_file, self.before = Path(self.args.reference).resolve(), self.reference
        places = [place for image in self.real.values() for place in image.sizes.items()]
        ours = set(sectors_in([(at, at + size) for at, size in places]))
        if self.args.area:
            ours |= set(sectors_in([self.args.area]))
        self.memory = Memory(self.region.mram_start, bytearray(self.read_all()), [])
        if other := self._others(ours):  # a read of a running board can have wrong words
            self.memory.data = bytearray(self._read_into(bytes(self.memory.data), other))
            other = self._others(ours)
        if other:
            named = ", ".join(f"0x{at:08X}-0x{at + size:08X}" for at, size in ranges_of(other))
            raise CannotRun(f"{len(other)} sectors that a test with these options never writes are "
                            f"not as in the reference file, so nothing was written: {named}")
        say(f"{len(self.memory.sectors_to_write(self.before))} sectors differ from the reference "
            "file and are written now.")
        self.way_back(self.sdk)
        self.report.finished = True

    def _others(self, ours: set[int]) -> list[int]:
        return [at for at in self.memory.sectors_to_write(self.before) if at not in ours]

    def run(self) -> int:
        code = super().run()
        if self.changed:
            say(f"THE BOARD DOES NOT HOLD ITS OLD CONTENT. The old content is in {self.old_file}")
            if self.hands_off:
                say(f"{LEAVE} {WAIT}")
            else:
                say("Every write so far was good. This command writes the old content back:\n  "
                    + self.restore_command())
        elif self.unproven:
            say("The old content is written back, and tan read every write back. Only the compare "
                "after the power cycle is missing. This command does both again:\n  "
                + self.restore_command())
        return code

    def restore_command(self) -> str:
        """Without --session-limit: the way back must not stop half-way because it is slow."""
        args = self.args
        argv = [sys.executable, str(Path(__file__).resolve().with_name("board_boot_list_test.py")),
                "--restore", "--reference", str(self.old_file)]
        for project in args.project:
            argv += ["--project", project]
        if args.replace_programs:
            argv.append("--replace-programs")
        if args.area:
            argv += ["--area", "0x{:08X}-0x{:08X}".format(*args.area)]
        if args.power_cycle_command:
            argv += ["--power-cycle-command", args.power_cycle_command]
        argv += ["--sdk-root", str(Path(args.sdk_root).resolve()), "--tan", self.tan,
                 *(self._probe() or ["--probe-serial", self.serial or "NUMBER"])]
        return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
