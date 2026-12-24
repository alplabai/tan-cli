# SPDX-License-Identifier: Apache-2.0
"""The start checks of the `--ram` load script for transcripts that were recorded before the
script had them (tan-cli#1703).

SYNTHETIC: tan's authors wrote these lines, no J-Link printed them. The shapes are those of
recorded sessions: `Regs` of the load recordings, DHCSR of `jlink_halt_m55_he_v974.txt`
(`00130003` halted, `05110001` after `go`)."""
from __future__ import annotations

HALTED, RUNNING = 0x00130003, 0x05110001
DHCSR_READ = "J-Link>mem32 0xE000EDF0, 0x1\n"


def dhcsr(value: int | None) -> str:
    return DHCSR_READ + ("Could not read memory.\n" if value is None else f"E000EDF0 = {value:08X} \n")


def before_go(pc: int | None, halted: int | None = HALTED) -> str:
    regs = "" if pc is None else f"PC = {pc:08X}, CycleCnt = 003F00DD\n"
    return f"J-Link>Regs\n{regs}{dhcsr(halted)}"


def with_halt(transcript: str, value: int | None = HALTED) -> str:
    """`transcript` with the read of DHCSR right after `halt` (tan-cli#1743)."""
    connect, halt, rest = transcript.partition("J-Link>halt\n")
    assert halt, "the transcript has no `halt`"
    said, prompt, rest = rest.partition("J-Link>")
    return f"{connect}{halt}{said}{dhcsr(value)}{prompt}{rest}"


def with_checks(
    transcript: str, pc: int | None, *, halted: int | None = HALTED, after: int | None = RUNNING
) -> str:
    """`transcript` as a session with the start checks would have printed it."""
    head, go, tail = transcript.partition("J-Link>go\n")
    assert go, "the transcript has no `go`"
    head = with_halt(head)
    answer, prompt, rest = tail.partition("J-Link>")
    return f"{head}{before_go(pc, halted)}{go}{answer}{dhcsr(after)}{prompt}{rest}"
