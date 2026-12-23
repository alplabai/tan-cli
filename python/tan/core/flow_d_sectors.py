# SPDX-License-Identifier: Apache-2.0
"""The J-Link lines that keep the data beside an image, and what J-Link says about them
(tan-cli#1712). Pure.

A write session first runs `verifybin` with the old bytes of every partly covered sector, then
`loadbin` with whole sectors. These pre-checks must be the first access to the sectors in their
J-Link process: after a `savebin`, a `verifybin` of the same sector only checks J-Link's cache."""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tan.core import dhcsr
from tan.core.flash_plan import commander_path, validate_commander_path
from tan.core.flow_d_report import hex_addr
from tan.core.sector_pad import Region, SectorPadError, whole_sectors

READ_DHCSR = dhcsr.HALT_LINES[1]
_PASSED = "Verify successful."
_DIFFERS = re.compile(r"\bVerify failed\b", re.I)
_PROMPT = re.compile(r"J-Link>")
_LOAD = re.compile(r"J-Link>[ \t]*loadbin\b|'loadbin':|Downloading file", re.I)
#: What J-Link prints around the answer of a `verifybin`.
_NO_ANSWER = re.compile(r"Loading binary file |Reading \d+ bytes |Script processing completed")


@dataclass(frozen=True)
class Swap:
    """One image of the plan, and the whole-sector file that is written instead."""

    path: str
    address: str
    region: Region
    new_path: str


@dataclass(frozen=True)
class PreChecks:
    """`expected` pre-checks were sent; `passed` and `failed` of them have an answer before the
    first `loadbin`. `differs`: J-Link read other data. `error`: what it said when a check failed
    for another reason (`""` for no answer). `rest` is the transcript without them."""

    expected: int
    passed: int
    failed: int
    differs: bool
    error: str | None
    rest: str


def _is(line: str, command: str) -> bool:
    return line.lower().startswith(command + " ")


def savebin_line(path: str, address: int, size: int) -> str:
    validate_commander_path(path, "the path of a sector file")
    return f"savebin {commander_path(path)} {hex_addr(address)} 0x{size:X}"


def _up_to_connect(script: str) -> list[str]:
    head, found, _ = script.partition("\nconnect\n")
    if not found:
        raise SectorPadError("the write script has no `connect` line")
    return [*head.splitlines(), "connect"]


def whole_sector_script(script: str, swaps: Sequence[Swap], old: Sequence[tuple[int, str]]) -> str:
    """The write script with whole-sector files, and one pre-check per `(base, file)` of `old`
    before the first `loadbin`. Refuses a script that has any other write in it."""
    new = {}
    for swap in swaps:
        validate_commander_path(swap.new_path, "the path of a sector file")
        source = f"{commander_path(swap.path)} {swap.address}"
        target = f"{commander_path(swap.new_path)} {hex_addr(whole_sectors(swap.region)[0])}"
        new[f"loadbin {source}, noreset"] = f"loadbin {target}, noreset"
        new[f"verifybin {source}"] = f"verifybin {target}"
    out: list[str] = []
    first_load = None
    for line in script.splitlines():
        if _is(line, "loadbin") or _is(line, "verifybin"):
            if line not in new:
                raise SectorPadError(f"the write script has an unknown line: {line}")
            if first_load is None:
                first_load = len(out)
            line = new.pop(line)
        out.append(line)
    if new or first_load is None:
        raise SectorPadError("the write script does not write every image once")
    for _base, path in old:
        validate_commander_path(path, "the path of a sector file")
    out[first_load:first_load] = [
        f"verifybin {commander_path(path)} {hex_addr(base)}" for base, path in old]
    return "\n".join(out) + "\n"


def compare_script(script: str, reads: Sequence[tuple[int, int, str]]) -> str:
    """A new session that halts and writes nothing: `(address, size, file)` of each range. DHCSR
    before and after the reads shows whether debug access answered."""
    return "\n".join([
        *_up_to_connect(script), READ_DHCSR,
        *(savebin_line(path, address, size) for address, size, path in reads),
        READ_DHCSR, "exit"]) + "\n"


def debug_access_answered(transcript: str) -> bool:
    """For `compare_script`: both reads of DHCSR gave a real value."""
    values = dhcsr.samples(transcript)
    return len(values) >= 2 and dhcsr.NO_ANSWER not in values


def _verify_key(line: str) -> tuple[str, str] | None:
    """`(file name, address)` of a `verifybin` line. Without the folder: J-Link prints a path in
    the code page of Windows, so a folder such as `C:\\Users\\Müller` can come back changed."""
    words = line.split()
    if len(words) < 3 or words[0].lower() != "verifybin":
        return None
    path = " ".join(words[1:-1]).strip('"')
    return re.split(r"[\\/]", path)[-1], words[-1].upper()


def _error_in(answer: str) -> str:
    lines = [ln.strip() for ln in answer.splitlines()]
    return next((ln for ln in lines if ln and not _NO_ANSWER.match(ln)), "")


def judge_prechecks(script: str, transcript: str) -> PreChecks:
    """Match each pre-check of `script` with J-Link's own answer to it. An answer counts only
    between the echo of its command and the next command, and before any sign of a `loadbin`."""
    wanted: list[tuple[str, str] | None] = []
    for line in script.splitlines():
        if _is(line, "loadbin"):
            break
        if _is(line, "verifybin"):
            wanted.append(_verify_key(line))
    else:
        wanted = []  # a session without a write
    load = _LOAD.search(transcript)
    first_load = load.start() if load else len(transcript)
    starts = [m.start() for m in _PROMPT.finditer(transcript, 0, first_load)]
    answers: dict[Any, bool] = {}
    bad = []
    rest = [transcript[: starts[0]]] if starts else []
    for start, end in zip(starts, [*starts[1:], first_load]):
        part = transcript[start:end]
        command, _, answer = part.removeprefix("J-Link>").partition("\n")
        key = _verify_key(command)
        if key is None or key not in wanted:
            rest.append(part)
            continue
        good = _PASSED in answer and not _DIFFERS.search(answer)
        answers[key] = answers.get(key, True) and good
        if not good:
            bad.append(answer)
    rest.append(transcript[first_load:] if starts else transcript)
    passed = sum(answers.values())
    differs = any(_DIFFERS.search(a) for a in bad)
    return PreChecks(
        len(wanted), passed, len(answers) - passed, differs,
        _error_in(bad[0]) if bad and not differs else None, "".join(rest))


def new_data_checks(script: str, checks: PreChecks) -> tuple[int, int]:
    """`(passed, expected)` of the `verifybin` lines after the write. J-Link V9.74 can go on
    after a failed one and exit with 0."""
    sent = sum(_is(line, "verifybin") for line in script.splitlines()) - checks.expected
    last = 0
    for load in _LOAD.finditer(checks.rest):
        last = load.end()
    return checks.rest.count(_PASSED, last), sent
