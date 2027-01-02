# SPDX-License-Identifier: Apache-2.0
"""The core of `tan probe regs` and of `tan probe dump --halt` without `--core` (tan-cli#1693). Pure.

Both halt the core, so tan takes one only when the build has one answer, and always says which. Without
a build tan does not know the board either, so it takes none. Every check in front of the halt stays: the
chip ID, and that J-Link is attached to this core."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from tan.core.flash_plan import Manifest, parse_system_manifest
from tan.core.one_slice import STOCK_PROGRAM
from tan.core.probe_plan import CORES

_CHOOSE = "Choose the core with --core m55_he or --core m55_hp."


@dataclass(frozen=True)
class Taken:
    """`line` tells the user which core tan takes; `refusal` is why it takes none."""

    core: str | None = None
    line: str | None = None
    refusal: str | None = None


def _take(core: str, why: str) -> Taken:
    return Taken(core, f"--core was not given, so tan takes {core}, {why}.")


def take(
    built: bool, read_manifest: Callable[[], str], command: str = "tan probe regs"
) -> Taken:
    """`built`: there is a system manifest."""
    if not built:
        return Taken(refusal=(
            f"`{command}` halts a core, and without a build tan does not know which one. Give the "
            "build folder with --build-root, or choose --core m55_he (--core m55_hp needs the build)."))
    try:
        manifest = parse_system_manifest(read_manifest())
    except Exception:  # noqa: BLE001 -- `probe.manifest-unusable` tells why
        return Taken(refusal=f"tan cannot read the cores in the system manifest of the build. {_CHOOSE}")
    return _of_the_build(manifest, command)


def _of_the_build(manifest: Manifest, command: str) -> Taken:
    """The only M55 core that the build has a program for. alp-sdk's stock program does not count beside
    another one."""
    rows = [s for s in manifest.slices if (s.core_id or "").lower() in CORES and s.os != "off"]
    named = [s for s in rows if s.app != STOCK_PROGRAM]  # without a name it can be the user's
    if len(rows) == 1:
        return _take(rows[0].core_id.lower(), "the only M55 core in this build")
    if len(named) == 1:
        return _take(named[0].core_id.lower(), "the only M55 core with a program of yours")
    if rows:
        return Taken(refusal=(
            f"`{command}` halts one core, and this build has programs for several: "
            f"{', '.join(s.core_id for s in rows)}. {_CHOOSE}"))
    there = ", ".join(s.core_id for s in manifest.slices if s.core_id and s.os != "off") or "none"
    return Taken(refusal=f"This build has no program for an M55 core (it has: {there}). {_CHOOSE}")
