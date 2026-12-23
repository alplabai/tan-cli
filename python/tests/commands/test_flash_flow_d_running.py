# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1730: a boot after the write counts only when the new program is the one that runs."""
from __future__ import annotations

import pytest

from tan.core import flow_d_messages, flow_d_running
from tan.core.flow_d_running import NEW, OTHER, UNKNOWN, judge, new_program, vtor_in
from tan.core.ram_run import ElfImage, Segment
from tests.commands.test_flash_flow_d_report import _run
from tests.commands.test_flash_flow_d_uptime import GOOD, _flash, _jl, make_elf, reads
from tests.commands.test_flash_probe_selection import _codes

RUNNING, WAS_RESET = "E000EDF0 = 01040001\n", "E000EDF0 = 03040001\n"
TICKS = reads(12000, 18000, 24000, 30000)
OLD_PC = "E000101C = 80251AAE\nE000101C = 80252F92\nE000101C = 80251AAE\n"
SAID = ("The new program is in the flash, but the previous program is still running. Switch the "
        "board's power off and on to start the new one.")


def vtor(value: int) -> str:
    return f"E000ED08 = {value:08X}\n"


@pytest.mark.parametrize("dhcsr", [RUNNING, WAS_RESET])
@pytest.mark.parametrize("seen", [vtor(0x80250000), OLD_PC, OLD_PC + vtor(0x80250000)])
def test_the_previous_program_runs_again(tmp_path, monkeypatch, dhcsr, seen):
    """The tick counter shows a restart, and S_RESET_ST a reset, but of the old program."""
    _f, out = _flash(tmp_path, monkeypatch, dhcsr + TICKS + seen, make_elf(GOOD))
    jl, issues, data = _jl(out)  # exit code 0
    entry = data["entries"][0]
    assert entry["status"] == "ok" and jl["reset"] == "unconfirmed"
    assert "resetConfirmedBy" not in jl and jl["runningProgram"] == "other"
    assert flow_d_messages.OTHER_RUNS in entry["message"]
    assert "PIN-reset" not in entry["message"] and "started after" not in entry["message"]
    (issue,) = [i for i in issues if i.code == "flash.previous-program-running"]
    assert issue.severity == "warning" and issue.message.endswith(f": {SAID}")
    assert "flash.jlink-reset-unconfirmed" not in _codes(issues)


def test_the_previous_program_is_found_also_when_jlink_saw_no_problem(tmp_path, monkeypatch):
    """tan-cli#1712: J-Link's own output of the reset is clean, and the old program runs."""
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "a.elf").write_bytes(make_elf(GOOD))
    _f, out = _run(tmp_path, monkeypatch, {"probe_out": WAS_RESET + OLD_PC + vtor(0x80250000)})
    jl, issues, data = _jl(out)
    assert jl["reset"] == "unconfirmed" and jl["runningProgram"] == "other"
    assert "flash.previous-program-running" in _codes(issues)
    assert "flash.jlink-reset-unconfirmed" not in _codes(issues)
    assert "PIN-reset" not in data["entries"][0]["message"]


def test_without_a_compare_nothing_advises_a_power_cycle(tmp_path, monkeypatch):
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "a.elf").write_bytes(make_elf(GOOD))
    _f, out = _run(tmp_path, monkeypatch, {
        "probe_out": WAS_RESET + vtor(0x80250000), "fresh_rc": 1})
    _j, issues, data = _jl(out)
    assert "flash.previous-program-running" in _codes(issues)
    said = " ".join([data["entries"][0]["message"], *(i.message for i in issues)])
    assert "power off and on" not in said and "power-cycle" not in said and "tan reset" not in said


def test_the_new_program_after_a_reset_bit(tmp_path, monkeypatch):
    _f, out = _flash(tmp_path, monkeypatch, WAS_RESET + vtor(0x80010000), make_elf(GOOD))
    jl, issues, data = _jl(out)
    assert jl["reset"] == "pin-reset" and jl["runningProgram"] == "new"
    assert "boot confirmed without a halt: DHCSR 0x03040001" in data["entries"][0]["message"]
    assert jl["bootProbe"]["vtor"] == jl["bootProbe"]["vectorTable"] == "0x80010000"
    assert "flash.previous-program-running" not in _codes(issues)


def test_a_restart_without_a_known_program_is_not_a_confirmed_boot(tmp_path, monkeypatch):
    """No VTOR and no PC sample: the tick counter alone never says which program it is."""
    _f, out = _flash(tmp_path, monkeypatch, RUNNING + TICKS, make_elf(GOOD))
    jl, issues, _d = _jl(out)
    assert jl["reset"] == "unconfirmed" and jl["runningProgram"] == "unknown" and jl["restarted"]
    (issue,) = [i for i in issues if i.code == "flash.jlink-reset-unconfirmed"]
    assert "a program started after the write, but tan could not see whether" in issue.message
    assert "not a reset since the write" not in issue.message


def test_a_halted_core_runs_no_program(tmp_path, monkeypatch):
    for dhcsr in ("E000EDF0 = 01060001\n", ""):
        _f, out = _flash(tmp_path, monkeypatch, dhcsr + vtor(0x80250000), make_elf(GOOD))
        jl, issues, _d = _jl(out)
        assert jl["runningProgram"] == "unknown"
        assert "flash.previous-program-running" not in _codes(issues)


def test_no_power_cycle_while_something_else_is_wrong():
    assert flow_d_messages.previous_program_runs(True) == SAID
    other = flow_d_messages.previous_program_runs(False)
    assert "First do what the other messages of this run say" in other
    assert "is in the flash" not in other and "power" not in other


def elf(symbols, *segments) -> ElfImage:
    return ElfImage(0, segments, {n: (at, 0) for n, at in symbols.items()})


#: Copied to the ITCM at the start.
ITCM = elf({"_vector_table": 0}, Segment(0x80010000, 0, 0x88A0, 0x88A0, 5),
           Segment(0x20000000, 0x20000000, 0, 0x8000, 6))
CODE = Segment(0x80250000, 0x80250000, 0x9000, 0x9000, 5)
RAM = Segment(0x20000000, 0x20000000, 0x100, 0x8000, 6)
SLOT0 = elf({"_vector_table": 0x80250000}, CODE, RAM)
#: Behind an MCUboot header.
HEADER = elf({"_vector_table": 0x80250800}, Segment(0x80250800, 0x80250800, 0x9000, 0x9000, 5), RAM)
IN_RAM = elf({"_vector_table": 0x80250000, "_sram_vector_start": 0x02000000}, CODE)
NO_TABLE = elf({}, CODE, RAM)
MCUBOOT = elf({"_vector_table": 0x80010000, "boot_go": 0x80011000},
              Segment(0x80010000, 0x80010000, 0x9000, 0x9000, 5))
MRAM_PC, ITCM_PC, ROM_PC, NONE = 0x80251AAE, 0x1234, 0x00FF0000, 0xFFFFFFFF


@pytest.mark.parametrize("program,vtor_value,samples,expected", [
    (ITCM, 0, [ITCM_PC] * 3, NEW),
    (ITCM, 0, [NONE] * 3, NEW),
    (ITCM, 0x80250000, [MRAM_PC] * 3, OTHER),
    (ITCM, 0x80250000, [NONE] * 3, OTHER),  # sleeping
    (ITCM, 0x80250000, [ITCM_PC] * 3, UNKNOWN),  # the two do not agree
    (ITCM, 0, [MRAM_PC] * 3, UNKNOWN),
    (SLOT0, 0x80250000, [MRAM_PC, ROM_PC, MRAM_PC], NEW),
    (SLOT0, 0, [ITCM_PC] * 3, OTHER),
    (SLOT0, 0, [NONE, 0, NONE], UNKNOWN),  # no clock reads as 0
    (SLOT0, 0x02000000, [NONE] * 3, UNKNOWN),  # a table in RAM that the ELF does not name
    (SLOT0, 0x20000100, [MRAM_PC] * 3, NEW),  # a table in the program's own RAM
    (SLOT0, 0x20000100, [NONE] * 3, UNKNOWN),
    (SLOT0, 0x20000100, [ITCM_PC] * 3, OTHER),
    (IN_RAM, 0x02000000, [MRAM_PC] * 3, NEW),
    (IN_RAM, 0x02000000, [NONE] * 3, UNKNOWN),
    (HEADER, 0x80250800, [MRAM_PC] * 3, NEW),
    (HEADER, 0x80010000, [0x80011000] * 3, OTHER),
    (NO_TABLE, 0x80100000, [MRAM_PC] * 3, NEW),
    (NO_TABLE, 0x80100000, [NONE] * 3, UNKNOWN),
    (NO_TABLE, None, [ROM_PC, NONE, NONE], UNKNOWN),  # one sample can be in the ROM
    (MCUBOOT, 0x80250000, [MRAM_PC] * 3, UNKNOWN),
    (None, 0x80250000, [MRAM_PC] * 3, UNKNOWN),
])
def test_which_program_runs(program, vtor_value, samples, expected):
    assert judge(new_program(program), vtor_value, samples) == expected


def test_vtor_is_the_last_answer_and_all_ones_is_none():
    assert vtor_in("E000ED08 = 00000000\nE000ED08 = 80250000") == 0x80250000
    assert vtor_in("E000ED08 = FFFFFFFF") is None and vtor_in("") is None


def test_an_ambiguous_table_symbol_is_no_table():
    one = ElfImage(0, (CODE,), {"_vector_table": (0x80250000, 0)}, frozenset({"_vector_table"}))
    assert flow_d_running.new_program(one).table is None
