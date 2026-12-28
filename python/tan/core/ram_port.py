# SPDX-License-Identifier: Apache-2.0
"""The refusals of `tan flash --ram` without a proven access port of the M55-HE (tan-cli#1753). Pure.

Without one J-Link looks for a core by itself, again in each session, so the halt or the load can reach
another core than the one tan checked. The proven ports are in `tan.core.ram_run.PROVEN_PORTS`."""
from __future__ import annotations

CODE_UNPROVEN = "flash.ram-port-unproven"


def unproven(sku: str, silicon: str, flash_writes_it: bool, ram_only: bool) -> str:
    """The part is known. `flash_writes_it`: `tan flash` has a J-Link flash device for it. `ram_only`:
    the program is linked for the RAM, so `tan flash` refuses it until it is built again."""
    name = f"{sku} ({silicon})" if sku else silicon
    cause = f"tan cannot RAM-run a program on the {name} yet: J-Link could stop or overwrite the other core."
    if not flash_writes_it:
        return f"{cause} `tan flash` cannot write this part yet either. Check for a newer tan and alp-sdk."
    # `tan build --board` gives such a program too, and has no board.yaml.
    step = ("Build the program again for the flash memory (if board.yaml has `diagnostics.link: itcm`, "
            "remove it) and use `tan flash`." if ram_only else
            "Use `tan flash` without --ram with a program built for the flash memory.")
    return f"{cause} {step} This WRITES the flash memory and needs Alif's SETOOLS."


def no_module(board_build: bool) -> str:
    """The manifest has no SKU. `board_build`: it comes from `tan build --board`."""
    step = ("Build again with `tan build --board` and the board target that alp-sdk has for the module."
            if board_build else "Set `som.sku` in board.yaml and build again.")
    return f"tan cannot tell which module this program is for, so it does not RAM-run it. {step}"


def unknown_part(sku: str, metadata: str, too_old: str | None) -> str:
    """No part for `sku`. `too_old`: alp-sdk's file for it is too old; names the file and the next step."""
    cause = f"tan cannot tell which part the {sku} has, so it does not RAM-run the program:"
    if too_old:
        return f"{cause} {too_old}."
    return (f"{cause} {metadata} does not say it. Give an alp-sdk that knows this module with "
            "--sdk-root <path>, or correct `som.sku` in board.yaml and build again.")
