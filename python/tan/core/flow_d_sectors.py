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
from tan.core.jlink_output import HALT_FAILURES
from tan.core.sector_pad import Region, SectorPadError, whole_sectors
from tan.core.watchdog import is_gate

READ_DHCSR = dhcsr.HALT_LINES[1]
_PASSED = "Verify successful."
_DIFFERS = re.compile(r"\bVerify failed\b", re.I)
#: Any other line proves nothing: when a part of the output is lost, the answer can end with lines
#: of a later command, such as the errors that J-Link prints after a normal reset.
_CHECK_FAILED = re.compile(
    r"\bVerify failed\b|(?:could not|cannot) read memory|(?:could not|cannot|failed to) open (?:the )?file",
    re.I)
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
    for another reason (`""` for no answer). `stopped`: the last command in the whole transcript is
    a check, and its answer has the words of a failed check (`_CHECK_FAILED`). `rest` is the
    transcript without the pre-checks and without the gates of the watchdog (tan-cli#1754)."""

    expected: int
    passed: int
    failed: int
    differs: bool
    error: str | None
    stopped: bool
    rest: str


@dataclass(frozen=True)
class NewChecks:
    """`passed` of the `expected` checks after the write are good. `failed`: J-Link printed
    `Verify failed` after the write had started."""

    passed: int
    expected: int
    failed: bool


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


def compare_script(
    script: str, reads: Sequence[tuple[int, int, str]], halted: bool = False,
) -> str:
    """A new session that writes nothing: `(address, size, file)` of each range. DHCSR before and
    after the reads shows whether debug access answered. `halted`: halt the core for the reads and
    let it run on after them; there is no reset."""
    return "\n".join([
        *_up_to_connect(script), *(["h"] if halted else []), READ_DHCSR,
        *(savebin_line(path, address, size) for address, size, path in reads),
        READ_DHCSR, *(["g"] if halted else []), "exit"]) + "\n"


def read_while_halted(transcript: str) -> bool:
    """For `compare_script(halted=True)`: the core was halted before and after the reads."""
    values = dhcsr.samples(transcript)
    return len(values) >= 2 and all(dhcsr.proves_halt(v) for v in values)


def halt_failed(transcript: str) -> bool:
    """For the same script, and for the halt check: J-Link says so, or a real value of DHCSR shows a
    core that runs."""
    return any(line in transcript for line in HALT_FAILURES) or any(
        v != dhcsr.NO_ANSWER and not dhcsr.proves_halt(v) for v in dhcsr.samples(transcript))


def left_halted(transcript: str) -> bool:
    """For the same script: the core was halted, and nothing shows that `g` was sent."""
    return (
        any(dhcsr.proves_halt(v) for v in dhcsr.samples(transcript))
        and not re.search(r"J-Link>[ \t]*g[ \t]*\r?$", transcript, re.M))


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


def _wanted(script: str) -> tuple[list[Any], list[Any]]:
    """The keys of the `verifybin` lines before the first `loadbin`, and of those after it. A
    script without a write has none."""
    before: list[Any] = []
    after: list[Any] | None = None
    for line in script.splitlines():
        if _is(line, "loadbin"):
            after = after or []
        elif _is(line, "verifybin") and not is_gate(line):
            (before if after is None else after).append(_verify_key(line))
    return ([], []) if after is None else (before, after)


def _parts(transcript: str, first: int, last: int) -> list[tuple[int, int, Any, str]]:
    """Every command J-Link echoed in `[first, last)`: `(start, end, key of a verifybin, answer)`.
    An answer ends at the next command."""
    starts = [m.start() for m in _PROMPT.finditer(transcript, first, last)]
    out = []
    for start, end in zip(starts, [*starts[1:], last]):
        command, _, answer = transcript[start:end].removeprefix("J-Link>").partition("\n")
        out.append((start, end, _verify_key(command), answer))
    return out


def last_step(transcript: str) -> tuple[str, str]:
    """The last command that J-Link echoed, and everything after it. `("", "")` without one."""
    starts = [m.end() for m in _PROMPT.finditer(transcript)]
    command, _, answer = transcript[starts[-1]:].partition("\n") if starts else ("", "", "")
    return command.strip(), answer


def _good(answer: str) -> bool:
    return _PASSED in answer and not _DIFFERS.search(answer)


def judge_prechecks(script: str, transcript: str) -> PreChecks:
    """Match each pre-check of `script` with J-Link's own answer to it. An answer counts only
    between the echo of its command and the next command, and before any sign of a `loadbin`."""
    wanted, _after = _wanted(script)
    load = _LOAD.search(transcript)
    first_load = load.start() if load else len(transcript)
    parts = _parts(transcript, 0, first_load)
    answers: dict[Any, bool] = {}
    bad = []
    rest = [transcript[: parts[0][0]]] if parts else []
    stopped = False
    for start, end, key, answer in parts:
        if key is None or key not in wanted:
            # A gate of the watchdog has a judge of its own (`watchdog.judge`), and is no sign of a write.
            if not is_gate(transcript[start:end].removeprefix("J-Link>").partition("\n")[0].strip()):
                rest.append(transcript[start:end])
            continue
        good = _good(answer)
        answers[key] = answers.get(key, True) and good
        if not good:
            bad.append(answer)
            stopped = bool(_CHECK_FAILED.search(answer)) and end == len(transcript)
    rest.append(transcript[first_load:] if parts else transcript)
    passed = sum(answers.values())
    differs = any(_DIFFERS.search(a) for a in bad)
    return PreChecks(
        len(wanted), passed, len(answers) - passed, differs,
        _error_in(bad[0]) if bad and not differs else None, stopped, "".join(rest))


def new_data_checks(script: str, checks: PreChecks) -> NewChecks:
    """Match each `verifybin` after the write with its own answer after the last `loadbin`:
    `loadbin` can print `Verify successful.` itself. V10.16 and V9.74 stop at a failed `verifybin`
    (measured), but the exit code alone is no proof."""
    _before, wanted = _wanted(script)
    loads = list(_LOAD.finditer(checks.rest))
    answers: dict[Any, bool] = {}
    for _start, _end, key, answer in _parts(
            checks.rest, loads[-1].end() if loads else 0, len(checks.rest)):
        if key in wanted:
            answers[key] = answers.get(key, True) and _good(answer)
    failed = _DIFFERS.search(checks.rest, loads[0].start() if loads else 0)
    return NewChecks(sum(answers.values()), len(wanted), bool(wanted and failed))
