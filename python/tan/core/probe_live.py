# SPDX-License-Identifier: Apache-2.0
"""Can the words of a `tan probe` read without a halt be trusted (tan-cli#1755)? Pure.

While the core is in lockup or restarts, single words of a live read come back as 00000000, and
J-Link reports no error: 612 and 684 of the words of a whole E1M-AEN803 flash memory. So tan reads
DHCSR before and after the read, in the same session and without a halt.

- S_LOCKUP in any sample is a lockup.
- S_RESET_ST counts only from the second sample on. The bit stays set until it is read, so the
  first sample can show a reset from long before. Each read clears it, also one of J-Link itself:
  a reset is missed when J-Link reads DHCSR on its own between it and the second sample.
- A lockup that starts and ends between the two samples is not seen, and neither is a wrong word
  whose reason is another one."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tan.core import dhcsr
from tan.core.boot_list_report import CHECK_AND_REPEAT

SAMPLE = dhcsr.HALT_LINES[1]
SAMPLES = 2


@dataclass(frozen=True)
class Doubt:
    """`cause`: half a sentence. `halt_helps`: a read of the halted core avoids it."""

    cause: str
    halt_helps: bool


def shows_dhcsr(address: int, words: int) -> bool:
    """The user reads DHCSR itself. A sample in front of it would clear the bits to see."""
    return address <= int(dhcsr.ADDRESS, 16) < address + 4 * words


def with_samples(pre: Sequence[str], script: str) -> str:
    """`script` (`pre`, the reads, `exit`) with a DHCSR read in front of and behind the reads."""
    lines = script.splitlines()
    if lines[: len(pre)] != list(pre) or lines[-1] != "exit":
        raise ValueError("the script does not have the form `pre`, reads, `exit`")
    return "\n".join([*pre, SAMPLE, *lines[len(pre):-1], SAMPLE, "exit"]) + "\n"


def plausible(value: int) -> bool:
    """A debugger is attached, so C_DEBUGEN is set in every real answer."""
    return value != dhcsr.NO_ANSWER and bool(value & dhcsr.C_DEBUGEN)


def judge(samples: Sequence[int]) -> Doubt | None:
    """Why words that were read between `samples` can be wrong, or `None`."""
    for value in samples:
        if plausible(value) and value & dhcsr.S_LOCKUP:
            return Doubt(f"the program on the board crashed and the core is in lockup (DHCSR 0x{value:08X})",
                         True)
    for value in samples:
        if not plausible(value):
            return Doubt(f"tan could not read the state of the core (DHCSR reads 0x{value:08X})", False)
    if len(samples) < SAMPLES:
        return Doubt("J-Link did not show the state of the core (DHCSR) before and after the read", False)
    for value in samples[1:]:
        if value & dhcsr.S_RESET_ST:
            return Doubt(f"the core restarted during the read (DHCSR 0x{value:08X})", True)
    return None


#: The next step when the attached core is another one.
NO_HALT = ("tan can halt only the M55 cores of an E1M-AEN module, so it cannot make a safe dump of this "
           "memory now. Load a working program first.")


def dump_command(address: int, length: int, option: str | None) -> str | None:
    """`option`: `--halt` with its `--core`, or `None` when tan cannot halt the attached core."""
    return option and f"tan probe dump 0x{address:X} 0x{length:X} --out FILE {option}"


def _step(doubt: Doubt, usable: str | None, text: str) -> str:
    return CHECK_AND_REPEAT if not doubt.halt_helps else text if usable else NO_HALT


def dump_refused(path: str, doubt: Doubt, option: str | None) -> str:
    """The cause and the next step."""
    step = _step(doubt, option, f"Run the command again with `{option}`: it stops the program on the "
                 "board for the time of the read.")
    return (f"{path} was not written, because {doubt.cause}, and then single words can wrongly read "
            f"as 0. {step}")


def read_warning(doubt: Doubt, command: str | None) -> str:
    """`command`: the dump that reads the same memory with a halt."""
    step = _step(doubt, command, f"`{command}` reads this memory while the core is halted.")
    return f"The values may be wrong, because {doubt.cause}, and then single words can read as 0. {step}"


def list_warning(doubt: Doubt) -> str:
    """For a boot list that was read well, or is empty."""
    step = "Run the command again to compare." if doubt.halt_helps else CHECK_AND_REPEAT
    return (f"The boot list may be read wrongly, because {doubt.cause}, and then single words can "
            f"read as 0. {step}")


def bad_list(doubt: Doubt, command: str | None) -> str:
    """Instead of `boot_list_report.bad_list_message`: a list that may be fine is no reason to
    write a new package."""
    step = _step(doubt, command, "Run the command again. If the result is the same, save the memory "
                 f"with `{command}`, which reads it while the core is halted.")
    return (f"The boot list could not be read reliably, because {doubt.cause}, and then single words "
            f"can read as 0. The list on the board may be fine, so do not replace it because of this "
            f"result. {step}")
