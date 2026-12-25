# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1754: the lines that switch off the watchdog of the old program, and what J-Link says about
them. The answers are recorded (`fixtures/jlink_transcripts`), up to the write that follows them."""
from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path

import pytest

from tan.core import flow_d_board_messages, flow_d_messages, ram_run, watchdog
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_halt import judge
from tan.core.flow_d_report import combined_script
from tan.core.flow_d_sectors import judge_prechecks, new_data_checks, whole_sector_script
from tan.core.ram_load_check import load_problem
from tan.core.raw_write import RawSpec, raw_script
from tests.core.ram_start_transcripts import with_halt
from tests.core.test_flow_d_sectors import FAILED, NEW, OLD, SCRIPT, SWAPS, _check

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts" / "V10.16"
HE = watchdog.Watchdog("m55_he", 0x40100000, "/t")
STOP = [
    "mem32 0x40100008, 0x1", "w4 0x40100C00 0x1ACCE551", "w4 0x40100008 0x0", "w4 0x4010000C 0x1",
    "w4 0xE000ED04 0x40000000", "w4 0x40100000 0xF15A3C2D", "Sleep 1000"]
GATES = [
    f"verifybin {os.path.join('/t', 'watchdog-ctrl.bin')} 0x40100008",
    f"verifybin {os.path.join('/t', 'watchdog-load.bin')} 0x40100000",
    "mem32 0xE000ED04, 0x1", "mem32 0xE000EDF0, 0x1"]
AFTER = ["mem32 0x40100000, 0x3", "mem32 0xE000EDF0, 0x1"]
PLAIN = whole_sector_script(SCRIPT, SWAPS, OLD)
ARMED = watchdog.add_to(PLAIN, HE)
END = "J-Link>exit\n\nScript processing completed.\n"
LOADED = (
    "J-Link>loadbin /t/new-a.bin 0x80010000, noreset\n'loadbin': Skipping reset & halt of MCU before "
    "download.\nDownloading file [/t/new-a.bin]...\nO.K.\n"
    "J-Link>loadbin /t/new-p.bin 0x8057C000, noreset\n'loadbin': Skipping reset & halt of MCU before "
    "download.\nDownloading file [/t/new-p.bin]...\nO.K.\n")
KEPT = "J-Link>mem32 0x40100000, 0x3\n40100000 = F15A3C2D F15A3C2D 00000000 \n"
RESET = "J-Link>RSetType 2\nJ-Link>r\nJ-Link>g\n"


def recorded(name):
    """SYNTHETIC in one place: the recorded first read has all three registers, and tan reads only CTRL."""
    text = (RECORDED / f"watchdog-{name}.txt").read_text(encoding="utf-8")
    return re.sub(r"J-Link>mem32 0x40100000, 0x3\n40100000 = \w+ \w+ (\w+) \n",
                  r"J-Link>mem32 0x40100008, 0x1\n40100008 = \1 \n", text, count=1)


def session(name="off", old=(0, 1)):
    """The recorded session with the checks of the old data before the gates."""
    head, gate, rest = recorded(name).partition("J-Link>verifybin watchdog-ctrl.bin")
    return head + "".join(_check(n) for n in old) + gate + rest


def written(after=KEPT, tail=RESET + END):
    return session().partition("J-Link>exit")[0] + LOADED + NEW + after + tail


# ── the lines ───────────────────────────────────────────────────────────────


def test_the_lines_of_a_flow_d_write():
    assert ARMED.splitlines() == [
        "si SWD", "connect", "h", "mem32 0xE000EDF0, 0x1", *STOP,
        "verifybin /t/old-a.bin 0x80010000", "verifybin /t/old-p.bin 0x8057C000", *GATES,
        "loadbin /t/new-a.bin 0x80010000, noreset", "loadbin /t/new-p.bin 0x8057C000, noreset",
        "verifybin /t/new-a.bin 0x80010000", "verifybin /t/new-p.bin 0x8057C000", *AFTER,
        "RSetType 2", "r", "g", "exit"]


def test_the_lines_of_a_raw_write():
    plain = raw_script("si SWD\nconnect\n", [RawSpec("r.bin", 0x80010000, 0x4000)])
    lines = plain.splitlines()
    at, end = lines.index("mem32 0xE000EDF0, 0x1") + 1, len(lines) - 1
    assert watchdog.add_to(plain, HE).splitlines() == [
        *lines[:at], *STOP, *GATES, *lines[at:end], *AFTER, "exit"]


def test_the_read_back_in_the_write_session_comes_after_the_lines():
    script = combined_script(ARMED, [("0x80010000", 16, "/t/r.bin")]).splitlines()
    assert script.count(AFTER[0]) == script.count(STOP[0]) == 1
    assert script.index("savebin /t/r.bin 0x80010000 0x10") > script.index(AFTER[0])


def test_the_lines_of_a_ram_load():
    image = ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None, reset_caches=True)
    plain = ram_run.load_script(["connect"], "i.bin", image).splitlines()
    armed = ram_run.load_script(["connect"], "i.bin", replace(image, watchdog=HE)).splitlines()
    halt, load = plain.index("halt") + 2, plain.index("loadbin i.bin 0x0, noreset")
    take = plain.index(ram_run.takeover_lines(image)[0])
    # Up to the gates, only the registers of the watchdog and the pending NMI are written.
    assert not [line for line in plain[halt:take] if line.startswith(("w", "W"))]
    assert armed == [
        *plain[:halt], *STOP, *plain[halt:take], *GATES, *plain[take:load + 2], AFTER[0],
        "w4 0x40100000 0xFFFFFFFF", *plain[load + 2:]]
    assert plain[load + 2].startswith("setpc ")


@pytest.mark.parametrize("script", [
    "connect\nloadbin a.bin 0x80010000, noreset\nexit\n",
    "connect\nloadbin a.bin 0x80010000, noreset\nh\nmem32 0xE000EDF0, 0x1\nexit\n",
    "connect\nh\nmem32 0xE000EDF0, 0x1\nexit\n"])
def test_a_script_without_a_halt_before_a_write_is_refused(script):
    with pytest.raises(FlashPlanError):
        watchdog.add_to(script, HE)


def test_the_files_of_the_gates():
    assert watchdog.FILES == {
        "watchdog-ctrl.bin": bytes(4), "watchdog-load.bin": bytes.fromhex("2D3C5AF1")}


@pytest.mark.parametrize("line, gate", [
    ("verifybin /t/watchdog-ctrl.bin 0x40100008", True),
    ('verifybin "C:\\my files\\watchdog-load.bin" 0x40100000', True),
    ("verifybin watchdog-load.bin 0x40100000", True),
    ("verifybin /t/old-watchdog-load.bin 0x80010000", False),
    ("verifybin /watchdog-load.bin/a.bin 0x80010000", False),
    ("loadbin /t/watchdog-load.bin 0x80010000", False)])
def test_a_gate_is_known_by_its_file(line, gate):
    assert watchdog.is_gate(line) is gate


# ── the address ─────────────────────────────────────────────────────────────

BLOCK = {"type": "arm-cmsdk-apb", "base": "0x40100000", "size": "0x1000", "counting_clock_hz": 1}


def test_the_block_of_the_right_core_counts():
    cores = [{"id": "a32"}, {"id": "m55_hp", "watchdog": {**BLOCK, "base": "0x40200000"}},
             {"id": "m55_he", "watchdog": BLOCK}]
    assert watchdog.from_cores(cores, "m55_he") == watchdog.Watchdog("m55_he", 0x40100000)
    assert watchdog.from_cores(cores, "m55_hp").base == 0x40200000
    for core in ("a32", "m33", None):
        assert watchdog.from_cores(cores, core) is None


@pytest.mark.parametrize("block", [
    None, "0x40100000", {k: v for k, v in BLOCK.items() if k != "type"}, {**BLOCK, "type": "other"},
    {**BLOCK, "base": 0x40100000}, {**BLOCK, "base": "x"}, {**BLOCK, "base": "0x40100002"},
    {**BLOCK, "base": "0x0"}, {**BLOCK, "size": "0x400"}, {**BLOCK, "base": "0xFFFFF800"},
    {**BLOCK, "base": "0x50000000"}, {**BLOCK, "base": "0x4FFFF800"},
    {"type": BLOCK["type"], "base": BLOCK["base"]},
    # Well-formed, but no peripheral: the MRAM, a system register, and the RAMs.
    *({**BLOCK, "base": base} for base in (
        "0x80010000", "0x80000000", "0xE000E000", "0x20000000", "0x00000004")),
    {**BLOCK, "base": "0x3FFFF000"}, {**BLOCK, "base": "0x40100800"}, {**BLOCK, "size": "0xC03"},
    {**BLOCK, "base": "0x4FFFF000", "size": "0x1001"}, {**BLOCK, "base": "-0x40100000"}])
def test_anything_else_is_not_known(block):
    cores = [{"id": "m55_he", "watchdog": block}]
    assert watchdog.from_cores(cores, "m55_he") is None
    assert bool(watchdog.block_problem(cores, "m55_he")) is (block is not None)


@pytest.mark.parametrize("base, size", [
    ("0x40000000", "0x1000"), ("0x4FFFF000", "0x1000"), ("0x40100000", "0xC04")])
def test_the_edges_of_a_good_block(base, size):
    cores = [{"id": "m55_he", "watchdog": {**BLOCK, "base": base, "size": size}}]
    assert watchdog.from_cores(cores, "m55_he").base == int(base, 16)
    assert watchdog.block_problem(cores, "m55_he") is watchdog.block_problem(cores, "m55_hp") is None


@pytest.mark.parametrize("cores", [None, {}, "x", [None, 1, "m55_he"]])
def test_metadata_of_another_shape_is_not_known(cores):
    assert watchdog.from_cores(cores, "m55_he") is None


# ── a session that wrote ────────────────────────────────────────────────────


def test_a_good_write_with_the_watchdog_off():
    verdict = judge(ARMED, written(), "", True)
    assert verdict.problem is None and verdict.reset == "sent"
    assert verdict.facts["newDataChecks"] == {"passed": 2, "expected": 2}
    assert verdict.facts["oldDataChecks"] == {"passed": 2, "expected": 2}
    assert verdict.watchdog.data() == {
        "state": "off", "wasRunning": True, "switchedOff": True, "nmiPending": False,
        "afterWrite": {"load": "0xF15A3C2D", "value": "0xF15A3C2D", "ctrl": "0x00000000"}}


@pytest.mark.parametrize("values", [
    "FFFFFFFF FFFFFFFF 00000000", "F15A3C2D F15A3C2D 00000003", "1312D000 1063C62B 00000003"])
def test_a_reset_during_the_write_is_no_good_write(values):
    after = KEPT.replace("F15A3C2D F15A3C2D 00000000", values)
    verdict = judge(ARMED, written(after), "", True)
    assert "the core was reset while J-Link wrote" in verdict.problem
    assert verdict.facts["written"] == "unknown"


FIRST = "J-Link>mem32 0x40100008, 0x1\n40100008 = 00000003 \n"


@pytest.mark.parametrize("first, running", [
    (FIRST, True), (FIRST.replace("00000003", "00000001"), True),
    (FIRST.replace("00000003", "00000000"), False), (FIRST.replace("00000003", "00000002"), False),
    (FIRST.partition("\n")[0] + "\n", None), (FIRST.replace(" 00000003", ""), None), ("", None)])
def test_only_the_first_read_shows_whether_it_was_running(first, running):
    """The read after the write has other values."""
    assert written().count(FIRST) == 1
    found = judge(ARMED, written().replace(FIRST, first), "", True).watchdog
    assert found.was_running is running and found.problem is None
    assert found.after == (0xF15A3C2D, 0xF15A3C2D, 0)
    reset = KEPT.replace("F15A3C2D F15A3C2D 00000000", "1312D000 1063C62B 00000001")
    found = judge(ARMED, written(reset).replace(FIRST, first), "", True).watchdog
    assert found.was_running is running and found.after == (0x1312D000, 0x1063C62B, 1)
    found = judge(ARMED, written("").replace(FIRST, first), "", True).watchdog
    assert found.was_running is running and found.after is None


def test_a_failed_first_read_changed_nothing():
    """SYNTHETIC: no recording shows how it fails there."""
    text = written().partition(FIRST)[0] + (
        "J-Link>mem32 0x40100008, 0x1\nCould not read memory.\n\nScript processing completed.\n")
    verdict = judge(ARMED, text, "", False)
    found = verdict.watchdog
    assert verdict.facts["written"] == "nothing" and not verdict.halt_failed
    assert (found.state, found.switched_off, found.was_running) == ("refused", False, None)
    assert flow_d_board_messages.watchdog_refused(flow_d_messages.FLOW_D, found.why) == (
        "tan could not read the watchdog of the old program before the write (J-Link: Could not read "
        "memory), so tan wrote nothing for this entry. Switch the power of the board off and on, then "
        "run the same command again.")


def test_a_failed_read_after_the_write_is_no_stop_before_it():
    text = session().partition("J-Link>exit")[0] + (
        "J-Link>mem32 0x40100000, 0x3\nCould not read memory.\n\nScript processing completed.\n")
    for lost in (text, text.replace("J-Link>mem32 0x40100000", LOADED + "J-Link>mem32 0x40100000")):
        verdict = judge(ARMED, lost, "", False)
        assert verdict.watchdog.stopped is None and verdict.facts["written"] == "unknown"


@pytest.mark.parametrize("values", [
    "\n40100000 = F15A3C2D F15A3C2D 00000003 \n" + END,
    "\nCould not read memory.\n\nScript processing completed.\n"])
def test_the_read_after_the_write_is_never_taken_for_the_first_one(values):
    """Everything between the proof of the halt and that read is lost."""
    text = written().partition(FIRST)[0] + "J-Link>mem32 0x40100000, 0x3" + values
    for success in (True, False):
        verdict = judge(ARMED, text, "", success)
        assert verdict.watchdog.was_running is verdict.watchdog.stopped is None
        assert verdict.facts["written"] == "unknown"


def test_a_value_that_counted_is_no_good_write():
    verdict = judge(ARMED, written(KEPT.replace("F15A3C2D 00000000", "F15A3C2C 00000000")), "", True)
    assert verdict.problem == (
        "the watchdog ran while J-Link wrote: after the write, LOAD = 0xF15A3C2D, VALUE = 0xF15A3C2C "
        "and CTRL = 0x00000000 in the registers of the watchdog")


def test_a_waiting_nmi_is_only_reported():
    head, sent, rest = written().partition("J-Link>w4 0x40100000")
    waits = rest.replace("E000ED04 = 00400000", "E000ED04 = 80400000")
    assert waits != rest
    verdict = judge(ARMED, head + sent + waits, "", True)
    assert verdict.problem is None and verdict.watchdog.data()["nmiPending"] is True
    unread = judge(ARMED, head + sent + rest.replace("E000ED04 = 00400000", ""), "", True)
    assert unread.problem is None and unread.watchdog.data()["nmiPending"] is None


def test_a_missing_value_after_the_write_proves_nothing():
    verdict = judge(ARMED, written(""), "", True)
    assert verdict.problem is None and verdict.watchdog.data()["afterWrite"] is None


def test_exit_0_without_the_answers_of_the_gates_is_no_good_write():
    """`Script processing completed.` proves nothing: J-Link prints it after a gate that failed too."""
    text = written().replace(
        "Reading 4 bytes data from target memory @ 0x40100008.\nVerify successful.\n", "")
    verdict = judge(ARMED, text, "", True)
    assert "did not show before the write that the watchdog was off" in verdict.problem
    assert verdict.facts["written"] == "unknown" and verdict.watchdog.state == "not-proven"


# ── a stop before the write ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["ctrl-set", "load-other"])
def test_a_stop_at_a_gate_wrote_nothing(name):
    text = session(name)
    verdict = judge(ARMED, text, "", False)
    assert verdict.facts["written"] == "nothing" and not verdict.halt_failed
    assert verdict.watchdog.stopped == "ERROR: Verify failed." and verdict.watchdog.switched_off
    assert verdict.watchdog.state == "refused"
    # No second round and no read-back: the old data is as it was.
    assert not verdict.old_data_changed and verdict.check_error is None
    assert not verdict.unchecked_write and not verdict.overwrote and not verdict.may_run
    checks = judge_prechecks(ARMED, text)
    assert (checks.passed, checks.expected, checks.stopped) == (2, 2, False)
    assert new_data_checks(ARMED, checks).failed is False


@pytest.mark.parametrize("name", ["ctrl-set", "load-other"])
def test_exit_0_after_a_stop_at_a_gate_is_no_good_write(name):
    verdict = judge(ARMED, session(name), "", True)
    assert verdict.problem and verdict.facts["written"] == "unknown"


@pytest.mark.parametrize("line", [*STOP[:-1], *GATES[2:]])
def test_a_stop_at_a_register_wrote_nothing(line):
    """SYNTHETIC: no recording shows how a failed `w4` looks. An error word must be there."""
    head = session().partition(f"J-Link>{line}")[0] if line != GATES[3] else (
        session().rpartition(f"J-Link>{line}")[0])
    text = f"{head}J-Link>{line}\nCould not write memory.\n\nScript processing completed.\n"
    verdict = judge(ARMED, text, "", False)
    assert verdict.facts["written"] == "nothing" and verdict.watchdog.stopped
    assert not verdict.old_data_changed
    silent = judge(ARMED, text.replace("Could not write memory.\n", ""), "", False)
    assert silent.facts["written"] == "unknown" and silent.watchdog.stopped is None


def test_old_data_that_changed_is_no_stop_at_the_watchdog():
    head = session(old=()).partition("J-Link>verifybin watchdog-ctrl.bin")[0]
    text = head + _check(0) + _check(1, FAILED) + "\nScript processing completed.\n"
    verdict = judge(ARMED, text, "", False)
    assert verdict.old_data_changed and verdict.watchdog.stopped is None
    assert verdict.watchdog.switched_off and verdict.watchdog.state == "not-proven"


def test_a_failed_halt_did_not_reach_the_watchdog():
    text = "J-Link>h\nFailed to halt CPU.\n\nScript processing completed.\n"
    found = judge(ARMED, text, "", False).watchdog
    assert (found.state, found.switched_off, found.stopped) == ("not-reached", False, None)


# ── a stop after the write began ────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    session().partition("J-Link>exit")[0] + LOADED.partition("O.K.")[0],
    session().partition("J-Link>exit")[0] + LOADED + "J-Link>" + FAILED,
    # `loadbin` or its echo is lost, and what follows it is there
    session("ctrl-set") + LOADED,
    session("ctrl-set") + LOADED.partition("\n")[2],
    session("ctrl-set").replace("ERROR: Verify failed.", "ERROR: Verify failed.\nDownloading file [x]"),
])
def test_after_the_first_loadbin_a_write_may_have_started(text):
    for more in ("", "\nScript processing completed.\n"):
        verdict = judge(ARMED, text + more, "", False)
        assert verdict.facts["written"] == "unknown"
        assert not verdict.old_data_changed and verdict.watchdog.stopped is None


def test_two_starts_of_j_link_never_prove_that_nothing_was_written():
    verdict = judge(ARMED, session("ctrl-set") * 2, "TAN_JLINK_STARTS=2\n", False)
    assert verdict.facts["written"] == "unknown"


def test_a_session_without_the_lines_is_judged_as_before():
    assert judge(PLAIN, written(), "", True).watchdog is None


# ── --ram ───────────────────────────────────────────────────────────────────


def test_a_ram_load_needs_the_gates():
    """The recorded load, with the recorded lines before its first change of the core."""
    text = with_halt((RECORDED / "ram-start-caches.txt").read_text(encoding="utf-8"))
    plain = ram_run.RamImage(0x0, 0x1A2C, 0x20006718, 0x1A2D, 58372, None, reset_caches=True)
    image = replace(plain, watchdog=HE)
    assert load_problem(text, plain) is None
    assert "did not show before the write that the watchdog was off" in load_problem(text, image)
    off = recorded("off")
    lines = off[off.index("J-Link>w4 0x40100C00"):off.index("J-Link>exit")]
    first = f"J-Link>{ram_run.takeover_lines(image)[0]}\n"
    assert text.count(first) == 1
    text = text.replace(first, lines + first)
    assert load_problem(text, image) is None
    reset = "J-Link>mem32 0x40100000, 0x3\n40100000 = FFFFFFFF FFFFFFFF 00000000 \n"
    assert "the core was reset" in load_problem(
        text.replace("J-Link>setpc ", f"{reset}J-Link>setpc ", 1), image)


# ── the texts ───────────────────────────────────────────────────────────────


WHY = watchdog.found_in(recorded("ctrl-set"), HE.base).why


def test_the_text_of_a_refusal():
    said = flow_d_board_messages.watchdog_refused(flow_d_messages.FLOW_D, WHY)
    assert said == (
        "tan could not switch off the watchdog of the old program, which can restart the chip during "
        "the write (J-Link: ERROR: Verify failed), so tan wrote nothing for this entry. Switch the "
        "power of the board off and on, then run the same command again.")


def test_a_failed_read_behind_good_gates_does_not_blame_the_watchdog():
    text = session().rpartition(f"J-Link>{GATES[3]}")[0] + (
        f"J-Link>{GATES[3]}\nCould not read memory.\n\nScript processing completed.\n")
    found = judge(ARMED, text, "", False).watchdog
    assert (found.state, found.stopped) == ("off", "Could not read memory.")
    assert found.why == (
        "tan switched off the watchdog of the old program, but could not read the core after that and "
        "before the write (J-Link: Could not read memory)")


def test_a_board_with_an_open_flash_stays_switched_on():
    said = flow_d_board_messages.watchdog_refused(flow_d_messages.FLOW_D, WHY, "/store/x")
    assert "keep it switched on" in said and "off and on" not in said and "/store/x" in said
