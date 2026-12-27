# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1755: DHCSR before and after a read without a halt, and the script of `dump --halt`."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core import dhcsr, jlink_output
from tan.core import probe_dump as pd
from tan.core import probe_live as live
from tan.core import probe_plan as pp
from tan.core import probe_regs as pr
from tan.core.flow_d_halt import halt_proof, through_reads

PRE = ["si SWD", "speed 4000", "device Cortex-M55", "connect"]
READ = "mem32 0xE000EDF0, 0x1"
HEALTHY, LOCKUP, RESTARTED = 0x01010001, 0x02190001, 0x03110001
RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"


@pytest.mark.parametrize("samples", [
    (HEALTHY, HEALTHY), (RESTARTED, HEALTHY), (0x01050001, HEALTHY),  # asleep
    (0x00130003, 0x00130003), (0x01030003, 0x01030003)])  # halted by somebody else
def test_a_core_that_works_gives_no_doubt(samples):
    assert live.judge(samples) is None


@pytest.mark.parametrize("samples,cause,halt_helps", [
    ((LOCKUP, HEALTHY), "0x02190001", True), ((HEALTHY, LOCKUP), "0x02190001", True),
    ((LOCKUP,), "lockup", True), ((HEALTHY, RESTARTED), "restarted during the read (DHCSR 0x03110001)", True),
    ((HEALTHY, HEALTHY, RESTARTED, HEALTHY), "restarted", True),  # J-Link started twice
    ((HEALTHY,), "did not show", False), ((), "did not show", False),
    ((HEALTHY, dhcsr.NO_ANSWER), "0xFFFFFFFF", False), ((dhcsr.NO_ANSWER, HEALTHY), "0xFFFFFFFF", False),
    ((HEALTHY, 0), "0x00000000", False), ((HEALTHY, 0x01010000), "0x01010000", False),
])
def test_every_reason_to_doubt(samples, cause, halt_helps):
    doubt = live.judge(samples)
    assert doubt is not None and cause in doubt.cause and doubt.halt_helps is halt_helps


def test_the_reads_stand_between_the_samples():
    for script, reads in (
        (pp.read_script(PRE, 0x80010000, 4), ["mem32 0x80010000, 0x4"]),
        (pd.dump_script(PRE, "/tmp/x.bin", 0x80010000, 0x4000), ["savebin /tmp/x.bin 0x80010000 0x4000"]),
    ):
        assert live.with_samples(PRE, script).splitlines() == [*PRE, READ, *reads, READ, "exit"]
    with pytest.raises(ValueError):
        live.with_samples(PRE, "connect\nexit\n")


def test_a_read_of_dhcsr_itself():
    assert live.shows_dhcsr(0xE000EDF0, 1) and live.shows_dhcsr(0xE000EDEC, 2)
    assert not live.shows_dhcsr(0xE000EDEC, 1) and not live.shows_dhcsr(0xE000EDF4, 4)


@pytest.mark.parametrize("resume", [True, False])
def test_the_script_with_a_halt(resume):
    script = pd.halted_script(PRE, "/tmp/x.bin", 0x80010000, 0x4000, resume)
    end = ["go", READ] if resume else []
    assert script.splitlines() == [
        *PRE, "h", READ, "savebin /tmp/x.bin 0x80010000 0x4000", READ, *end, "exit"]


def _session(first, second, after, *, resume=True):
    words = iter((first, second, after))
    out = "AP[3]: Core found\n"
    for line in pd.halted_script(PRE, "/tmp/x.bin", 0x80010000, 0x4000, resume).splitlines():
        out += f"J-Link>{line}\n"
        if line == READ and (word := next(words)) is not None:
            out += f"E000EDF0 = {word:08X}\n"
    return out + "Script processing completed.\n"


@pytest.mark.parametrize("first,second,proven", [
    (0x00130003, 0x00130003, True), (0x00130003, HEALTHY, False), (HEALTHY, 0x00130003, False),
    (0x00130003, None, False), (None, 0x00130003, False)])
def test_the_proof_of_the_halt_does_not_count_the_release(first, second, proven):
    text = _session(first, second, HEALTHY)
    _facts, why = halt_proof(through_reads(text, 2) or text, reads=2)
    assert (why is None) is proven


def test_the_release_is_the_word_behind_go():
    halted = 0x00130003
    assert pr.resume_problem(_session(halted, halted, HEALTHY), True, reads=2) is None
    assert pr.resume_problem(_session(halted, halted, LOCKUP), True, reads=2) is None  # as before
    for after in (halted, None):
        assert "left halted" in pr.resume_problem(_session(halted, halted, after), True, reads=2)
    cut = _session(halted, halted, HEALTHY).split("J-Link>savebin")[0]
    assert "left halted" in pr.resume_problem(cut, True, reads=2)


@pytest.mark.parametrize("name,doubt", [
    ("V10.16/ram-start-locked-up.txt", "lockup"), ("V9.74/ram-go-while-running.txt", None),
    ("V10.16/ram-go-while-running.txt", None)])
def test_recorded_words_are_read(name, doubt):
    """J-Link's own spelling of the word, with the last sample of a recorded session."""
    text = (RECORDED / name).read_text(encoding="utf-8")
    words = dhcsr.samples(text)
    assert words and jlink_output.read(text) is not None
    found = live.judge([HEALTHY, words[-1] & ~dhcsr.S_RESET_ST])
    assert (found is None) if doubt is None else doubt in found.cause


@pytest.mark.parametrize("path", sorted(RECORDED.rglob("*.txt")), ids=lambda p: f"{p.parent.name}-{p.stem}")
def test_every_recorded_word_of_a_working_core_is_plausible(path):
    words = dhcsr.samples(path.read_text(encoding="utf-8"))
    assert all(live.plausible(w) for w in words), [f"{w:08X}" for w in words]


@pytest.mark.parametrize("doubt", [live.Doubt("the core restarted", True), live.Doubt("no state", False)])
def test_the_messages_have_the_cause_and_a_next_step(doubt):
    command = live.dump_command(0x80000000, 0x40000, "--halt --core m55_he")
    assert command == "tan probe dump 0x80000000 0x40000 --out FILE --halt --core m55_he"
    said = [live.dump_refused("a.bin", doubt, "--halt"), live.read_warning(doubt, command),
            live.list_warning(doubt), live.bad_list(doubt, command)]
    for text in said:
        assert f"because {doubt.cause}, and then" in text
        assert ("Check the debug cable" in text) is not doubt.halt_helps
    assert ("--halt" in said[0]) is ("--halt" in said[1]) is doubt.halt_helps
    assert live.dump_command(0x80000000, 0x40000, None) is None
    for text in (live.dump_refused("a.bin", doubt, None), live.read_warning(doubt, None),
                 live.bad_list(doubt, None)):  # another core than the M55-HE and the M55-HP
        assert "--halt" not in text and "None" not in text
        assert ("cannot make a safe dump" in text) is doubt.halt_helps
    assert "complete package" not in said[3] and "do not replace it" in said[3]
