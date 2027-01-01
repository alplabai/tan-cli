# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1698: the caches are in their reset state before a `tan flash --ram` load."""
from __future__ import annotations

import ntpath
import posixpath
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.core import ram_cache, ram_load_check, ram_run, ram_start
from tests.core.ram_cache_transcripts import GEOMETRY, WRITES, ccr, ran, with_caches
from tests.core.ram_start_transcripts import with_checks, with_halt

RECORDED = Path(__file__).parents[1] / "fixtures" / "jlink_transcripts"
IMAGE = ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None, reset_caches=True)


def recorded(version, name="flash-ram"):
    return (RECORDED / version / f"{name}.txt").read_text(encoding="utf-8")


#: A recorded load session with the lines that the script has today.
SESSION = with_caches(with_checks(recorded("V10.16"), 0x6ED8))


def script(image=IMAGE):
    return ram_run.load_script(["connect"], "/t/i.bin", image).splitlines()


# ── what is sent ────────────────────────────────────────────────────────────


def test_the_routine_is_written_checked_and_run_directly_before_loadbin():
    lines = script()
    sent = re.findall(r"^J-Link>(.*)$", WRITES + ran(), re.M)
    at = lines.index("w4 0xE000ED14 0x201")
    assert lines[at:at + len(sent)] == sent and len(set(sent)) == len(sent) == 67
    assert lines[at + len(sent)] == "mem32 0xE000ED14, 0x1"
    assert lines[at + len(sent) + 1].startswith("loadbin ")
    assert sent[-1] == "verifybin cache-result.bin 0xD8"
    assert lines[at - 1] == "w4 0xE000ED94 0x0"  # behind the lines that were there before


def test_the_ccr_is_read_three_times():
    lines = script()
    where = [i for i, line in enumerate(lines) if line == ram_cache.CCR_LINE]
    assert [lines[i - 1] for i in where] == ["Regs", "verifybin cache-result.bin 0xD8", "Regs"]
    assert lines[where[2] + 1:where[2] + 4] == [ram_run.DHCSR_LINE, ram_run.LET_RUN, "go"]


def test_without_the_step_the_script_is_the_old_one():
    old = script(ram_run.RamImage(0x0, 0x6ED8, 0x20009320, 0x6ED9, 64, None))
    new, sent = script(), re.findall(r"^J-Link>(.*)$", WRITES + ran(), re.M)
    at = new.index(sent[0])
    del new[at:at + len(sent)]
    assert old == [ln for ln in new if ln != ram_cache.CCR_LINE]


def test_no_check_of_the_start_takes_the_routine_for_the_image():
    """`setpc`, `go` and `loadbin` of the image must stay the first ones that these checks find."""
    lines = script()
    first = [lines.index(line) for line in ("SetPC 0x40", "g")]
    assert max(first) < next(n for n, ln in enumerate(lines) if ln.startswith("loadbin "))
    assert [ln for ln in lines if ln.split()[0] in ("setpc", "go")] == ["setpc 0x6ED8", "go"]
    assert lines.count(ram_run.XPSR_LINE) == 1
    # Without the start of the image, the run of the routine proves no start.
    cut = SESSION.partition("J-Link>setpc ")[0] + "J-Link>exit\n\nScript processing completed.\n"
    assert "J-Link>g\n" in cut and "no echo of setpc, go" in ram_start.read_start(cut).problem
    assert "was not started" in ram_load_check.target_state(cut, IMAGE)


def test_the_run_uses_no_reset_and_no_forbidden_address():
    lines = [*ram_cache.RESET_LINES, *ram_cache.run_lines("/t")]
    found = [int(ln.split()[at], 16) for ln in lines for word, at in (("w4", 1), ("verifybin", 2), ("mem32", 1))
             if ln.split()[0] == word for ln in [ln.replace(",", "")]]
    assert found and all(a < 220 or 0xE000E000 <= a < 0xE000F000 for a in found)
    assert not {ln.split()[0].lower() for ln in lines} & {"r", "rx", "reset", "rsettype", "loadbin", "erase"}


@pytest.mark.parametrize("path, folder", [(posixpath, "/t x/"), (ntpath, "C:\\t x\\")])
def test_the_files_of_the_gates(monkeypatch, path, folder):
    monkeypatch.setattr(ram_cache, "os", SimpleNamespace(path=path))
    assert ram_cache.FILES["cache-vtor.bin"] == bytes(4)
    lines = ram_cache.run_lines(folder[:-1])
    assert [ln for ln in lines if ln.startswith("verifybin")] == [*lines[:2], lines[-1]] == [
        f'verifybin "{folder}cache-routine.bin" 0x0', f'verifybin "{folder}cache-vtor.bin" 0xE000ED08',
        f'verifybin "{folder}cache-result.bin" 0xD8']
    # Before the run the word is 0, and the first gate compares that too.
    assert ram_cache.FILES["cache-routine.bin"][0xD8:] == bytes(4) != ram_cache.FILES["cache-result.bin"]


# ── the size of the cache ───────────────────────────────────────────────────


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_recorded_cache_is_known(version):
    assert ram_cache.known(recorded(version, "connect"))


@pytest.mark.parametrize("text", [
    "", "Cache: L1 I/D-cache present\n",
    GEOMETRY.replace("256 Sets", "128 Sets"), GEOMETRY.replace("4-Way", "2-Way"),
    GEOMETRY.replace("32 Bytes", "64 Bytes"), GEOMETRY.replace("D-Cache", "I-Cache"),
    GEOMETRY + GEOMETRY.replace("256 Sets", "128 Sets"),
])
def test_another_or_no_cache_is_not_known(text):
    assert not ram_cache.known(text)
    # The update advice is only for a session without the line.
    assert ("Update the J-Link software" in ram_cache.not_reset(text)) == ("D-Cache L1" not in text)


@pytest.mark.parametrize("version,update", [("V9.74", False), ("V10.16", False), ("V9.50", True)])
def test_no_update_advice_when_jlink_is_new_enough(version, update):
    """A crashing program can hide the line from a J-Link that knows it (tan-cli#1749)."""
    text = ram_cache.not_reset(
        f"SEGGER J-Link Commander {version} (Compiled Jan  1 2026 00:00:00)\n")
    assert ("Update the J-Link software and try again" in text) == update
    assert ("Run the command again" in text) != update
    assert text.endswith("do not trust data that the image receives by DMA.")


def test_the_warning_names_every_size_once():
    other = "D-Cache L1: 16 KB, new wording\r\n"
    text = ram_cache.not_reset(GEOMETRY + other + other)
    assert "`32 KB, 256 Sets, 32 Bytes/Line, 4-Way` and `16 KB, new wording`, and tan" in text


# ── the answers ─────────────────────────────────────────────────────────────


def test_a_good_session():
    assert ram_load_check.load_problem(SESSION, IMAGE) is None
    assert ram_load_check.cache_state(SESSION) == {
        "ccrBefore": "0x000B0201", "ccrBeforeLoad": "0x00000201", "ccrBeforeStart": "0x00000201"}


LINE = "J-Link>w4 0x0000005C 0x1274F8C7\nWriting 1274F8C7 -> 0000005C\n"


@pytest.mark.parametrize("answer", [
    "", LINE.splitlines()[0] + "\n", LINE.replace("Writing 1274F8C7", "Writing 1274F8C6"),
    LINE.replace("Writing 1274F8C7 -> 0000005C", "Could not write memory."),
])
def test_a_missing_or_failed_write_in_the_middle_is_seen(answer):
    assert SESSION.count(LINE) == 1
    problem = ram_load_check.load_problem(SESSION.replace(LINE, answer), IMAGE)
    assert "`w4 0x0000005C 0x1274F8C7`" in problem


@pytest.mark.parametrize("kw,said", [
    ({"load": 0x000B0201}, "is 0x000B0201 and not 0x00000201 before the load"),
    ({"load": None}, "could not be read before the load"),
    ({"start": 0x00010201}, "is 0x00010201 and not 0x00000201 before the start"),
    ({"start": None}, "could not be read before the start"),
])
def test_a_ccr_that_does_not_read_back_as_reset(kw, said):
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), **kw)
    assert ram_load_check.load_problem(session, IMAGE) == (
        f"the caches were not reset: CCR (0xE000ED14) {said}. Run `tan reset`, then try again")


def test_an_unread_ccr_after_the_halt_is_only_told():
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), before=None)
    assert ram_load_check.load_problem(session, IMAGE) is None
    assert ram_load_check.cache_state(session)["ccrBefore"] is None


def test_a_session_that_stopped_early():
    """`-ExitOnError 1` ends J-Link at a write that failed: nothing behind it is missing."""
    cut = SESSION.partition(LINE)[0]
    assert ram_load_check.takeover_problem(cut, IMAGE, missing_is_problem=False) is None
    assert ram_load_check.cache_state(cut) == {
        "ccrBefore": "0x000B0201", "ccrBeforeLoad": None, "ccrBeforeStart": None}
    failed = cut + LINE.splitlines()[0] + "\nCould not write memory.\n"
    assert "`w4 0x0000005C 0x1274F8C7`: Could not write memory." in ram_load_check.takeover_problem(
        failed, IMAGE, missing_is_problem=False)


def test_the_transcript_is_split_once(monkeypatch):
    """Not once per line."""
    calls, split = [], ram_load_check._answers
    monkeypatch.setattr(ram_load_check, "_answers", lambda text: calls.append(1) or split(text))
    monkeypatch.setattr(ram_load_check, "_window", None)
    assert ram_load_check.takeover_problem(SESSION, IMAGE) is None and len(calls) == 1


@pytest.mark.parametrize("kw,said", [
    ({"dhcsr": 0x05110001}, "the routine did not end in 100 ms (DHCSR reads 0x05110001: C_HALT, S_HALT clear)"),
    ({"dhcsr": 0x06130003}, "the core was reset or locked up (DHCSR = 0x06130003)"),
    ({"dhcsr": 0x041B0003}, "the core was reset or locked up (DHCSR = 0x041B0003)"),
    ({"pc": 0xA6}, "the routine stopped at 0x000000A6 and not at its end"),
    ({"pc": 0xA6, "ipsr": "003 (HardFault)", "dhcsr": 0x05110001},
     "an exception (IPSR = 003) stopped the routine"),
    ({"r0": 0}, "the routine stopped at 0x000000A4 and not at its end"),
    ({"valid": 7}, "7 lines of the data cache still have data"),
    ({"ccsidr": 0xF00FE019}, "the core has another data cache (CCSIDR = 0xF00FE019)"),
])
def test_a_run_that_does_not_prove_empty_caches(kw, said):
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), run=ran(**kw))
    assert ram_load_check.load_problem(session, IMAGE) == (
        f"the caches were not reset: {said}. Run `tan reset`, then try again")


@pytest.mark.parametrize("mscr", [0x2002, 0x23002])
def test_inactive_caches_name_a_way_out_and_no_reset(mscr):
    """The program that switched them off starts again after `tan reset`."""
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), run=ran(mscr=mscr))
    assert ram_load_check.load_problem(session, IMAGE) == (
        f"the caches were not reset: they are not active (MSCR = 0x{mscr:08X}). The program on the board can "
        "cause that when it sleeps. Write a program that does not sleep to the board with `tan flash` "
        "and try again, or build this image for the flash memory and write it with `tan flash`")


@pytest.mark.parametrize("command,answer,said", [
    ("SetPC 0x40", "Syntax: SetPC <addr>", "`SetPC 0x40` was rejected: Syntax: SetPC <addr>"),
    ("g", "****** Error: CPU is not halted", "`g` was rejected: ****** Error: CPU is not halted"),
    ("WReg XPSR 0x41000000", "Unknown register", "did not confirm `WReg XPSR 0x41000000`: Unknown register"),
])
def test_a_refused_command_before_the_run_is_named(command, answer, said):
    """Also when J-Link ended the script there."""
    head, echo, rest = SESSION.partition(f"J-Link>{command}\n")
    whole = f"{head}{echo}{answer}\nJ-Link>{rest.partition('J-Link>')[2]}"
    assert said in ram_load_check.load_problem(whole, IMAGE)
    cut = f"{head}{echo}{answer}\n"
    assert said in ram_load_check.takeover_problem(cut, IMAGE, missing_is_problem=False)
    lost = head + "J-Link>" + rest.partition("J-Link>")[2]
    assert f"did not run `{command}`" in ram_load_check.load_problem(lost, IMAGE)


def test_a_trap_of_the_routine_is_not_blamed_on_the_old_program():
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), run=ran(
        pc=0xA6, ipsr="003 (HardFault)", dhcsr=0x05110001))
    assert ram_load_check.exception_problem(session) is None
    assert "alp-sdk#2422" not in ram_load_check.load_problem(session, IMAGE)
    # An exception of the old program is still seen.
    old = session.replace("IPSR = 000 (NoException)", "IPSR = 00F", 1)
    assert "(IPSR = 00F)" in ram_load_check.exception_problem(old)


@pytest.mark.parametrize("lost,said", [
    (ran()[:ran().index("J-Link>verifybin cache-vtor.bin")], "J-Link did not compare `cache-routine.bin`"),
    (ran()[ran().index("J-Link>verifybin cache-vtor.bin"):ran().index("J-Link>SetPC")],
     "J-Link did not compare `cache-vtor.bin`"),
    (ran()[ran().index("J-Link>Sleep"):], "the routine did not end in 100 ms (its DHCSR could not be read)"),
    (ran()[ran().index("J-Link>Regs\n"):], "J-Link did not show PC, R0, R2, R4, R5"),
    (ran()[ran().index("J-Link>verifybin cache-result.bin"):], "J-Link did not compare `cache-result.bin`"),
    ("E000EDF0 = 04130003 \n", "the routine did not end in 100 ms (its DHCSR could not be read)"),
])
def test_a_missing_part_of_the_run_is_seen(lost, said):
    whole = SESSION.replace(ran(), ran().replace(lost, ""))
    assert whole != SESSION
    assert said in ram_load_check.takeover_problem(whole, IMAGE)


def _stopped(name, **kw):
    """A session that J-Link ended at this gate."""
    session = with_caches(with_checks(recorded("V10.16"), 0x6ED8), run=ran(**kw))
    head = session.partition(f"J-Link>verifybin {name}")[0]
    return (head + session[len(head):].partition("Verify successful.")[0]
            + "Verify failed @ address 0x000000D8.\nERROR: Verify failed.\n\nScript processing completed.\n")


@pytest.mark.parametrize("kw,said", [
    ({"valid": 3}, "3 lines of the data cache still have data"),
    ({"mscr": 0x2002}, "they are not active"),
    ({"pc": 0xA6, "ipsr": "003 (HardFault)", "dhcsr": 0x05110001}, "an exception (IPSR = 003)"),
    ({"pc": 0x5C, "dhcsr": 0x05110001}, "the routine did not end in 100 ms"),
    ({}, "J-Link did not confirm `cache-result.bin`"),  # good registers do not replace the word
])
def test_after_a_routine_that_failed_nothing_is_loaded(kw, said):
    """The word that it did not write ends the script before the first `loadbin` (`Core.word` in
    `test_ram_cache_routine` shows when it is written)."""
    lines = script()
    gate = lines.index("verifybin cache-result.bin 0xD8")
    assert not any(ln.split()[0] in ("loadbin", "setpc", "go") for ln in lines[:gate + 1])
    stopped = _stopped("cache-result.bin", **kw)
    assert not ram_load_check.loadbin_sent(stopped)
    assert said in ram_load_check.takeover_problem(stopped, IMAGE, missing_is_problem=False)
    assert ram_load_check.target_state(stopped, IMAGE) == (
        "the image was not started; the previous firmware was halted and its registers may have been "
        "changed, and the core should stay halted, `tan reset` restores the board")


def test_the_core_stays_halted_from_the_first_change_to_the_start():
    lines = script()
    keep, run = lines.index(ram_run.KEEP_HALTED), lines.index(ram_run.LET_RUN)
    assert lines[keep + 1] == ram_run.takeover_lines(IMAGE)[0]
    assert not any(ln.split()[0] in ("w4", "WReg", "loadbin", "g") for ln in lines[:keep])
    # Behind the last line that can fail: `setpc` was sent, so J-Link would start the image.
    assert lines[run - 1:run + 2] == [ram_run.DHCSR_LINE, ram_run.LET_RUN, "go"]


@pytest.mark.parametrize("cut,now", [
    (SESSION.partition("J-Link>Sleep 100")[0], ", and the core may be in the cache routine of tan"),
    (SESSION.partition("J-Link>exec SetRestartOnClose = 1")[0], ", and the core should stay halted"),
    (SESSION.partition(LINE)[0], ", and the core should stay halted"),
    # The echo of a `halt` that failed proves nothing.
    (SESSION.partition("J-Link>Sleep 100")[0] + "J-Link>halt\nERROR: failed\n",
     ", and the core may be in the cache routine of tan"),
    (SESSION.partition("J-Link>Sleep 100")[0] + "J-Link>halt\nOK\nJ-Link>Regs\nCPU is not halted !\n",
     ", and the core may be in the cache routine of tan"),
    (SESSION.partition("J-Link>verifybin cache-result.bin")[0], ", and the core should stay halted"),
    (re.sub("E000EDF0 = [0-9A-F]{8}", "E000EDF0 = 05110001", SESSION.partition(LINE)[0], count=1),
     ", and the core may be running"),
    (SESSION.partition(LINE)[0].replace("(returned: 1)", "(returned: 1)\nERROR: Command not found."),
     ", and the core may run again"),
])
def test_what_the_core_does_after_a_stop(cut, now):
    assert f"may have been changed{now}, `tan reset`" in ram_load_check.target_state(cut, IMAGE)


REFUSED = "(returned: 1)\nERROR: Command not found."


@pytest.mark.parametrize("cut", [
    SESSION.partition("J-Link>go\n")[0],
    SESSION.replace("(returned: 1)", REFUSED).partition("J-Link>exec SetRestartOnClose = 1")[0]])
@pytest.mark.parametrize("end", ["", "\nScript processing completed.\n"])
def test_an_image_that_jlink_may_have_started(cut, end):
    said = ram_load_check.target_state(cut + end, IMAGE)
    assert ram_load_check.image_may_run(cut) and "was not started" not in said
    assert "it may be running in an untrusted state, `tan reset` restores" in said


def test_a_refused_setting_fails_the_load():
    assert "Command not found." in ram_load_check.load_problem(SESSION.replace("(returned: 1)", REFUSED), IMAGE)


@pytest.mark.parametrize("name", ["cache-routine.bin", "cache-vtor.bin"])
def test_a_gate_that_stopped_the_session(name):
    """The core has not run the routine then: J-Link ended the script at the gate."""
    stopped = _stopped(name)
    assert "J-Link>g\n" not in stopped
    problem = ram_load_check.takeover_problem(stopped, IMAGE, missing_is_problem=False)
    assert f"J-Link did not confirm `{name}`" in problem and "ERROR: Verify failed." in problem


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_the_older_recorded_reset_is_no_proof_for_this_one(version):
    """These sessions have the 1024 single writes of tan-cli#1698. Nobody has recorded the routine yet."""
    out = with_halt(recorded(version, "ram-start-caches"))
    image = ram_run.RamImage(0x0, 0x1A2C, 0x20006718, 0x1A2D, 58372, None, reset_caches=True)
    assert ram_cache.known(out)
    assert ram_start.read_start(out) == ram_start.Start(None, "running")
    assert ram_load_check.cache_state(out) == {
        "ccrBefore": "0x00030611", "ccrBeforeLoad": "0x00000201", "ccrBeforeStart": "0x00000201"}
    assert "did not run `w4 0x00000000 0x00000000`" in ram_load_check.load_problem(out, image)


@pytest.mark.parametrize("version", ["V9.74", "V10.16"])
def test_a_recorded_core_that_halts_itself_reads_like_the_routine(version):
    """`ram-start-halted`: a `BKPT` at the entry, then DHCSR and `Regs` without a `halt`."""
    answers = ram_start._answers(recorded(version, "ram-start-halted").rpartition("J-Link>go\n")[2])
    regs = next(lines for command, lines in answers if command == "Regs")
    dump = ram_cache.parse_dump("J-Link>halt\n" + "\n".join(regs)).core
    assert dump["PC"] == 0x6FC8 and {"R0", "R2", "R4", "R5"} <= dump.keys()
    [value] = ram_cache.dhcsr.samples("\n".join(sum((lines for _, lines in answers), [])))
    assert ram_cache.dhcsr.proves_halt(value) and value == 0x04130003


def test_a_reading_belongs_to_its_place():
    """A value of another place never stands in for one that is missing."""
    lone = "J-Link>loadbin x 0x0, noreset\nO.K.\n" + ccr(0x201)
    assert ram_load_check.cache_state(lone) == {
        "ccrBefore": None, "ccrBeforeLoad": None, "ccrBeforeStart": "0x00000201"}
