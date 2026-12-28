# SPDX-License-Identifier: Apache-2.0
"""The refusals of `tan flash --ram` without a proven access port of the M55-HE (tan-cli#1753). Pure.

Without one J-Link looks for a core by itself, again in each session, so the halt or the load can reach
another core than the one tan checked. The proven ports are in `tan.core.ram_run.PROVEN_PORTS`."""
from __future__ import annotations

CODE_UNPROVEN = "flash.ram-port-unproven"


def unproven(sku: str, silicon: str, flash_writes_it: bool) -> str:
    """The part is known. `flash_writes_it`: `tan flash` has a J-Link flash device for it."""
    name = f"{sku} ({silicon})" if sku else silicon
    cause = (f"tan has no proven connection to the M55-HE of the {name} yet, so --ram could stop or "
             "overwrite the other core.")
    if flash_writes_it:
        return (f"{cause} Use `tan flash` without --ram: it WRITES the program to the flash memory of "
                "the board, which --ram does not, and it needs a program that is built for that memory "
                "and Alif's SETOOLS.")
    return (f"{cause} `tan flash` without --ram cannot write this part yet either, because alp-sdk names "
            "no J-Link flash device for it, so look for a newer tan and alp-sdk.")


def unknown_part(sku: str, metadata: str | None, notes: list[str]) -> str:
    """tan cannot tell the part. `notes`: why the metadata of `sku` could not be used."""
    if not sku:
        return ("tan cannot tell which module this program is for, because the build names none, so it "
                "has no proven connection to the M55-HE. Build again with the module as `som.sku` in "
                "board.yaml, or with `tan build --board` and the board target that alp-sdk has for the "
                "module.")
    said = f" ({'; '.join(notes)})" if notes else ""
    return (f"tan cannot tell which part the {sku} has, because {metadata or 'alp-sdk'} does not say "
            f"it{said}, so it has no proven connection to the M55-HE. Give an alp-sdk that knows this "
            "module with --sdk-root <path>, or correct `som.sku` in board.yaml and build again.")
