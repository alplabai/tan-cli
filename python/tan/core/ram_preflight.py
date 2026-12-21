# SPDX-License-Identifier: Apache-2.0
"""The read-only J-Link sessions in front of a `tan flash --ram` load: which failures
are worth a retry (tan-cli#1639) and how a refusal is worded (tan-cli#1640). Pure.

**Only read-only sessions retry.** The DPIDR preflight (`connect`, read the SW-DP ID)
and the core check (`connect`, two `mem32` reads) write nothing, so a second attempt
cannot change the board. The load session writes ITCM and is never retried. A retry
is bounded (`READ_ONLY_ATTEMPTS`) and only answers a failure that says nothing about
the board: a JLinkExe crash, or an exit 0 whose connect banner names no SW-DP ID. A
banner that names ANOTHER SW-DP ID is a different board and is refused at once, even
if JLinkExe then crashed; so is a SEGGER target-level refusal (`Cannot connect to
target.`), any other non-zero exit (a wrapper's refusal), and a crashed core check
that had already named the HP access port. Under the board-farm wrapper tan does not
add preflight retries of its own (`preflight_attempts`)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable, TypeVar

from tan.core.dp_id import _CONNECT_FAILED_TARGET_RE, _dp_id_reported
from tan.core.ram_run import ap_verdict, attached_core

#: Attempts of one read-only session, the first included.
READ_ONLY_ATTEMPTS = 3
#: Seconds between two attempts: the bench's failed runs loaded a few seconds later.
RETRY_DELAY_S = 2.0

T = TypeVar("T")


def crashed(returncode: int) -> bool:
    """Whether the exit status is a signal death: `128 + N` from a shell or a wrapper
    (rc=139 is SIGSEGV), or `-N` from `subprocess`. -1 is tan's own "never ran"."""
    return 129 <= returncode <= 159 or -31 <= returncode <= -2


def preflight_retryable(text: str, returncode: int) -> bool:
    """A failed DPIDR preflight worth another attempt. Never when the banner names ANY
    SW-DP ID: a refused preflight already ruled out the expected one, so another board
    answered (crash or not), and the next attempt must not be the one that lets the load
    through. Otherwise a JLinkExe crash, or an exit 0 whose banner carries no
    target-level refusal (empty or unrecognised). Every other non-zero exit stands --
    a wrapper's own refusal included (the board-farm shim's rc 96 is "wrong board,
    stop")."""
    if _dp_id_reported(text):
        return False
    if crashed(returncode):
        return True
    return returncode == 0 and _CONNECT_FAILED_TARGET_RE.search(text) is None


def core_check_retryable(text: str, returncode: int) -> bool:
    """A failed core check worth another attempt: only a JLinkExe crash, and not when
    what it printed before crashing already names the HP access port. Any verdict the
    session did reach (HP, a contradiction, an unplaceable AP) stands."""
    if not crashed(returncode):
        return False
    return ap_verdict(attached_core(text)) != "hp"


#: Set by the board-farm J-Link wrapper's callers; the wrapper retries the read-only
#: preflight itself (and refuses to retry the core check, whose `exec` lines it counts
#: as writes).
WRAPPER_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE")


def preflight_attempts(env: Mapping[str, str]) -> int:
    """How many times tan runs the DPIDR preflight: once under the board-farm wrapper
    (it owns those retries, so they are not multiplied), else `READ_ONLY_ATTEMPTS`. The
    core check keeps tan's own retries either way."""
    return 1 if any(env.get(key) for key in WRAPPER_ENV) else READ_ONLY_ATTEMPTS


def retry_read_only(
    attempt: Callable[[int], T],
    retryable: Callable[[T], bool],
    *,
    sleep: Callable[[float], object],
    limit: int = READ_ONLY_ATTEMPTS,
    delay_s: float = RETRY_DELAY_S,
) -> list[T]:
    """Run `attempt(n)` (n from 1) until a result is not `retryable` or `limit` attempts
    ran; every result is returned in order, so the caller can keep each transcript."""
    results: list[T] = []
    for n in range(1, max(limit, 1) + 1):
        result = attempt(n)
        results.append(result)
        if n >= limit or not retryable(result):
            break
        sleep(delay_s)
    return results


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
    "flash_args.jlink_serial), so J-Link picked one itself; on a host with more than "
    "one J-Link it cannot connect at all (tan-cli#353). Select the probe with "
    "--probe-usb-path or --probe-serial, and check the SWD wiring."
)
_NO_PROBE_WRONG_BOARD = (
    "J-Link picked a probe itself (none was selected) and reached a board without the "
    "expected ID: select the probe with --probe-usb-path or --probe-serial, and check "
    "the wiring."
)
