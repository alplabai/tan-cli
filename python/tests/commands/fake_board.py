# SPDX-License-Identifier: Apache-2.0
"""A board with MRAM for the fake J-Links of the Flow D tests (tan-cli#1712).

`answer` completes a given J-Link output: it reads and writes the simulated MRAM as the script
says, and adds the lines for the sector reads and for the check of the old data.

`run` is a whole J-Link of its own. It behaves like the real one where that matters: `loadbin`
rewrites whole 16 KiB sectors with 0xFF around the file, and a `verifybin` after another access to
the same sector in the same process only checks a cache."""
from __future__ import annotations

import dataclasses
import re
import shlex
from pathlib import Path

SECTOR = 16 * 1024
DHCSR = "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = {} \n"
HALTED, RUNNING = "00130003", "01010001"
_WORD = re.compile(r"E000EDF0 = [0-9A-F]{8} ?\n")


def _last_word(text):
    return next(reversed(list(_WORD.finditer(text))), None)


def parse(script):
    """`[(command, file, address, size), ...]` of the lines that touch the memory."""
    out = []
    for line in script.splitlines():
        words = shlex.split(line.replace("\\", "\\\\").replace(",", " "))
        if words and words[0] in ("loadbin", "savebin", "verifybin"):
            size = int(words[3], 16) if words[0] == "savebin" else None
            out.append((words[0], words[1], int(words[2], 16), size))
    return out


def with_new_checks(script, text):
    """The output of a good write with the answers to the `verifybin` lines after its `loadbin`."""
    lines = script.splitlines()
    first = next((i for i, line in enumerate(lines) if line.startswith("loadbin ")), len(lines))
    new = [line for line in lines[first:] if line.startswith("verifybin ")]
    if not new or any(f"J-Link>{line}\n" in text for line in new):
        return text
    word = _last_word(re.split("J-Link>loadbin|Downloading file", text)[0])
    end = re.compile(r"J-Link>(RSetType|exit)|\n?Script processing").search(
        text, word.end() if word else 0)
    at = end.start() if end else len(text)
    said = "".join(f"J-Link>{line}\nVerify successful.\n" for line in new)
    return text[:at] + said + text[at:]


class Board:
    """`stuck`: the registers that a `w4` does not change. J-Link does not say so (tan-cli#1754)."""

    def __init__(self, stuck=()):
        self.sectors: dict[int, bytearray] = {}
        self.stuck = set(stuck)

    def _register(self, line):
        """The answer to `w4`, and to a `mem32` of the watchdog; `""` for any other line. A write to LOAD
        also sets VALUE, which follows it."""
        words = line.replace(",", " ").split()
        if words[:1] == ["w4"]:
            address, value = int(words[1], 16), int(words[2], 16)
            if address not in self.stuck:
                self.poke(address, value.to_bytes(4, "little") * (2 if address == 0x40100000 else 1))
            return f"Writing {value:08X} -> {address:08X}\n"
        if words[:2] in (["mem32", "0x40100000"], ["mem32", "0x40100008"]):
            data = self.read(int(words[1], 16), 4 * int(words[2], 16))
            shown = " ".join(data[i : i + 4][::-1].hex().upper() for i in range(0, len(data), 4))
            return f"{words[1][2:]} = {shown} \n"
        return ""

    def _sector(self, base):
        if base not in self.sectors:  # never 0xFF, and other data in every sector
            seed = base // SECTOR
            self.sectors[base] = bytearray((i * 7 + (i >> 8) + seed) & 0x7F for i in range(SECTOR))
            if base == 0x40100000:  # the watchdog of the old program runs
                self.sectors[base][8:12] = b"\x03\x00\x00\x00"
        return self.sectors[base]

    def read(self, address, size):
        out = bytearray()
        while size:
            base = address - address % SECTOR
            part = self._sector(base)[address - base : address - base + size]
            out += part
            address, size = address + len(part), size - len(part)
        return bytes(out)

    def poke(self, address, data):
        """Change bytes as a program on the chip does."""
        for i, value in enumerate(data):
            at = address + i
            self._sector(at - at % SECTOR)[at % SECTOR] = value

    def load(self, address, data):
        """J-Link's MRAM loader."""
        first, end = address - address % SECTOR, address + len(data)
        for base in range(first, end, SECTOR):
            self.sectors[base] = bytearray(b"\xff" * SECTOR)
        self.poke(address, data)

    def answer(self, script, outcome):
        """`outcome` with the effects of `script` and J-Link's lines for them."""
        stream = "stdout" if outcome.stdout else "stderr"
        text = self.text(script, getattr(outcome, stream), outcome.success)
        return dataclasses.replace(outcome, **{stream: text})

    def text(self, script, text, success=True):
        """The same for the output alone."""
        commands = parse(script)
        if not text:
            return text
        if any(c[0] == "loadbin" for c in commands):
            return self._write(script, commands, text, success)
        if any(c[0] == "savebin" for c in commands) and (success or "= 0" in text):
            echoes = "".join(self._save(c) for c in commands)
            word = _last_word(text)
            if word:  # the halt check
                return text[: word.end()] + echoes + text[word.start() - 29 :]
            state = DHCSR.format(HALTED if "\nh\n" in script else RUNNING)
            return state + echoes + state + text
        return text

    def _save(self, command):
        _name, path, address, size = command
        Path(path).write_bytes(self.read(address, size))
        return f"J-Link>savebin {path} 0x{address:08X} 0x{size:X}\nReading {size} bytes from " \
               f"addr 0x{address:08X} into file...O.K.\n"

    def _write(self, script, commands, text, success):
        if success or re.search("J-Link>loadbin|Downloading file", text):
            for name, path, address, _size in commands:
                if name == "loadbin":
                    self.load(address, Path(path).read_bytes())
        word = _last_word(re.split("J-Link>loadbin|Downloading file", text)[0])
        lines = script.splitlines()
        first = next(i for i, line in enumerate(lines) if line.startswith("loadbin "))
        checks = "".join(
            f"J-Link>{line}\nVerify successful.\n"
            for line in lines[:first] if line.startswith("verifybin "))
        text = text[: word.end()] + checks + text[word.end() :] if word else text
        return with_new_checks(script, text) if success and word else text

    def run(self, script, *, stop_at=None):
        """`(output, exit status)` of J-Link with `-ExitOnError 1`. `stop_at(line)` makes it
        crash before that line."""
        out, touched, good = ["SEGGER J-Link Commander V10.16\n"], set(), True
        commands = {}
        for line in script.splitlines():
            if line.startswith(("loadbin", "savebin", "verifybin")):
                commands[line] = parse(line)[0]
        for line in script.splitlines():
            if stop_at is not None and stop_at(line):
                return "".join(out), 139
            out.append(f"J-Link>{line}\n")
            out.append(self._register(line))
            if line.startswith("mem32 0xE000EDF0"):
                halted = any(o == "J-Link>h\n" for o in out)
                out.append(f"E000EDF0 = {HALTED if halted else RUNNING} \n")
            elif line in commands:
                good = self._command(commands[line], out, touched)
            if not good:
                break
        out.append("\nScript processing completed.\n")
        return "".join(out), 0 if good else 1

    def _command(self, command, out, touched):
        name, path, address, size = command
        if name == "savebin":
            self._save(command)
            out.append("O.K.\n")
            touched.add(address - address % SECTOR)
            return True
        data = Path(path).read_bytes()
        bases = set(range(address - address % SECTOR, address + len(data), SECTOR))
        if name == "loadbin":
            self.load(address, data)
            out.append("'loadbin': Skipping reset & halt of MCU before download.\nO.K.\n")
        elif not bases & touched and self.read(address, len(data)) != data:
            out.append(
                f"Verify failed @ address 0x{address:08X}.\nExpected 0E read 0F\n"
                "ERROR: Verify failed.\n")
            return False
        else:
            out.append("Verify successful.\n")
        if address >= 0x80000000:  # the cache is that of the flash memory
            touched |= bases
        return True
