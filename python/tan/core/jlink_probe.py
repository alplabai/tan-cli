# SPDX-License-Identifier: Apache-2.0
"""J-Link probe selection for `tan flash` (tan-cli#1312). Pure decision logic
plus one read-only sysfs enumerator.

WHY THIS EXISTS. J-Link Commander selects an emulator by SERIAL only
(`SelectEmuBySN`). On the Alp Lab bench every probe carries the SAME OEM-cloned
serial, so a serial cannot tell two boards apart, and a Flow D MRAM write
issued with a shared serial lands on whichever probe the J-Link DLL opens
first. What DOES identify a probe on Linux is its USB port path (`3-4.2`, the
sysfs device name), and that path is not something J-Link can be told.

THE DESIGN (the honest one), in three layers:

1. SELECTION (`resolve_probe_selection`, from a sysfs enumeration). A
   `--probe-usb-path` is resolved to the serial sysfs reports for that port. A
   serial (CLI or `flash_args.jlink_serial`) is matched against the visible
   probes by its CANONICAL form (`canon_serial`: `603000869` and
   `000603000869` are the same serial -- YAML turns the unquoted one into an
   int). A serial no visible probe carries is refused; one that several visible
   probes carry is refused unless a USB path names the target.
2. VERIFICATION at spawn time (`verify_emulator_list`). Selection alone cannot
   make J-Link open the right probe when serials collide -- only isolation
   OUTSIDE tan can (a wrapper masking every other probe's `/dev/bus/usb` node
   AND sysfs directory in a private mount namespace). So immediately before
   EACH `JLinkExe` spawn tan runs the same binary read-only (`ShowEmuList`) and
   requires exactly one emulator whose canonical serial matches the selection
   (and that the listing run itself succeeded: rc 0, no timeout). When the
   serial is SHARED, one emulator in the list still proves nothing about WHICH
   port it is -- a wrapper masking the wrong place passes that -- so the
   wrapper must also print `TAN_PROBE_ISOLATED_USB_PATH=<its target port>`
   (`HANDSHAKE_PREFIX`) and tan requires it to equal the selected path; the
   envelope then says `wrapper-attested:<path>`, never "verified". A masking
   wrapper on PATH passes; plain `JLinkExe` with cloned serials refuses.
   `TAN_PROBE_USB_PATH=<resolved path>` is exported in that spawn's environment
   so a wrapper can cross-check its own mask against it.
3. TOCTOU (`tan.commands.jlink_runner._usb_change`). The enumeration is repeated
   before each spawn and the run refuses if the selected probe has left its USB
   port or another probe with the same serial appeared since selection.

Enumeration is strictly read-only (directory listing + reading two sysfs
attributes). It never opens a probe.
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from typing import Any

#: SEGGER's USB vendor id as sysfs spells it.
SEGGER_VENDOR_ID = "1366"

SYSFS_USB_DEVICES = "/sys/bus/usb/devices"

#: A sysfs USB device name for a device on a hub port: `<bus>-<port>[.<port>...]`.
_USB_PATH_RE = re.compile(r"^[0-9]+-[0-9]+(\.[0-9]+)*$")

#: Exported into every `JLinkExe` spawn of a selected probe: the resolved USB
#: path, for a wrapper to cross-check its mask against.
USB_PATH_ENV = "TAN_PROBE_USB_PATH"

ISOLATION_VERIFIED = "verified-single-emulator"

#: A line a wrapper prints (from its actual target port) into `ShowEmuList`
#: output; the only way tan can bind a single listed emulator to a USB path.
HANDSHAKE_PREFIX = "TAN_PROBE_ISOLATED_USB_PATH="
_HANDSHAKE_RE = re.compile(r"^" + HANDSHAKE_PREFIX + r"(\S+)\s*$", re.MULTILINE)

CODE_AMBIGUOUS = "ambiguous"
CODE_NOT_FOUND = "not-found"
CODE_CONFLICT = "selector-conflict"
#: A spawn-time guard failure that is NOT an ambiguity: the check itself could
#: not be completed or found nothing (`flash.probe-verify-failed`).
CODE_VERIFY_FAILED = "verify-failed"

#: One `ShowEmuList` line: `J-Link[0]: Connection: USB, Serial number: 000603000869, ...`.
_EMU_SERIAL_RE = re.compile(r"Serial number:\s*([0-9A-Za-z]+)")


class ProbeEnumerationError(Exception):
    """A device directory that is populated but cannot be read (unreadable
    `idVendor`, or a SEGGER device with no readable `serial`). NOT the same as
    an empty directory, which is what a mount-namespace mask leaves behind."""


@dataclass(frozen=True)
class JLinkProbe:
    """One visible J-Link: its USB port path and the serial sysfs reports."""

    usb_path: str
    serial: str


@dataclass(frozen=True)
class ProbeSelection:
    """The outcome of resolving which probe a run will use.

    `refusal_code` is one of the `CODE_*` suffixes (the issue code is
    `flash.probe-<suffix>`) and is set iff the run must refuse before any write.
    `serial` is what Flow D must put in `SelectEmuBySN` (`None`: pin nothing).
    `candidates` lists every visible probe sharing `serial` when more than one
    does -- the case only spawn-time verification can settle.
    """

    serial: str | None
    usb_path: str | None
    source: str
    visible: int | None
    candidates: tuple[str, ...] = ()
    overrides_manifest_serial: str | None = None
    refusal_code: str | None = None
    #: Only when the USB devices could not be listed: `cannot read ...`.
    refusal: str | None = None
    #: with `CODE_AMBIGUOUS`: the serial number and the USB path of the probe of an earlier J-Link that has
    #: not come back. `serial` and `usb_path` are of the only candidate, which tan does not take
    #: (`jlink_missing`).
    missing: tuple[str, str] | None = None
    #: the folder in which tan cannot note that
    forgets: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source": self.source,
            "serial": self.serial,
            "usbPath": self.usb_path,
            "visibleProbes": self.visible,
        }
        if self.overrides_manifest_serial is not None:
            out["overridesFlashArgsSerial"] = self.overrides_manifest_serial
        if self.candidates:
            out["candidates"] = list(self.candidates)
        return out

    def describe(self) -> str:
        who = self.serial if self.serial is not None else "(none pinned)"
        where = f" at USB path {self.usb_path}" if self.usb_path else ""
        shared = ""
        if len(self.candidates) > 1 and self.usb_path:
            shared = (
                f"; serial shared by {', '.join(self.candidates)} -- a real run needs the "
                "J-Link on PATH to show exactly one emulator with it (masking wrapper)"
            )
        return f"probe selection: serial {who}{where} via {self.source}{shared}"


def canon_serial(text: str) -> str:
    """The comparison form of a J-Link serial: stripped, and when all digits,
    without leading zeros (`000603000869` == `603000869`)."""
    text = text.strip()
    return str(int(text)) if text.isascii() and text.isdigit() else text


def is_valid_usb_path(text: str) -> bool:
    return bool(_USB_PATH_RE.match(text))


def enumerate_jlinks(root: str | None = None) -> list[JLinkProbe] | None:
    """Every SEGGER device visible in sysfs, sorted by path. READ-ONLY.

    `None` means "this host cannot enumerate" (no sysfs USB tree: macOS,
    Windows, a container without sysfs) -- distinct from `[]`, "enumerated and
    found none". Raises `ProbeEnumerationError` for a populated device
    directory it cannot read -- never read as "no probe there"."""
    if root is None and not sys.platform.startswith("linux"):
        return None  # no sysfs USB tree to read: cannot enumerate
    root = root or SYSFS_USB_DEVICES
    try:
        names = sorted(os.listdir(root))
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as err:
        raise ProbeEnumerationError(f"{root}: {err.strerror or err}") from err
    probes: list[JLinkProbe] = []
    for name in names:
        # Interfaces (`3-4.2:1.0`) and root hubs (`usb3`) are not devices on a
        # port; only `<bus>-<port>` names are.
        if ":" in name or not _USB_PATH_RE.match(name):
            continue
        probe = _read_device(os.path.join(root, name), name)
        if probe is not None:
            probes.append(probe)
    return probes


def _read_device(base: str, name: str) -> JLinkProbe | None:
    try:
        populated = bool(os.listdir(base))
    except (FileNotFoundError, NotADirectoryError):
        populated = False  # unplugged between the two listings, or not a device dir
    except OSError as err:
        raise ProbeEnumerationError(f"{name}: {err.strerror or err}") from err
    if not populated:
        return None  # an empty directory is what a namespace mask leaves
    vendor = _read_attr(os.path.join(base, "idVendor"))
    if vendor is None:
        raise ProbeEnumerationError(f"{name}: idVendor is unreadable")
    if vendor != SEGGER_VENDOR_ID:
        return None
    serial = _read_attr(os.path.join(base, "serial"))
    if not serial:
        raise ProbeEnumerationError(f"{name}: a SEGGER device whose serial is unreadable")
    return JLinkProbe(usb_path=name, serial=serial)


def _read_attr(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return None


def urb_count(usb_path: str, root: str | None = None) -> int | None:
    """How many USB transfers the device at `usb_path` has had (`urbnum` in sysfs). Two equal
    numbers mean that nothing used it in between. `None` when the system does not tell."""
    text = _read_attr(os.path.join(root or SYSFS_USB_DEVICES, usb_path, "urbnum"))
    return int(text) if text and text.isascii() and text.isdigit() else None


def probe_set(probes: list[JLinkProbe] | None) -> frozenset[tuple[str, str]] | None:
    """The identity of an enumeration for the TOCTOU comparison."""
    if probes is None:
        return None
    return frozenset((p.usb_path, canon_serial(p.serial)) for p in probes)


def changes_the_choice(
    selection: ProbeSelection, probes: list[JLinkProbe] | None, serial: str, usb_path: str,
) -> bool:
    """Whether the probe `serial` at `usb_path` is not on USB, and `selection` could be another one if it
    were. An empty name is one that tan does not know."""
    if probes is None:
        return selection.refusal is not None  # the list is unreadable, and not just missing on this system
    if (serial or usb_path) and any(
            usb_path in ("", p.usb_path) and serial in ("", canon_serial(p.serial)) for p in probes):
        return False
    if selection.refusal_code not in (None, CODE_NOT_FOUND):
        return False
    if selection.source == "cli-usb-path":
        return selection.refusal_code is not None and usb_path in ("", selection.usb_path)
    # A named serial number can belong to two probes, so one that was found may be the wrong one too.
    return selection.source in ("unpinned", "sole-visible") or (
        serial in ("", canon_serial(selection.serial or "")))


def parse_show_emu_list(text: str) -> list[str]:
    """The serials a `ShowEmuList` output names, in order."""
    return _EMU_SERIAL_RE.findall(text)


def parse_handshakes(text: str) -> list[str]:
    """The distinct `TAN_PROBE_ISOLATED_USB_PATH=` values a listing carries."""
    return sorted(set(_HANDSHAKE_RE.findall(text)))


def verify_listing(
    serial: str | None,
    usb_path: str | None,
    candidates: tuple[str, ...],
    listing: str,
) -> tuple[str | None, str | None]:
    """Spawn-time verification of a `ShowEmuList` listing. Returns `(code, isolation)`:
    `code is None` means proceed and `isolation` is what the envelope reports; else `code`
    is `CODE_AMBIGUOUS` or `CODE_VERIFY_FAILED` (`jlink_choice.list_problem` has the words).

    `serial=None` is the unpinned run on a host that cannot enumerate: exactly
    one emulator in total is required."""
    emus = parse_show_emu_list(listing)
    want = canon_serial(serial) if serial is not None else None
    matching = [e for e in emus if want is None or canon_serial(e) == want]
    if not matching:
        return CODE_VERIFY_FAILED, None
    if len(matching) > 1:  # `SelectEmuBySN` would open whichever comes first
        return CODE_AMBIGUOUS, None
    return _bind_to_path(usb_path, candidates, parse_handshakes(listing))


def _bind_to_path(
    usb_path: str | None, candidates: tuple[str, ...], handshakes: list[str]
) -> tuple[str | None, str | None]:
    if len(handshakes) > 1:
        return CODE_AMBIGUOUS, None
    if handshakes and usb_path is not None and handshakes[0] != usb_path:
        return CODE_AMBIGUOUS, None  # the wrapper shows the wrong place
    if handshakes:
        return None, f"wrapper-attested:{handshakes[0]}"
    if len(candidates) > 1:
        # One emulator proves nothing: a wrapper masking the WRONG place looks identical.
        return CODE_AMBIGUOUS, None
    return None, ISOLATION_VERIFIED


def _paths(probes: list[JLinkProbe]) -> tuple[str, ...]:
    return tuple(p.usb_path for p in probes)


def _refuse(
    code: str,
    *,
    serial: str | None,
    usb_path: str | None,
    source: str,
    visible: int | None,
    candidates: tuple[str, ...] = (),
) -> ProbeSelection:
    """`jlink_choice.selection_words` has the words for the user."""
    return ProbeSelection(
        serial=serial,
        usb_path=usb_path,
        source=source,
        visible=visible,
        candidates=candidates,
        refusal_code=code,
    )


def resolve_probe_selection(
    probes: list[JLinkProbe] | None,
    *,
    cli_serial: str | None,
    cli_usb_path: str | None,
    manifest_serial: str | None,
) -> ProbeSelection:
    """Decide which J-Link a Flow D run will use, or that it must refuse.

    `probes` is `enumerate_jlinks()`'s answer (`None`: cannot enumerate).
    Precedence: `--probe-usb-path`, then `--probe-serial`, then
    `flash_args.jlink_serial`; the CLI selectors override the manifest for this
    run. Pure."""
    if cli_usb_path is not None:
        return _by_usb_path(probes, cli_usb_path, cli_serial, manifest_serial)
    serial = cli_serial if cli_serial is not None else manifest_serial
    if serial is not None:
        return _by_serial(probes, serial, cli_serial, manifest_serial)
    return _unselected(probes)


def _usb_path_refusal(
    probes: list[JLinkProbe] | None, path: str, cli_serial: str | None
) -> ProbeSelection | None:
    visible = None if probes is None else len(probes)
    if probes is None:
        return _refuse(
            CODE_NOT_FOUND, serial=None, usb_path=path, source="cli-usb-path", visible=None)
    hit = next((p for p in probes if p.usb_path == path), None)
    if hit is None:
        return _refuse(
            CODE_NOT_FOUND, serial=None, usb_path=path, source="cli-usb-path",
            visible=visible, candidates=_paths(probes),
        )
    if cli_serial is not None and canon_serial(cli_serial) != canon_serial(hit.serial):
        return _refuse(
            CODE_CONFLICT,
            serial=hit.serial, usb_path=path, source="cli-usb-path", visible=visible,
            candidates=_paths(
                [p for p in probes if canon_serial(p.serial) == canon_serial(hit.serial)]
            ),
        )
    return None


def _by_usb_path(
    probes: list[JLinkProbe] | None,
    path: str,
    cli_serial: str | None,
    manifest_serial: str | None,
) -> ProbeSelection:
    refusal = _usb_path_refusal(probes, path, cli_serial)
    if refusal is not None:
        return refusal
    assert probes is not None  # `_usb_path_refusal` refused the None case
    hit = next(p for p in probes if p.usb_path == path)
    sharing = [p for p in probes if canon_serial(p.serial) == canon_serial(hit.serial)]
    overrides = (
        manifest_serial
        if manifest_serial is not None
        and canon_serial(manifest_serial) != canon_serial(hit.serial)
        else None
    )
    return ProbeSelection(
        serial=hit.serial,
        usb_path=path,
        source="cli-usb-path",
        visible=len(probes),
        candidates=_paths(sharing) if len(sharing) > 1 else (),
        overrides_manifest_serial=overrides,
    )


def _by_serial(
    probes: list[JLinkProbe] | None,
    serial: str,
    cli_serial: str | None,
    manifest_serial: str | None,
) -> ProbeSelection:
    source = "cli-serial" if cli_serial is not None else "flash_args.jlink_serial"
    overrides = (
        manifest_serial
        if cli_serial is not None
        and manifest_serial is not None
        and canon_serial(manifest_serial) != canon_serial(cli_serial)
        else None
    )
    if probes is None:
        # Unverifiable host: the spawn-time ShowEmuList check is the only guard.
        return ProbeSelection(serial, None, source, None, overrides_manifest_serial=overrides)
    matches = [p for p in probes if canon_serial(p.serial) == canon_serial(serial)]
    if not matches:
        return _refuse(
            CODE_NOT_FOUND, serial=serial, usb_path=None, source=source, visible=len(probes),
            candidates=_paths(probes),
        )
    if len(matches) > 1:
        return _refuse(
            CODE_AMBIGUOUS, serial=serial, usb_path=None, source=source, visible=len(probes),
            candidates=_paths(matches),
        )
    return ProbeSelection(
        matches[0].serial, matches[0].usb_path, source, len(probes),
        overrides_manifest_serial=overrides,
    )


def _unselected(probes: list[JLinkProbe] | None) -> ProbeSelection:
    if probes is None or not probes:
        return ProbeSelection(None, None, "unpinned", None if probes is None else 0)
    if len(probes) > 1:
        return _refuse(
            CODE_AMBIGUOUS, serial=None, usb_path=None, source="unpinned", visible=len(probes),
            candidates=_paths(probes),
        )
    only = probes[0]
    return ProbeSelection(only.serial, only.usb_path, "sole-visible", 1)
