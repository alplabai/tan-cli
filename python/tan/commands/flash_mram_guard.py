# SPDX-License-Identifier: Apache-2.0
"""The IO half of Flow D's link-address guard (tan-cli#1371).

`tan.core.mram_link` decides; this finds the artefact's ELF and parses
`slot0_load_address`, the floor the image's load addresses are held to.

**Scope, deliberately narrow.** The guard runs only for the Flow D shapes tan itself
controls: the mramxip `loadbin` at `slot0_load_address` and the SETOOLS auto-sign
(`mramAddress`). It does NOT run for an operator-supplied ATOC with no
`slot0_load_address` (that ATOC may carry a legitimate ITCM load entry), and it does
NOT run for Flow A (`zephyr_west_flash` on the `alif_flash` runner): alp-sdk's
`alif_flash.py` already refuses an unrecognised reset vector and supports images linked
at the ITCM global alias (0x58xxxxxx / 0x50xxxxxx) with an ATOC `loadAddress`, so an ELF
below `soc_flash_base` is not generally unbootable there. `west flash` generally and
`baremetal_cmake_flash` are likewise unchecked."""
from __future__ import annotations

import os
from typing import Any

from tan.core.flash_plan import FLOW_D_METHOD, FlashPlanError, fa_str_checked, resolve_slot0_binary
from tan.core.mram_link import HEAD_BYTES, mram_link_refusal

#: Ceiling on the bytes read: a Zephyr ELF with debug info is tens of MiB, never this.
MAX_ELF_BYTES = 512 * 1024 * 1024
_ELF_MAGIC = b"\x7fELF"


#: How much older than the `.bin` its same-stem `.elf` may be before it is distrusted. A
#: normal build links the ELF and then `objcopy`s the `.bin` from it, seconds apart; an ELF
#: from an earlier build beside a swapped-in `.bin` is minutes or more older.
STALE_ELF_SECONDS = 60.0


#: Filesystem timestamp slack (FAT keeps 2 s) when asking whether the `.bin` that will be
#: written is OLDER than its ELF. `objcopy` runs after the link, so a genuine pair never
#: has the `.bin` older; a leftover from an earlier build is minutes or more.
BIN_OLDER_SLACK_SECONDS = 2.0


def written_bin_older_than_elf(artefact_path: str) -> tuple[str, str] | None:
    """`(bin, elf)` when the `.bin` Flow D will `loadbin` to slot0 is older than the ELF it
    must have been made from, else `None` (also when there is no same-stem pair to compare).

    The written `.bin` is `resolve_slot0_binary`'s answer -- the artefact itself, or the
    sibling `.bin` of an ELF artefact -- so this holds whichever of the two the manifest
    names. The ELF's link address (checked separately) only vouches for a `.bin` made from
    THAT link; an ITCM-linked `.bin` left beside a fresh MRAM-linked ELF has an older
    mtime, which is the only evidence of the mismatch on disk (tan-cli#1485)."""
    written = resolve_slot0_binary(artefact_path, os.path.isfile)
    if written is None:
        return None
    elf = artefact_path if written != artefact_path else os.path.splitext(artefact_path)[0] + ".elf"
    try:
        gap = os.path.getmtime(elf) - os.path.getmtime(written)
    except OSError:
        return None
    return (written, elf) if gap > BIN_OLDER_SLACK_SECONDS else None


def written_bin_much_newer_than_elf(artefact_path: str) -> tuple[str, str] | None:
    """`(bin, elf)` when the ELF artefact's sibling `.bin` (what Flow D `loadbin`s) is more
    than [`STALE_ELF_SECONDS`] newer than the ELF, else `None`. The `.bin`-artefact case is
    `find_elf`'s `stale`; this closes the same gap when the manifest names the ELF, which
    the stale refusal itself recommends (tan-cli#1514): the ELF's link address cannot vouch
    for a `.bin` swapped in long after it."""
    written = resolve_slot0_binary(artefact_path, os.path.isfile)
    if written is None or written == artefact_path:
        return None
    try:
        gap = os.path.getmtime(written) - os.path.getmtime(artefact_path)
    except OSError:
        return None
    return (written, artefact_path) if gap > STALE_ELF_SECONDS else None


def find_elf(artefact_path: str) -> tuple[bytes, bool] | None:
    """`(bytes, stale)` of the ELF behind a Flow D artefact: the artefact itself when it
    carries ELF magic, else the same-stem `.elf` beside a raw `.bin`. Read once.

    `stale` is True only for the sibling case, when the `.elf` is more than
    [`STALE_ELF_SECONDS`] older than the `.bin`: its link address cannot vouch for a
    newer binary. Limitation: the pairing is by file stem only. A `.bin` whose `.elf`
    sits elsewhere, or is named differently, is not found -- and a `.bin` with no ELF
    carries no link address, so it is not checked. `None` also for an unreadable or
    oversized file."""
    candidates = [artefact_path]
    stem, ext = os.path.splitext(artefact_path)
    if ext.lower() == ".bin":
        candidates.append(stem + ".elf")
    for path in candidates:
        try:
            if os.path.getsize(path) > MAX_ELF_BYTES:
                continue
            with open(path, "rb") as handle:
                data = handle.read()
            stale = path != artefact_path and (
                os.path.getmtime(artefact_path) - os.path.getmtime(path) > STALE_ELF_SECONDS
            )
        except OSError:
            continue
        if data[:4] == _ELF_MAGIC:
            return data, stale
    return None


def slot0_address(flash_args: Any) -> int | None:
    """`flash_args.slot0_load_address` as an int, or `None` when absent or malformed (a
    malformed value is refused later by `validate_flow_d_shape` with its own message)."""
    try:
        text = fa_str_checked(flash_args, "slot0_load_address", True)
        return None if text is None else int(text, 16)
    except (FlashPlanError, ValueError):
        return None


def mram_link_guard(artefact_path: str, entry_id: str, *, slot0: int) -> str | None:
    """The refusal for a Flow D entry whose ELF is loaded below `slot0` (`slot0_load_address`) or
    belongs at another MRAM address, or whose same-stem ELF is much older than its `.bin`, or whose
    `.bin` is older than its ELF, or whose sibling `.bin` (what `loadbin` writes) is much newer than an
    ELF artefact, else `None`.
    The caller invokes this only for the shapes tan controls (see the module docstring)."""
    prefix = f"{FLOW_D_METHOD}[{entry_id}]: refusing -- "
    older = written_bin_older_than_elf(artefact_path)
    if older is not None:
        return (
            f"{prefix}the .bin that would be written to slot0 ({os.path.basename(older[0])}) is "
            f"older than its ELF ({os.path.basename(older[1])}), so it was not produced from that "
            "link and its load address is unknown. Rebuild so the .bin is regenerated from the ELF."
        )
    newer = written_bin_much_newer_than_elf(artefact_path)
    if newer is not None:
        return (
            f"{prefix}the .bin that would be written to slot0 ({os.path.basename(newer[0])}) is "
            f"much newer than its ELF ({os.path.basename(newer[1])}), so it was not produced from "
            "that link and the ELF's link address cannot vouch for it. Rebuild so the .bin is "
            "regenerated from the ELF."
        )
    found = find_elf(artefact_path)
    if found is None:
        return None
    data, stale = found
    if stale:
        return (
            f"{prefix}the ELF beside the .bin ({os.path.basename(os.path.splitext(artefact_path)[0])}"
            ".elf) is older than the .bin, so its link address cannot vouch for it. Rebuild, "
            "or pass the ELF itself as the artefact."
        )
    message = mram_link_refusal(data, slot0, "slot0_load_address", _written_file(artefact_path))
    return None if message is None else prefix + message


def _written_file(artefact_path: str) -> tuple[int, bytes] | None:
    """`(size, first bytes)` of the `.bin` that is written to slot0. `None` when there is none, or
    it cannot be read: the plan refuses that later with its own message."""
    path = resolve_slot0_binary(artefact_path, os.path.isfile)
    if path is None:
        return None
    try:
        with open(path, "rb") as handle:
            return os.path.getsize(path), handle.read(HEAD_BYTES)
    except OSError:
        return None
