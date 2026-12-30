# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says about a `west flash` that starts J-Link by itself (tan-cli#1693)."""
from __future__ import annotations

import re

from tan.core.jlink_words import Rerun, Words

#: For a chip that tan can flash itself, with all checks.
REFUSED = (
    "`west flash` would use its `jlink` runner here, which skips the signing and all the checks that tan "
    "does for this chip, so tan started nothing. Remove `runner: jlink` if you set it in `flash_args`, "
    "build again with `tan build` and a current alp-sdk, and run `tan flash` again with Alif's SETOOLS on "
    "this PC.")

#: For every other board.
UNCHECKED = (
    "west starts J-Link by itself here, so tan's checks of the probe, the board and the written data do "
    "not apply.")
#: Added to it for an Alif Ensemble chip.
CHIP_UNREAD = (
    " tan could not read the data of this chip in the SDK metadata, so it cannot tell whether it could write "
    "the chip itself, with all checks.")
#: Zephyr's `rebuild` says this and ends `west`, before any runner starts. Ninja's own "build stopped" is no
#: proof of that: a runner could use Ninja too.
_BUILD_FAILED = re.compile(r"\bre-build in .* failed")


def build_failed(output: str) -> bool:
    """`west` never came to its flash step, so no J-Link was started."""
    return _BUILD_FAILED.search(output) is not None


def unknown_runner(reason: str) -> str:
    return (
        f"tan cannot see which runner `west flash` uses ({reason}). If it starts J-Link, tan's checks of "
        "the probe, the board and the written data do not apply, and tan does not keep other commands away "
        "from the probe. So do not start another tan command with this probe until `west` has ended.")


def several(count: int) -> str:
    return f"the build has {count} images, and not each of them has a runners.yaml that names one"


_ONLY_ONE = " When no other program uses a probe, connect only the one of this board and run the command again."


def nobody_chose(found: str, by_option: bool) -> Words:
    """Before the start. `found`: the probes. `by_option`: `--probe-serial` can name one of them here."""
    return Words(
        f"Several J-Link probes are connected, and nothing tells `west flash` which one to use: {found}.",
        Rerun(" Choose the one of this board with `tan flash --probe-serial <serial number>`." if by_option
              else _ONLY_ONE))


def same_serial(serial: str, found: str) -> Words:
    return Words(
        f"Several J-Link probes have the serial number {serial}, and J-Link chooses by this number only: "
        f"{found}.", Rerun(_ONLY_ONE))


def unproven(log: str) -> str:
    """`west` was stopped by a signal, or tan could not see its end."""
    return (
        "tan cannot tell whether the J-Link that `west flash` started has ended. It may still be writing: "
        f"keep the board and the probe connected and switched on. The output is in {log}")


def cannot_ask(probes: int | None, build_dir: str) -> str:
    """After a failure. `probes`: how many tan sees on USB, `None` when it cannot see them."""
    which = "If more than one J-Link probe is connected" if probes is None else (
        f"{probes} J-Link probes are connected")
    link = ", J-Link" if probes is None else ". J-Link"
    return (
        f"{which}{link} may have to ask which one to use, and it cannot ask here, because tan gives "
        "`west flash` no input. When no other program uses a probe, connect only the one of this board and "
        "run the same command again, or choose it yourself: "
        f"west flash --build-dir \"{build_dir}\" --runner jlink --dev-id <serial number>")
