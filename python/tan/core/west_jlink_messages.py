# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says about a `west flash` that starts J-Link by itself (tan-cli#1693)."""
from __future__ import annotations

#: For an Alif Ensemble chip, which has a way to flash with all checks.
REFUSED = (
    "`west flash` would use its `jlink` runner here, which skips the signing and all the checks that an "
    "Alif Ensemble chip needs, so tan started nothing. Build again with `tan build` and a current alp-sdk, "
    "so that the build names the J-Link device of the chip (`jlink_flash_device`), then run `tan flash` "
    "again.")

#: For every other board.
UNCHECKED = (
    "west starts J-Link by itself here, so tan's checks of the probe, the board and the written data do "
    "not apply.")


def unknown_runner(reason: str) -> str:
    return (
        f"tan cannot see which runner `west flash` uses ({reason}). If it starts J-Link, tan's checks of "
        "the probe, the board and the written data do not apply.")


def several(count: int) -> str:
    return f"the build has {count} images, and not each of them has a runners.yaml that names one"


def unproven(log: str) -> str:
    """`west` was stopped by a signal, or tan could not see its end."""
    return (
        "tan cannot tell whether the J-Link that `west flash` started has ended. It may still be writing: "
        f"keep the board and the probe connected and switched on. The output is in {log}")
