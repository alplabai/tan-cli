# SPDX-License-Identifier: Apache-2.0
"""The read-only J-Link sessions in front of a `tan flash --ram` load: which failures
are worth a retry (tan-cli#1639) and how a refusal is worded (tan-cli#1640). Pure.

**Read-only sessions retry.** The DPIDR preflight (`connect`, read the SW-DP ID)
and the core check (`connect`, two `mem32` reads) write nothing, so a second attempt
cannot change the board. The load session writes ITCM and is never retried once it
reached the target (a crash while opening the emulator touched nothing). A retry
is bounded (`READ_ONLY_ATTEMPTS`) and only answers a failure that says nothing about
the board: a JLinkExe crash, a probe still re-enumerating, or an exit 0 whose connect
banner names no SW-DP ID. A banner that names ANOTHER SW-DP ID is a different board and
is refused at once, even if JLinkExe then crashed; so is a SEGGER target-level refusal
(`Cannot connect to target.`), the board-farm wrapper's own refusals (96, 7), any other
non-zero exit, and a crashed core check that had already named the HP access port.
Under the board-farm wrapper, preflight crashes after target access are the wrapper's
to retry (`wrapper_in_use`). A crash that touched no target (`tan.core.jlink_crash`)
is tan's to retry in every session kind, under the wrapper too."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Callable, TypeVar

from tan.core.dp_id import _CONNECT_FAILED_TARGET_RE, _connect_failed_outright, _dp_id_reported
from tan.core.jlink_crash import crashed, crashed_before_target
from tan.core.ram_run import ap_verdict, attached_core

#: Attempts of one read-only session, the first included.
READ_ONLY_ATTEMPTS = 3
#: Seconds between two attempts: the bench's failed runs loaded a few seconds later.
RETRY_DELAY_S = 2.0

T = TypeVar("T")

#: The board-farm wrapper's own refusals: 96 is "wrong board (USB path mismatch), stop";
#: 7 is "every one of its own crash retries crashed". Neither is ever retried by tan.
WRAPPER_STOP_CODES = frozenset({7, 96})


def preflight_retryable(text: str, returncode: int, *, wrapped: bool = False) -> bool:
    """A failed DPIDR preflight worth another attempt.

    Never when the banner names ANY SW-DP ID: a refused preflight already ruled out the
    expected one, so another board answered (crash or not), and the next attempt must
    not be the one that lets the load through. Never on the wrapper's 96 or 7. Then:

    * a JLinkExe crash that touched no target (`crashed_before_target`: it died while
      opening the emulator), always -- the wrapper refuses to retry a script holding
      `device`/`connect`, so nobody else would;
    * any other JLinkExe crash -- by tan only without the board-farm wrapper (`wrapped`):
      the wrapper retries crashes of a read-only invocation itself (up to 3) and exits 7
      when every attempt crashed, so tan does not multiply them;
    * the probe still re-enumerating (`Cannot connect to the probe/programmer.`), with
      no target-level refusal, whatever the exit status;
    * an exit 0 whose banner names no SW-DP ID and carries no target-level refusal
      (empty or unrecognised) -- the wrapper does not retry this one, so tan does.

    Every other non-zero exit stands."""
    if _dp_id_reported(text) or returncode in WRAPPER_STOP_CODES:
        return False
    if crashed(returncode):
        return not wrapped or crashed_before_target(text, returncode)
    if _connect_failed_outright(text):
        return True
    return returncode == 0 and _CONNECT_FAILED_TARGET_RE.search(text) is None


def core_check_retryable(text: str, returncode: int) -> bool:
    """A failed core check worth another attempt: only a JLinkExe crash, and not when
    what it printed before crashing already names the HP access port. Any verdict the
    session did reach (HP, a contradiction, an unplaceable AP) stands."""
    if not crashed(returncode):
        return False
    return ap_verdict(attached_core(text)) != "hp"


#: Set when tan runs through the board-farm J-Link wrapper. The wrapper retries only
#: JLinkExe crashes (SIGSEGV rc 139, SIGABRT rc 134) of an invocation it classes
#: read-only, up to 3 times, and exits 7 when all of them crashed. It classes the DPIDR
#: preflight read-only, and the core check (its `exec` lines) not, so it never retries
#: the core check.
WRAPPER_ENV = ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE")


def wrapper_in_use(env: Mapping[str, str]) -> bool:
    """Whether the board-farm wrapper sits between tan and JLinkExe. Under it tan leaves
    preflight crashes after target access to the wrapper (`preflight_retryable(
    wrapped=True)`); everything else, the core check and pre-target crashes included,
    keeps tan's own retries."""
    return any(env.get(key) for key in WRAPPER_ENV)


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
