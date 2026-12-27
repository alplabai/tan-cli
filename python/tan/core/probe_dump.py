# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1670: the pure half of `tan probe dump ADDR LENGTH --out FILE` -- argument and
range checks, and the J-Link Commander script.

The script is `tan probe read`'s with one `savebin` (a memory read into a host file) in place
of `mem32`. It sends nothing that writes, halts, resets or runs the target. With `--halt`
(tan-cli#1755) `halted_script` halts the core for the `savebin` and lets it run again."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Sequence

from tan.core import dhcsr
from tan.core.flash_plan import FlashPlanError, commander_path, validate_commander_path
from tan.core.probe_plan import (
    CODE_BAD_ARGUMENT,
    CODE_READ_TOO_LARGE,
    CODE_READ_UNSAFE_REGION,
    ProbeArgError,
    parse_number,
    parse_read,
    window_refusal,
)

CODE_OUT_EXISTS = "probe.out-exists"

#: Most bytes one dump reads, so that a mistyped length cannot fill the disk. The MRAM of an
#: Ensemble E8 is far smaller.
MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class DumpRequest:
    address: int
    length: int
    #: Absolute path of the file to write.
    out: str
    force: bool
    halt: bool = False


def _bad(message: str) -> ProbeArgError:
    return ProbeArgError(CODE_BAD_ARGUMENT, message)


def parse_range(address: str | None, length: str | None) -> tuple[int, int]:
    """`(address, length in bytes)`, or `ProbeArgError`. The whole range is checked."""
    if address is None or length is None:
        raise _bad("`tan probe dump` needs an address and a length in bytes")
    addr, size = parse_number(address, "the address"), parse_number(length, "the length")
    if addr % 4 or size % 4:
        raise _bad(f"address 0x{addr:X} and length 0x{size:X} must both be multiples of 4")
    if size < 4:
        raise _bad("the length must be at least 4 bytes")
    if size > MAX_BYTES:
        raise ProbeArgError(
            CODE_READ_TOO_LARGE,
            f"{size} bytes requested; `tan probe dump` reads at most {MAX_BYTES} (64 MiB) per call",
        )
    if addr + size > 0x100000000:
        raise _bad("the dump would run past the 32-bit address space")
    refusal = window_refusal(addr, size // 4, "dump")
    if refusal:
        raise ProbeArgError(CODE_READ_UNSAFE_REGION, refusal)
    return addr, size


def parse_out(out: str | None, force: bool) -> str:
    """The absolute path to write, or `ProbeArgError`. `tan flash --raw` puts the path in a
    Commander script line, so a path it would refuse is refused here."""
    if not out:
        raise _bad("`tan probe dump` needs --out FILE")
    if out.startswith("-"):
        raise _bad(f"--out needs a file name, but its value is {out!r}; for a name that starts "
                   "with '-', write ./ before it")
    try:
        validate_commander_path(out, "--out")
    except FlashPlanError as err:
        raise _bad(str(err)) from err
    path = os.path.abspath(out)
    if os.path.isdir(path):
        raise _bad(f"--out {path} is a directory")
    if not os.path.isdir(os.path.dirname(path)):
        raise _bad(f"--out {path}: its directory does not exist")
    if os.path.lexists(path) and not force:
        raise ProbeArgError(CODE_OUT_EXISTS, exists_message(path))
    return path


def exists_message(path: str) -> str:
    return f"{path} already exists; pass --force to overwrite it"


def parse_dump(
    address: str | None, length: str | None, out: str | None, force: bool, halt: bool = False
) -> DumpRequest:
    """Every check that needs no J-Link."""
    addr, size = parse_range(address, length)
    return DumpRequest(addr, size, parse_out(out, force), force, halt)


def memory_target(
    verb: str, address: str | None, count: str | None, out: str | None, force: bool,
    halt: bool = False,
) -> tuple[int, int] | DumpRequest | None:
    """`read`'s `(address, words)`, `dump`'s request, or `None` for a verb that takes no
    address. Raises `ProbeArgError`, the unsafe-window refusal included."""
    if verb == "dump":
        return parse_dump(address, count, out, force, halt)
    if out is not None or force or halt:
        raise _bad("--out, --force and --halt are dump options")
    if verb != "read":
        if address is not None or count is not None:
            raise _bad(f"`tan probe {verb}` takes no address")
        return None
    if address is None:
        raise _bad("`tan probe read` needs an address")
    addr, words = parse_read(address, count)
    refusal = window_refusal(addr, words)
    if refusal:
        raise ProbeArgError(CODE_READ_UNSAFE_REGION, refusal)
    return addr, words


def dump_script(pre: Sequence[str], dest: str, address: int, length: int) -> str:
    """`connect`, ONE `savebin`, `exit`: the form tan's Flow D read-back sends."""
    validate_commander_path(dest, "the dump file path")
    return "\n".join(
        [*pre, f"savebin {commander_path(dest)} 0x{address:X} 0x{length:X}", "exit"]) + "\n"


def halted_script(pre: Sequence[str], dest: str, address: int, length: int, resume: bool) -> str:
    """The same `savebin` with the core halted, and DHCSR in front of and behind it as the proof of
    the halt (`flow_d_halt.halt_proof`). Then `go` + DHCSR when `resume`, so
    not for a core that was halted already. Send it without `-ExitOnError`, so that `go` is sent also
    after a failed read."""
    read = dhcsr.HALT_LINES[1]
    [save] = [s for s in dump_script((), dest, address, length).splitlines() if s != "exit"]
    end = ["go", read] if resume else []
    return "\n".join([*pre, *dhcsr.HALT_LINES, save, read, *end, "exit"]) + "\n"


def before_release(transcript: str) -> str:
    """The part of the session of `halted_script` before its `go`. The core runs after that line."""
    return re.split(r"J-Link>[ \t]*go\b", transcript, maxsplit=1)[0]


def no_halt(failed: int, tries: int) -> str:
    """At how many of the `tries` the core did not halt."""
    if failed == tries:
        return f"the core did not halt in {tries} tries"
    return f"the core did not halt at {'the first try' if failed == 1 else f'the first {failed} tries'}"


def no_state(failed: int, tries: int) -> str:
    """The same for the state of the core in front of the halt."""
    what = "DHCSR (0xE000EDF0) could not be read twice"
    if tries == 1:
        return what
    if failed == tries:
        return f"{what} in one session, in {tries} tries"
    return f"{what} in one session at {'the first try' if failed == 1 else f'the first {failed} tries'}"


def dump_options(options: Sequence[str]) -> tuple[str, ...]:
    """`options` plus `-ExitOnError 1`, so that a failed `savebin` fails the session."""
    return (*options, "-ExitOnError", "1")


def dump_timeout_s(length: int, speed_khz: int, floor_s: float) -> float:
    """Four times the bare SWD bit time of the range, and never less than `floor_s`."""
    return max(floor_s, 4 * length * 8 / (speed_khz * 1000))


def size_problem(expected: int, actual: int | None) -> str | None:
    """Why the file J-Link wrote is not the whole region, or `None`."""
    if actual == expected:
        return None
    got = "no file" if actual is None else f"only {actual} bytes" if actual < expected else (
        f"{actual} bytes")
    return f"J-Link wrote {got} instead of {expected} bytes"
