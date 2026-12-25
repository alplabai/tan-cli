# SPDX-License-Identifier: Apache-2.0
"""Which M55 of an Ensemble is halted, by the size of its DTCM (tan-cli#1756). Pure.

The access port, the CPUID and J-Link's banner do not prove it on every part. DTCMCR holds the size
of the core's own DTCM, and the two cores have different ones. The register is inside the core, so
the read uses no system bus and stays out of 0x50000000 to 0x5FFFFFFF (tan-cli#1749).

Only the size of the OTHER core says something against a run. A word that cannot be read, or another
size, proves nothing, and tan goes on by its other checks: the register was read on the E8 only."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from tan.core.jlink_crash import last_attempt_crashed
from tan.core.jlink_output import last_read_failed, mem32_reads

DTCMCR = 0xE001E014
#: The last read of a halt session: `-ExitOnError 1` can end the script there.
READ_LINE = f"mem32 0x{DTCMCR:08X}, 0x1"
CORES = ("m55_he", "m55_hp")
NAMES = {"m55_he": "M55-HE", "m55_hp": "M55-HP"}
#: `state` of `proof`
PROVEN, OTHER_CORE, NOT_PROVEN = "proven", "other-core", "not-proven"


def size_kb(word: int) -> int | None:
    """SZ, bits 6:3 (Arm Cortex-M55 TRM): 3 is 4 KB, and each step doubles it. Bit 0 is the enable
    bit, which software can change."""
    size = word >> 3 & 0xF
    return 1 << (size - 1) if size >= 3 else None


def sizes(banks_kib: Iterable[tuple[str, float]]) -> dict[str, float]:
    """The DTCM of each core from a SoC variant's `sram_banks_kb`."""
    found: dict[str, float] = {}
    for name, kib in banks_kib:
        for core in CORES:
            if core.upper() in name.upper() and "DTCM" in name.upper():
                found.setdefault(core, kib)
    return found


def of_device(device: str | None) -> str | None:
    """The core in the name of a J-Link flash device, for example `AE722F80F55D5_HE`."""
    end = re.search(r"_(HE|HP)$", device or "")
    return f"m55_{end[1].lower()}" if end else None


def proof(transcript: str, expected: str | None, dtcm: Mapping[str, float]) -> dict[str, Any]:
    """`coreProof` in the JSON output. `transcript`: of a session that proved the halt, or empty.
    `dtcm`: `sizes`. When a wrapper started J-Link more than once, every start must say the same."""
    words = {values[0] for base, values in mem32_reads(transcript) if base == DTCMCR}
    word = words.pop() if len(words) == 1 else None
    size = None if word is None else size_kb(word)
    fits = [core for core, kib in dtcm.items() if kib == size]
    core = fits[0] if len(fits) == 1 else None
    known = core is not None and expected in dtcm
    return {
        "state": NOT_PROVEN if not known else PROVEN if core == expected else OTHER_CORE,
        "core": core, "expectedCore": expected,
        "dtcmcr": None if word is None else f"0x{word:08X}", "dtcmKb": size}


def other_core(found: Mapping[str, Any], dtcm: Mapping[str, float]) -> str | None:
    """What is wrong when the size is that of the other core, else `None`."""
    if found["state"] != OTHER_CORE:
        return None
    core, wanted = found["core"], found["expectedCore"]
    return (f"the halted core is the {NAMES[core]} and not the {NAMES[wanted]} (its DTCM has "
            f"{found['dtcmKb']} KB, and that of the {NAMES[wanted]} has {dtcm[wanted]:g} KB)")


def other_core_warning(found: Mapping[str, Any] | None, written: str | None = None) -> str | None:
    """For an MRAM write that went on. `found`: `coreProof` of its halt check. `written`: that of
    `jlink.haltBeforeWrite`; nothing to warn about when it is `nothing`."""
    if not found or found["state"] != OTHER_CORE or written == "nothing":
        return None
    core, wanted = NAMES[found["core"]], NAMES[found["expectedCore"]]
    return (
        f"In the halt check before the write, J-Link halted the {core} and not the {wanted}, which the "
        f"flash device names (the halted core has {found['dtcmKb']} KB of DTCM), so a program on the "
        f"{wanted} may run while J-Link writes. Check that `som.sku` in board.yaml is the connected "
        "module; if it is not, correct it, then build and flash again.")


def only_this_failed(out: Any) -> bool:
    """`out` (stdout, stderr, returncode, started, timed_out): J-Link ended at `READ_LINE`, the last read
    of the script, and nothing shows another failure (`last_read_failed`). Every other bad end counts.
    128 and more, and below 0, is a signal or a Windows status. The caller must have its other proofs."""
    return (out.started and not out.timed_out and 0 < out.returncode < 128
            and not last_attempt_crashed(out.returncode)
            and last_read_failed(out.stdout, out.stderr, READ_LINE, DTCMCR))
