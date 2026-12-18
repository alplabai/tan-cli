# SPDX-License-Identifier: Apache-2.0
"""What a `tan flash --ram` load transcript proves, and the resets J-Link did on its own
(tan-cli#1610). Pure logic, no IO; the script it judges is `tan.core.ram_run.load_script`.
`tan probe` shares [`attach_reset_marker`]."""
from __future__ import annotations

import re
from collections.abc import Sequence

from tan.core.ram_run import RamImage, _window, check_session, parse_mem32

#: J-Link's fallbacks that reset the target without tan asking (tan-cli#1606, #1610).
#: Matched case-insensitively: V9.74 words the second one `Trying connect under reset`
#: and `Executing connect under reset`.
_RESET_PIN_FALLBACK = "using fallback: reset pin"
_CONNECT_UNDER_RESET = "connect under reset"
#: V9.74's lines for an actual reset-pin pulse. `(Debug logic also reset by reset pin?)` is
#: only a remark about one and must not be counted.
_RESET_PIN_PULSES = ("via reset pin", "toggling reset pin")
#: The J-Link lines that explain a failed load session.
_LOAD_FAILURE_MARKERS = (
    "s_reset_st never gets set",
    _RESET_PIN_FALLBACK,
    "attach to cpu failed",
    _CONNECT_UNDER_RESET,
    "writing target memory failed",
)


def attach_reset_marker(transcript: str) -> str | None:
    """J-Link's own line saying it fell back to connect-under-reset, or `None`."""
    for line in transcript.splitlines():
        if _CONNECT_UNDER_RESET in line.lower():
            return line.strip()
    return None


def reset_fallbacks(transcript: str) -> dict[str, int]:
    """How many times J-Link reports each reset fallback. One announced pin fallback can pulse
    the pin more than once, so the pulses count when there are more of them."""
    lines = transcript.lower().splitlines()
    pulses = sum(any(m in ln for m in _RESET_PIN_PULSES) for ln in lines)
    return {
        "resetPin": max(pulses, sum(_RESET_PIN_FALLBACK in ln for ln in lines)),
        "connectUnderReset": sum(_CONNECT_UNDER_RESET in ln for ln in lines),
    }


def describe_fallbacks(counts: dict) -> str:
    """`reset pin x4, connect under reset x6`; empty when neither happened."""
    named = (("reset pin", "resetPin"), ("connect under reset", "connectUnderReset"))
    return ", ".join(f"{label} x{counts[key]}" for label, key in named if counts.get(key))


def split_load_failure(lines: Sequence[str]) -> tuple[list[str], list[str]]:
    """`(explaining, rest)`: the lines that carry a load-failure marker, one per marker
    combination in order of appearance with ` (xN)` when repeated, and every other line."""
    seen: dict[tuple[str, ...], list] = {}
    rest: list[str] = []
    for line in lines:
        key = tuple(m for m in _LOAD_FAILURE_MARKERS if m in line.lower())
        if key:
            seen.setdefault(key, [line.strip(), 0])[1] += 1
        else:
            rest.append(line)
    return [f"{text} (x{n})" if n > 1 else text for text, n in seen.values()], rest


def takeover_problem(transcript: str) -> str | None:
    """The first echoed `WReg` / `RReg` / `w4` J-Link did not confirm, or `None`. A register
    must come back as `NAME = <value written>`, a word as `Writing <value> -> <address>`."""
    written: dict[str, int] = {}
    for line in transcript.splitlines():
        prompt, _, echo = line.strip().partition("J-Link>")
        words = echo.split()
        if prompt or not words or words[0] not in ("WReg", "RReg", "w4"):
            continue
        answer = (_window(transcript, echo) or "").strip()
        if words[0] == "w4":
            ok = answer.upper() == f"WRITING {words[2][2:]} -> {words[1][2:]}".upper()
        else:
            if words[0] == "WReg":
                written[words[1]] = int(words[2], 16)
            got = re.fullmatch(rf"{words[1]}\s*=\s*(?:0x)?([0-9A-Fa-f]+)", answer)
            ok = got is not None and int(got[1], 16) == written.get(words[1])
        if not ok:
            return f"J-Link did not confirm `{echo}`: {' | '.join(answer.splitlines()) or 'no output'}"
    return None


def exception_problem(transcript: str, *, unread_is_problem: bool = True) -> str | None:
    """Why the halted core cannot take a new image: an exception was active (IPSR not 0)
    before `loadbin`, or, with `unread_is_problem`, no IPSR was printed."""
    halted = transcript.partition("J-Link>halt")[2].partition("J-Link>loadbin")[0]
    found = re.findall(r"\bIPSR = ([0-9A-Fa-f]{3})\b", halted)
    active = next((v for v in found if int(v, 16)), None)
    if active is None and (found or not unread_is_problem):
        return None
    what = (
        f"an exception was active when the core was halted (IPSR = {active})" if active
        else "the IPSR could not be read after the halt, so an exception may have been active"
    )
    return (
        f"{what}; no debugger write clears one (alp-sdk#2422), so the image was started in an "
        "untrusted state. Run `tan reset`, then retry"
    )


def load_problem(transcript: str, image: RamImage) -> str | None:
    """Every reason not to trust a load session that J-Link itself called successful."""
    problem = takeover_problem(transcript) or check_session(transcript, loadbin=True)
    if problem:
        return problem
    window = _window(transcript, f"mem32 0x{image.base:X}, 0x2") or ""
    if parse_mem32(window, image.base, 2) != (image.initial_sp, image.reset_vector):
        return (
            f"the vector table read back at 0x{image.base:X} is not the image's "
            f"({image.initial_sp:08X} {image.reset_vector:08X}): {window.strip() or 'no output'}"
        )
    if any(reset_fallbacks(transcript).values()):
        return "J-Link reset the target in the load session, which must not reset it"
    return exception_problem(transcript)
