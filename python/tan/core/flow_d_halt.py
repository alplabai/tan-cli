# SPDX-License-Identifier: Apache-2.0
"""The halt before a Flow D write (tan-cli#1712). Pure.

`loadbin` resets the target by default; the Secure Enclave then starts the old program from
the MRAM that is being written (alp-sdk `scripts/bench/aen/flash-jlink-mramxip.sh`). Flow D
therefore halts the core itself and sends every `loadbin` with `noreset`.

Whether the core halted is read from DHCSR.S_HALT, not from J-Link's words: J-Link's exit
status does not show a failed halt, even with `-ExitOnError 1` (measured for the final reset,
tan-cli#522, DLL V9.50). For the same reason J-Link may go on to `loadbin` after a failed `h`.
What was written is then unknown."""
from __future__ import annotations

import re
from typing import Any

#: Sent after `connect` and before the first `loadbin`. `SetSkipProgOnCRCMatch = 0`: J-Link
#: must not skip a sector because a debug read says that it already matches.
PRE_WRITE_LINES = ("exec SetSkipProgOnCRCMatch = 0", "h", "mem32 0xE000EDF0, 0x1")

_S_HALT = 1 << 17
_DHCSR = re.compile(r"\bE000EDF0\s*=\s*([0-9A-Fa-f]{8})\b")
#: Any sign that a `loadbin` was sent.
_WRITE_STARTED = re.compile(r"J-Link>\s*loadbin\b|'loadbin':|Downloading file", re.I)
_HALT_ECHO = re.compile(r"^J-Link>h\s*$", re.M)
_COMPLETED = "Script processing completed."
_HALT_TROUBLE = re.compile(r"could not be halted|failed to halt|not halted|could not find core", re.I)

_NOTHING = (
    "Nothing was written: the session ended before the first `loadbin`, so MRAM still holds its "
    "previous contents. A sleeping application can close debug access: run `tan reset` or "
    "power-cycle the board, then run `tan flash` again as soon as it starts"
)
_UNKNOWN = (
    "It is unknown whether anything was written: J-Link's output does not prove that the session "
    "ended before the first `loadbin`. Run `tan flash` again before you power-cycle the board; a "
    "partly written boot package may not boot. If the core still does not halt, run `tan reset` "
    "first"
)


def judge(stdout: str, stderr: str, success: bool) -> tuple[dict[str, Any], str | None]:
    """`(facts, message)` for a write session. `facts` is the envelope's
    `jlink.haltBeforeWrite`; `message` is `None` when the core was halted, or when the session
    failed before it reached the halt (its own error explains it)."""
    started = _WRITE_STARTED.search(stdout)
    before = stdout[: started.start()] if started else stdout
    samples = _DHCSR.findall(before)
    value = int(samples[-1], 16) if samples else None
    halted = value is not None and bool(value & _S_HALT)
    facts: dict[str, Any] = {
        "halted": halted, "dhcsr": None if value is None else f"0x{value:08X}",
    }
    if halted or not (success or started or _HALT_ECHO.search(stdout)):
        return facts, None
    nothing = (
        started is None and not _WRITE_STARTED.search(stderr) and not success
        and _HALT_ECHO.search(stdout) is not None and _COMPLETED in stdout
    )
    facts["written"] = "nothing" if nothing else "unknown"
    why = "its DHCSR could not be read" if value is None else (
        f"DHCSR reads {facts['dhcsr']}, S_HALT (bit 17) is clear")
    said = next((ln.strip() for ln in before.splitlines() if _HALT_TROUBLE.search(ln)), None)
    return facts, (
        f"the core was not proven halted before the write ({why}"
        + (f"; J-Link: {said}" if said else "") + f"). {_NOTHING if nothing else _UNKNOWN}"
    )
