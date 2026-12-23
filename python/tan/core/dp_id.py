# SPDX-License-Identifier: Apache-2.0
"""Pure SW-DP ID banner parsing for the read-only DPIDR preflight (tan-cli#520
generalised this from Flow D-only; tan-cli#795 split it out of `tan.core.
flash_plan` on its own, since these functions are pure string/bool logic that
nothing in `flash_plan.py` itself calls -- only `tan.commands.flash_cmd.
_flow_d_preflight`, the one caller that spawns `JLinkExe` and reads its
banner, does. `flash_plan.py` keeps `_validate_expect_dpidr_width` (it raises
`FlashPlanError`, defined there); this module has no IO and raises nothing.

Extracted verbatim (names unchanged, including the leading underscore --
matches this codebase's existing cross-module convention for a name that is
implementation-private to the *feature*, not to the *file*, e.g. `flash_plan.
_DEV_ROOT` imported straight into `flash_cmd.py`), no behaviour change -- see
tan-cli#312/#369/#373/#795 in the docstrings below for the history of each
refusal shape this parsing feeds.
"""
from __future__ import annotations

import re


def _dp_id_matches(expected: str, banner: str) -> bool:
    """Whether the banner's reported SW-DP ID equals `expected`, compared as
    PARSED 32-bit values (tan-cli#795) rather than the prior unanchored
    substring match (`_hex_in`, since removed): that match accepted any
    truncation of `expected` that happened to appear in the banner --
    `0x2477` matched `Found SW-DP with ID 0x0BE12477`, and `0x477` (ARM's own
    JEP106 designer field, shared by every ARM SW-DP) matched every ARM
    board's banner. The caller already refuses a short `expected` via
    `flash_plan.validate_flow_d_preflight_args`'s own width check
    (`flash_plan._validate_expect_dpidr_width`, run at plan time, before this
    ever executes -- see `tan.commands.flash_cmd._flow_d_preflight`);
    `_dp_id_value` extracts the banner's own reported ID the same way the
    mismatch-reporting branch below already does."""
    actual = _dp_id_value(banner)
    if actual is None:
        return False
    return int(actual, 16) == int(expected, 16)


#: SEGGER's own wording for a successful SWD connect that read AN id, whatever
#: it turned out to be -- "Found SW-DP with ID 0x........" / "DPIDR: 0x........".
#: Matched loosely on purpose: what this distinguishes is "a real board
#: answered with a different identity" from "nothing answered", not the exact
#: firmware/DLL version's phrasing. The hex value is its own capture group
#: (tan-cli#512) so `_dp_id_value` can report what was ACTUALLY read.
_DP_ID_RE = re.compile(r"(?:with\s+ID|DPIDR)\s*:?\s*(0x[0-9A-Fa-f]+)", re.IGNORECASE)

#: SEGGER's own wording for a PROBE that refuses the connection: "Cannot connect to the
#: probe/programmer." (measured on the rc3 bench run while the probe was still re-enumerating,
#: tan-cli#312) or "Cannot connect to J-Link." (a refused `jlink_serial`). Deliberately NOT a
#: bare `FAILED`/`Cannot connect` match: JLinkExe prints "FAILED" in many contexts.
_PROBE_REFUSED_RE = re.compile(
    r"Cannot connect to (?:the probe/programmer|J-Link\b)", re.IGNORECASE)

#: SEGGER's own wording for a board that does not answer: an unplugged SWD ribbon or an
#: unpowered board.
_TARGET_REFUSED_RE = re.compile(r"Cannot connect to target\b", re.IGNORECASE)


def _dp_id_value(banner: str) -> str | None:
    """The actual SW-DP ID text the banner reported, verbatim (whatever hex
    casing/`0x` spelling SEGGER printed), or `None` if `_DP_ID_RE` does not
    match at all."""
    match = _DP_ID_RE.search(banner)
    return match.group(1) if match else None


def _connect_refused_by(banner: str) -> str | None:
    """Who refused the connection, for a banner without an SW-DP ID: `"target"`, `"probe"`, or
    `None` when the banner does not say. The target wins: its remedy is power and cable, and
    advice to wait would never fix an unplugged cable (tan-cli#312)."""
    if _TARGET_REFUSED_RE.search(banner) is not None:
        return "target"
    return "probe" if _PROBE_REFUSED_RE.search(banner) is not None else None
