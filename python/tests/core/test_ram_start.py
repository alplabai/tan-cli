# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1703: the values of the core decide whether `setpc` and `go` worked, not the words
J-Link prints. Recorded: the load sessions of J-Link V9.74 and V10.16, and with the start checks
those of V10.16 (`ram-*.txt`). The other answers to the start checks are SYNTHETIC
(`ram_start_transcripts`)."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.core.ram_load_check import load_problem, target_state
from tan.core.ram_start import Start, read_start, start_problem
from tests.core.ram_start_transcripts import HALTED, RUNNING, with_checks

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "jlink_transcripts"
RECORDED = {v: (FIXTURES / v / "flash-ram.txt").read_text(encoding="utf-8")
            for v in ("V9.74", "V10.16")}
VERSIONS = pytest.mark.parametrize("version", RECORDED)
ENTRY = 0x6ED8
IMAGE = SimpleNamespace(base=0x0, entry=ENTRY, initial_sp=0x20009320, reset_vector=0x6ED9)
SETPC, GO = f"J-Link>setpc 0x{ENTRY:X}\n", "J-Link>go\n"
NEW_WORDS = "The core state changed.\n"
S_RETIRE_ST, S_RESTART_ST, S_RESET_ST, S_LOCKUP = 1 << 24, 1 << 26, 1 << 25, 1 << 19
S_SLEEP = 1 << 18


def good(version, **kw):
    return with_checks(RECORDED[version], kw.pop("pc", ENTRY), **kw)


@VERSIONS
def test_the_values_prove_the_start(version):
    assert (read_start(good(version)).problem, read_start(good(version)).core) == (None, "running")
    assert load_problem(good(version), IMAGE) is None


@VERSIONS
def test_the_recorded_session_without_the_checks_still_reads_as_started(version):
    """The older script. A run of today's script must show the checks (`load_problem`)."""
    assert start_problem(RECORDED[version]) is None
    assert read_start(RECORDED[version]).core is None
    assert "did not run `Regs` after `setpc`" in load_problem(RECORDED[version], IMAGE)


@VERSIONS
@pytest.mark.parametrize("at", [SETPC, GO])
def test_an_unknown_line_is_ignored_when_the_values_prove_the_start(version, at):
    out = good(version).replace(at, at + NEW_WORDS)
    assert load_problem(out, IMAGE) is None


@VERSIONS
def test_a_refusal_of_setpc_with_new_words_is_no_success(version):
    """The PC still has another value, or it could not be read."""
    out = good(version, pc=0x0ED2).replace(SETPC, SETPC + NEW_WORDS)
    assert start_problem(out) == (
        "`setpc` did not work: J-Link shows the PC 0x00000ED2 and not the entry 0x00006ED8. "
        "J-Link said: The core state changed.")
    out = good(version, pc=None).replace(SETPC, SETPC + NEW_WORDS)
    assert start_problem(out) == (
        "the start is not proven: the PC could not be read after `setpc`. J-Link said: The core "
        "state changed.")


@VERSIONS
@pytest.mark.parametrize("gone,why", [
    ({"pc": None}, "the PC could not be read after `setpc`"),
    ({"halted": None}, "DHCSR could not be read before `go`"),
    ({"after": None}, "DHCSR could not be read after `go`"),
])
def test_a_check_without_its_value_is_no_proof(version, gone, why):
    """A core that never halted looks the same as one that runs after `go`."""
    out = good(version, **gone)
    assert read_start(out) == Start(f"the start is not proven: {why}")
    assert load_problem(out, IMAGE) is not None


@VERSIONS
def test_a_checked_session_that_ends_after_go_is_no_proof(version):
    head, go, tail = good(version).partition(GO)
    out = head + go + tail.partition("J-Link>mem32")[0]
    assert start_problem(out) == (
        "the start is not proven: the core was not read after `go`")


@VERSIONS
def test_a_wrong_pc_without_any_words_is_no_success(version):
    assert start_problem(good(version, pc=0x0ED2)).startswith("`setpc` did not work")


@VERSIONS
@pytest.mark.parametrize("halted,after,why", [
    (HALTED, HALTED, "the core is still halted after `go` (DHCSR = 0x00130003)"),
    (HALTED, HALTED | S_RESET_ST, "the core was reset after `go` (DHCSR = 0x02130003)"),
    (HALTED, 0x02110001, "the core was reset after `go` (DHCSR = 0x02110001)"),
    (HALTED, 0x02190001, "the core was reset after `go` (DHCSR = 0x02190001)"),
    # sticky bits from before the halt: nothing cleared them, so they prove nothing
    (None, HALTED | S_RETIRE_ST, "DHCSR could not be read before `go`"),
    (HALTED, None, "DHCSR could not be read after `go`"),
    (RUNNING, RUNNING, "the core was not halted before `go` (DHCSR = 0x05110001)"),
])
def test_a_refusal_of_go_with_new_words_is_no_success(version, halted, after, why):
    out = good(version, halted=halted, after=after).replace(GO, GO + NEW_WORDS)
    assert start_problem(out) == (
        f"the start is not proven: {why}. J-Link said: The core state changed.")
    assert target_state(out, IMAGE) == (
        "`go` was sent, so the core may be running in an untrusted state")


@VERSIONS
def test_without_the_checks_an_unknown_line_after_go_is_no_proof(version):
    out = RECORDED[version].replace(GO, GO + NEW_WORDS)
    assert start_problem(out) == (
        "the start is not proven: after `go` J-Link printed `The core state changed.`, which tan "
        "does not know, and the core was not read")


@VERSIONS
@pytest.mark.parametrize("words", [
    "ERROR: no", "Unknown command.", "Failed to start CPU.", "CPU could not be started", "NOT OK",
    "OK (returned: -1)", "Invalid argument"])
def test_a_known_refusal_fails_unless_the_values_prove_the_start(version, words):
    """After `go` the values beat the words, so that a harmless new line is no refusal."""
    out = good(version).replace(SETPC, f"{SETPC}{words}\n")
    assert start_problem(out) == f"setpc was rejected: {words}"
    out = good(version, after=HALTED).replace(GO, f"{GO}{words}\n")
    assert start_problem(out) == f"go was rejected: {words}"
    out = good(version).replace(GO, f"{GO}{words}\n")
    assert read_start(out) == Start(None, "running", words) and load_problem(out, IMAGE) is None


@VERSIONS
@pytest.mark.parametrize("after,core,state", [
    (HALTED | S_RETIRE_ST, "halted", "started, then halted"),
    (HALTED | S_RESTART_ST, "halted", "started, then halted"),
    (RUNNING | S_LOCKUP, "locked-up", "started, then the core locked up"),
])
def test_a_program_that_stops_right_after_the_start_was_started(version, after, core, state):
    """That is no refusal of `go`."""
    out = good(version, after=after)
    assert (read_start(out).problem, read_start(out).core) == (None, core)
    assert load_problem(out, IMAGE) is None
    assert target_state(out, IMAGE) == f"the image was {state}"


@VERSIONS
def test_every_start_check_must_be_in_the_session(version):
    whole = good(version)
    cuts = re.findall(r"J-Link>(?:Regs|mem32 0xE000EDF0, 0x1)\n(?:[^J].*\n)+", whole.partition(SETPC)[2])
    assert len(cuts) == 3
    head, setpc, tail = whole.partition(SETPC)
    for cut, name in ((cuts[0], "`Regs` after `setpc`"),
                      (tail.partition(GO)[2].partition("J-Link>exit")[0], "after `go`")):
        assert name in load_problem(head + setpc + tail.replace(cut, "", 1), IMAGE)


# ── recorded with the start checks (V10.16, `ramcon` image on the M55-HE) ───

RAMCON = SimpleNamespace(base=0x0, entry=0x6FC8, initial_sp=0x2000A0F0, reset_vector=0x6FC9)


def recorded(name, version="V10.16"):
    return (FIXTURES / version / f"{name}.txt").read_text(encoding="utf-8")


def test_a_recorded_start_is_proven():
    out = recorded("ram-start")
    assert (read_start(out).problem, read_start(out).core) == (None, "running")
    assert load_problem(out, RAMCON) is None


def test_the_old_pc_in_the_core_before_go_is_no_refusal():
    """J-Link holds the new PC back until `go`: the core's own register (DCRDR) still has the
    old one, `Regs` has the entry. The start worked."""
    out = recorded("ram-start-core-pc")
    before = out.partition(GO)[0]
    assert "E000EDF8 = 000071DE" in before and "PC = 00006FC8" in before.partition("J-Link>setpc")[2]
    assert (read_start(out).problem, read_start(out).core) == (None, "running")
    assert load_problem(out, RAMCON) is None


def test_a_recorded_breakpoint_at_the_entry_is_started_then_halted():
    """The recording waits 200 ms between `go` and the read, tan's script does not."""
    out = recorded("ram-start-halted").replace("J-Link>Sleep 200\nSleep(200 ms)\n", "")
    assert "E000EDF0 = 04130003" in out
    assert (read_start(out).problem, read_start(out).core) == (None, "halted")


def test_a_recorded_lock_up_is_seen():
    out = recorded("ram-start-locked-up")
    assert "E000EDF0 = 05190001" in out
    assert (read_start(out).problem, read_start(out).core) == (None, "locked-up")


def test_a_recorded_refusal_of_setpc_is_named():
    """`-ExitOnError 1` ends the script there, so there is no `go`."""
    assert start_problem(recorded("ram-setpc-refused")) == (
        "setpc was rejected: Syntax: SetPC <addr>")


@VERSIONS
@pytest.mark.parametrize("sleeps", [0, S_SLEEP])
def test_only_a_core_that_is_not_locked_up_counts_as_running(version, sleeps):
    """S_HALT is clear in all of them. A sleeping core runs."""
    running = good(version, after=0x01110001 | sleeps)
    locked = good(version, after=0x01110001 | S_LOCKUP | sleeps)
    assert (read_start(running).core, read_start(locked).core) == ("running", "locked-up")


def test_a_dump_of_another_command_is_not_taken_for_the_check():
    """A watch on DHCSR later in the session does not replace the read directly after `go`."""
    out = good("V9.74", after=None).replace(
        "J-Link>exit", "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 05110001 \nJ-Link>exit")
    assert "DHCSR could not be read after `go`" in start_problem(out)
