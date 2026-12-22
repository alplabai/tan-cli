# SPDX-License-Identifier: Apache-2.0
"""The board check in front of a `tan flash --ram` load: which SW-DP ID the board must
show (tan-cli#1693) and how a refusal is worded (tan-cli#1640). Pure.

What is repeated after a failure is the J-Link module's decision (`tan.core.jlink_session`):
the check reads the SW-DP ID without `connect`, so it may be repeated after any crash; the
core check, the load and the console read send `connect` and are repeated only after a crash
proven to have ended before the target."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from tan.core.probe_plan import AEN_DPIDR

#: The silicon of the E1M-AEN family, the only one `--ram` loads.
_AEN_SILICON = "alif:ensemble:"

#: Set when tan runs through the board-farm J-Link wrapper. The wrapper retries only
#: JLinkExe crashes (SIGSEGV rc 139, SIGABRT rc 134) of an invocation it classes
#: read-only, up to 3 times, and exits 7 when all of them crashed. It classes any script
#: holding `device` or `connect` as a write, and those it never retries.
WRAPPER_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE")


def wrapper_in_use(env: Mapping[str, str]) -> bool:
    """Whether the board-farm wrapper sits between tan and JLinkExe (reported as
    `jlink.wrapperInUse`). It changes no retry decision of tan's."""
    return any(env.get(key) for key in WRAPPER_ENV)


def expected_dpidr(manifest: str | None, silicon: str | None) -> tuple[str | None, str]:
    """`(SW-DP ID, where it comes from)`: the manifest's `expect_dpidr`, else the known one
    of the E1M-AEN family. `(None, "measured")` for a part tan does not know: then the ID is
    read first and the load must show the same one."""
    if manifest:
        return manifest, "manifest"
    if silicon and silicon.lower().startswith(_AEN_SILICON):
        return f"0x{AEN_DPIDR:08X}", "family"
    return None, "measured"


@dataclass(frozen=True)
class PreflightWording:
    """The parts of a DPIDR-preflight refusal that depend on what tan was about to do
    and how the probe was chosen. `flow_d_wording` gives Flow D's wording unchanged."""

    #: Put in front of every refusal (the method name and a colon, or nothing).
    prefix: str
    #: What tan refused to do: "refusing to <verb> without confirming ...".
    verb: str
    #: The same, ready for "refusing to <onto> an unidentified board".
    onto: str
    #: The remedy when no SW-DP ID was read.
    selection: str
    #: The remedy when the board answered with another SW-DP ID.
    wrong_board: str


_FLOW_D_SELECTION = (
    "Check the probe selection (flash_args.jlink_serial) and the wiring. If jlink_serial is "
    "unset the script selects NO probe, which on a host carrying more than "
    "one J-Link cannot connect at all (tan-cli#353)."
)
_FLOW_D_WRONG_BOARD = (
    "Check the wiring and "
    "which board is physically attached -- do NOT treat pinning "
    "flash_args.jlink_serial alone as the fix: some OEM J-Link probes share a "
    "CLONED serial across more than one physical unit, so jlink_serial cannot "
    "disambiguate them even when set. The SW-DP ID is the real per-silicon "
    "discriminator -- this preflight already checks it via "
    "flash_args.expect_dpidr; if more than one board is reachable, confirm "
    "which one answered by its own reported ID, not by serial alone."
)


def flow_d_wording(method: str, *, writes_mram: bool) -> PreflightWording:
    """The wording every MRAM-writing caller has always had (byte for byte)."""
    verb = "write MRAM" if writes_mram else "write"
    return PreflightWording(f"{method}: ", verb, f"{verb} to", _FLOW_D_SELECTION, _FLOW_D_WRONG_BOARD)


def ram_run_wording(
    *, probe_usb_path: str | None, probe_serial: str | None, manifest_serial: str | None
) -> PreflightWording:
    """`tan flash --ram`: tan was about to load the image into the core's RAM (nothing
    goes to MRAM), and the remedy names the selector actually in use -- the CLI's
    `--probe-usb-path` or `--probe-serial` first, then the manifest's `jlink_serial`."""
    if probe_usb_path:
        probe = f"the J-Link on USB port {probe_usb_path} (--probe-usb-path)"
    elif probe_serial:
        probe = f"the J-Link with serial {probe_serial} (--probe-serial)"
    elif manifest_serial:
        probe = f"the J-Link with serial {manifest_serial} (flash_args.jlink_serial)"
    else:
        return PreflightWording("", _RAM_VERB, _RAM_ONTO, _NO_PROBE_SELECTION, _NO_PROBE_WRONG_BOARD)
    selection = f"Check that {probe} is the one wired to this board, and the SWD wiring."
    if probe_usb_path:
        why = "check which board that probe is wired to, and the wiring"
    else:
        why = (
            "some J-Link clones share one serial, so it cannot tell two probes apart -- select "
            "the probe with --probe-usb-path, and check the wiring"
        )
    wrong_board = (
        f"{probe[0].upper()}{probe[1:]} reached a board, but not one with the expected ID: "
        f"{why}. The SW-DP ID is the per-silicon check (flash_args.expect_dpidr)."
    )
    return PreflightWording("", _RAM_VERB, _RAM_ONTO, selection, wrong_board)


_RAM_VERB = "load the image into RAM"
_RAM_ONTO = "load the image into the RAM of"
_NO_PROBE_SELECTION = (
    "No probe was selected (no --probe-usb-path, --probe-serial or "
    "flash_args.jlink_serial), so tan used the only J-Link it found. Check that it is the one "
    "wired to this board, and the SWD wiring."
)
_NO_PROBE_WRONG_BOARD = (
    "No probe was selected, so tan used the only J-Link it found, and that one reached a board "
    "without the expected ID: check which board it is wired to, or select another probe with "
    "--probe-usb-path or --probe-serial."
)
