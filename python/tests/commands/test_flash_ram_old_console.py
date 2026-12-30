# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan flash --ram --ram-console` never takes the text of an earlier program for the result
of this run. RAM keeps that text, and Zephyr clears it only when `ram_console_buf` is in `.bss` and the
program comes that far. No hardware: `Board` has a memory that only the commands of a script change."""
from __future__ import annotations

import os
import re
from dataclasses import replace

import pytest

from tan.commands import jlink_runner
from tan.commands.jlink_process import Spawned
from tan.core import ram_console_clear, ram_run
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, CONSOLE_ADDR, FakeJlink, _codes, _run, _setup, make_bin, make_elf,
)
from tests.core.jlink_pin import honour_pin
from tests.core.ram_console_answers import dump, with_clears, with_console
from tests.core.ram_fault_answers import NO_ANSWER, SVCALL, THREAD

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

SIZE = 0x40
OLD = b"old\nRESULT PASS\n"
FAILED = "flash.ram-failed"


class Board(FakeJlink):
    """`prints`: what the new program writes to the start of the console after `go`. `keeps`: a write of
    the zeros that does not reach the memory. `answer`: changes the output of the load session."""

    def __init__(self, monkeypatch, old=OLD, prints=b"", keeps=False, answer=lambda out: out, **kw):
        super().__init__(monkeypatch, **kw)
        self.memory, self.prints, self.keeps, self.answer = bytearray(old.ljust(SIZE, b"\0")), prints, keeps, answer
        monkeypatch.setattr(jlink_runner, "spawn", self.play)

    def play(self, argv, script, timeout, exe, **kw):
        if self.kind(script) != "load":
            self.console = bytes(self.memory)
            return self._spawn(argv, script, timeout, exe, **kw)
        self._record(argv, script, exe)
        for path, address in re.findall(r"^loadbin (\S*zeros-\d\S*) 0x([0-9A-F]+), noreset$", script, re.M):
            data, at = open(path.strip('"'), "rb").read(), int(address, 16) - CONSOLE_ADDR
            assert 0 <= at and at + len(data) <= SIZE and not any(data)
            if not self.keeps:
                self.memory[at:at + len(data)] = data
        out = honour_pin(script, with_clears(CLEAN_LOAD, script, bytes(self.memory)))
        self.memory[:len(self.prints)] = self.prints
        return Spawned(stdout=self.answer(f"S/N: 999000001\n{out}"), returncode=0)


def _ram_run(tmp_path, monkeypatch, **kw):
    _setup(tmp_path, monkeypatch, **{k: kw.pop(k) for k in ("elf", "binary") if k in kw})
    run = {k: kw.pop(k) for k in ("ram_console", "dry_run", "confirm_flag") if k in kw}
    board = Board(monkeypatch, **kw)
    rc, data, issues, lines, _s = _run(tmp_path, **{"ram_console": True, **run})
    return board, rc, data["entries"][0], _codes(issues), lines


# `--wait` was too short, or the program hangs before its console starts; and the state of the core.
@pytest.mark.parametrize("core", [THREAD, NO_ANSWER], ids=["runs", "core not read"])
@pytest.mark.parametrize("old", [OLD, b"RESULT FAIL: 3\n"])
def test_a_program_that_printed_nothing_has_no_result(tmp_path, monkeypatch, core, old):
    _board, rc, entry, codes, _l = _ram_run(tmp_path, monkeypatch, old=old, core=core)
    console = entry["ramConsole"]
    assert (console["result"], console["resultLine"], console["text"]) == (None, None, "")
    assert rc == 0 and "flash.ram-console-empty" in codes


def test_the_end_of_an_older_and_longer_text_is_gone(tmp_path, monkeypatch):
    """A console that Zephyr never clears: the program prints from its start on, over the old text."""
    _board, rc, entry, _c, _l = _ram_run(
        tmp_path, monkeypatch, old=b"a longer line\nRESULT PASS\n", prints=b"starting ...\n")
    assert rc == 0 and entry["ramConsole"]["text"] == "starting ...\n"
    assert entry["ramConsole"]["result"] is None


def test_a_system_call_and_an_old_error_line_are_no_crash(tmp_path, monkeypatch):
    _board, rc, _e, codes, _l = _ram_run(
        tmp_path, monkeypatch, old=b"ASSERTION FAIL [p] @ a.c:12\n", core=SVCALL)
    assert rc == 0 and "flash.ram-program-crashed" not in codes


@pytest.mark.parametrize("prints, rc, result", [
    (b"RESULT PASS\n", 0, "pass"), (b"RESULT FAIL: 1\n", 1, "fail")])
def test_the_result_of_this_program_counts(tmp_path, monkeypatch, prints, rc, result):
    board, got, entry, _c, _l = _ram_run(tmp_path, monkeypatch, prints=prints)
    assert got == rc and entry["ramConsole"]["result"] == result
    # In the one load session.
    assert [board.kind(s) for s in board.scripts] == ["preflight", "check", "halt", "load", "read"]
    assert entry["message"].count("RAM console (64 B) cleared before the start") == (rc == 0)


NOT_PROVEN = {
    "the zeros did not arrive": {"keeps": True},
    "no answer to mem8": {"answer": lambda out: re.sub(r"(J-Link>mem8 .*\n)(?:2000.*\n)+", r"\1", out)},
    "one line of mem8 is missing": {"answer": lambda out: re.sub(r"20001010 = .*\n", "", out, count=1)},
    "J-Link did not run the lines": {
        "answer": lambda out: re.sub(r"J-Link>loadbin \S*zeros(?s:.*?)(?=J-Link>setpc)", "", out)},
    "only a later read has zeros": {"answer": lambda out: re.sub(
        r"(J-Link>mem8 .*\n(?:2000.*\n)+)(?s:(.*?))(J-Link>exit)", r"\2\1\3", out)},
}


@pytest.mark.parametrize("why", NOT_PROVEN)
@pytest.mark.parametrize("prints", [b"", b"RESULT PASS\n", b"RESULT FAIL: 1\n"])
def test_without_the_proof_a_text_gives_no_result(tmp_path, monkeypatch, why, prints):
    kw = {"old": b"RESULT PASS\n", **NOT_PROVEN[why]}
    kw["keeps"] = True
    _board, rc, entry, codes, _l = _ram_run(tmp_path, monkeypatch, prints=prints, **kw)
    assert rc == 1 and entry["status"] == "failed" and codes[0] == FAILED
    assert ("does not prove that the RAM console was cleared before the start. So its text can be from an "
            "earlier program, and this run has no result. Run the command again.") in entry["message"]
    assert entry["ramConsole"]["result"] is None and "RESULT" in entry["ramConsole"]["text"]
    assert entry["ram"]["loaded"] and entry["ram"]["started"]


def test_an_empty_console_needs_no_proof(tmp_path, monkeypatch):
    _board, rc, entry, codes, _l = _ram_run(tmp_path, monkeypatch, old=b"", **NOT_PROVEN["no answer to mem8"])
    assert rc == 0 and entry["ramConsole"]["result"] is None and "flash.ram-console-empty" in codes
    assert "cleared" not in entry["message"]


@pytest.mark.parametrize("dhcsr, words", [
    ("01130003", "so tan cannot tell whether the console text is from this image"),
    ("05190001", "The text in the RAM console can be from another program.")])
def test_a_stopped_core_without_the_proof(tmp_path, monkeypatch, dhcsr, words):
    _board, rc, entry, codes, _l = _ram_run(
        tmp_path, monkeypatch, keeps=True, answer=lambda out: out.replace("05110001", dhcsr))
    assert rc == 1 and codes[0] == FAILED and words in entry["message"]


SIZE_0 = make_elf(symbols={"ram_console_buf": (CONSOLE_ADDR, 0)})


@pytest.mark.parametrize("prints", [b"RESULT PASS\n", b"RESULT FAIL: 1\n"])
def test_a_console_without_a_size_is_not_cleared_and_gives_no_result(tmp_path, monkeypatch, prints):
    """tan reads 0x600 bytes then. A write of so many zeros could hit other data."""
    image = ram_run.plan_ram_image(ram_run.parse_elf(SIZE_0), make_bin())
    assert image.console == (CONSOLE_ADDR, 0x600) and ram_console_clear.spans(image) == []
    assert not ram_console_clear.proven("J-Link>setpc 0x100\n", image)
    _setup(tmp_path, monkeypatch, elf=SIZE_0)
    jl = FakeJlink(monkeypatch, console=prints)

    def spawn(argv, script, *a, **kw):
        out = jl._spawn(argv, script, *a, **kw)
        if jl.kind(script) == "read":
            out.stdout = with_console(out.stdout, CONSOLE_ADDR, prints.ljust(0x600, b"\0"))
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    entry = data["entries"][0]
    assert "zeros-" not in "".join(jl.scripts) and "cleared before" not in entry["message"]
    assert rc == 1 and _codes(issues)[0] == FAILED and entry["ramConsole"]["result"] is None
    assert entry["ramConsole"]["text"] == prints.decode()
    assert entry["message"].endswith(
        "the ELF file gives ram_console_buf the size 0, so tan did not clear the RAM console. So its text can "
        "be from an earlier program, and this run has no result. Build the image with a ram_console_buf that "
        "has a size, then run the command again.")


@pytest.mark.parametrize("which", ["image.bin", "zeros-0.bin"])
def test_every_loadbin_must_say_that_it_skipped_the_reset(tmp_path, monkeypatch, which):
    """The answer to the zeros does not stand for the answer to the image."""
    said = "'loadbin': Skipping reset & halt of MCU before download.\n"
    _board, rc, entry, codes, _l = _ram_run(
        tmp_path, monkeypatch, prints=b"RESULT PASS\n",
        answer=lambda out: re.sub(rf"(J-Link>loadbin \S*{which}.*\n){re.escape(said)}", r"\1", out))
    assert rc == 1 and codes[0] == FAILED and "loaded" not in entry["ram"]
    assert "J-Link did not say `Skipping reset & halt" in entry["message"]


def test_the_lines_stand_between_the_load_and_the_start(tmp_path, monkeypatch):
    board, _rc, entry, _c, lines = _ram_run(tmp_path, monkeypatch, dry_run=True)
    script = entry["plan"]["jlinkScript"]
    at = next(n for n, line in enumerate(script) if "zeros-0.bin" in line)
    assert re.fullmatch(r"loadbin \S+zeros-0\.bin 0x20001000, noreset", script[at])
    assert script[at - 1] == "mem32 0x0, 0x2" and script[at + 1:at + 3] == ["mem8 0x20001000, 0x40", "setpc 0x100"]
    assert board.scripts == [] and "RAM console (64 B) cleared before the start" in "\n".join(lines)


@pytest.mark.parametrize("kw", [{"ram_console": False}, {"elf": make_elf()}])
def test_nothing_is_cleared_when_tan_does_not_read_the_console(tmp_path, monkeypatch, kw):
    board, rc, entry, _c, lines = _ram_run(tmp_path, monkeypatch, **kw)
    assert rc == 0 and bytes(board.memory).startswith(OLD)
    assert "zeros-" not in "".join(board.scripts) and "cleared before" not in "\n".join(lines)
    assert "zeros-" not in "\n".join(entry["plan"]["jlinkScript"])


# ── the range ───────────────────────────────────────────────────────────────


def _image(console, base=0x02000000, size=0x100, clears=None):
    image = ram_run.RamImage(base, base + 0x100, 0x20003000, base + 0x101, size, console)
    parts = ram_console_clear.spans(image) if clears is None else clears
    return replace(image, clears=tuple(("z", address, length) for address, length in parts))


@pytest.mark.parametrize("console, spans", [
    (None, []), ((0x20001000, 0x40), [(0x20001000, 0x40)]),
    ((0x02000100, 0x40), [(0x02000100, 0x40)]), ((0x01FFFFC0, 0x40), [(0x01FFFFC0, 0x40)]),
    # The part in the image stays as the load wrote it.
    ((0x02000010, 0x40), []), ((0x020000F0, 0x40), [(0x02000100, 0x30)]),
    ((0x01FFFFF0, 0x40), [(0x01FFFFF0, 0x10)]),
    ((0x01FFFFF0, 0x200), [(0x01FFFFF0, 0x10), (0x02000100, 0xF0)])])
def test_zeros_never_go_into_the_image(console, spans):
    assert ram_console_clear.spans(_image(console)) == spans


def test_the_proof_needs_every_byte_before_the_start():
    image = _image((0x20001000, 0x10000), 0x0)
    script = ram_run.load_script(["connect"], "i.bin", image)
    assert script.count("mem8 0x20001000, 0x10000\n") == 1
    good = f"J-Link>mem8 0x20001000, 0x10000\n{dump(0x20001000, bytes(0x10000))}"
    start = "J-Link>setpc 0x100\n"
    assert ram_console_clear.proven(good + start, image)
    assert not ram_console_clear.proven(start + good, image)
    assert not ram_console_clear.proven(good[:-60] + start, image)  # without the last bytes
    assert not ram_console_clear.proven(good.replace("20007FF0 = 00", "20007FF0 = 41") + start, image)
    assert not ram_console_clear.proven(good + start, _image((0x20001000, 0x10000), 0x0, clears=[]))
    assert ram_console_clear.proven(start, _image((0x02000010, 0x40)))  # the load wrote all of it


def test_a_control_character_in_the_name_of_a_file_is_refused():
    image = ram_run.RamImage(0, 0x100, 0x20003000, 0x101, 64, (0x20001000, 0x40),
                             clears=(("z\nerase", 0x20001000, 0x40),))
    with pytest.raises(ram_run.RamRunError):
        ram_run.load_script(["connect"], "i.bin", image)


def test_the_console_counts_as_memory_of_the_image():
    """Only a symbol names it here, no section: the check for a Linux in SRAM0 must know it."""
    from tan.core import ram_shared_memory as shared

    data = make_elf(symbols={"ram_console_buf": (0x02001000, 0x40)})
    elf = ram_run.parse_elf(data)
    image = ram_run.plan_ram_image(elf, make_bin())
    assert (0x02001000, 0x02001040) in shared.used_memory(elf, data, image)
