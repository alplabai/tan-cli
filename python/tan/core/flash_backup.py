# SPDX-License-Identifier: Apache-2.0
"""The store for the old bytes of partly covered flash sectors, and the lock per probe
(tan-cli#1712). Used by `tan.commands.flash_sector_guard`.

One folder per write, `<UTC time>-<entry>-<random>/`, holds `<ADDRESS>.bin` per edge sector,
`atoc-<ADDRESS>.bin` per sector of the old boot list, and `manifest.json`. It is written under a
hidden temporary name, flushed to disk and renamed, so a crash leaves no record or a complete `open`
one. Hidden names (`.tmp-*`, `.del-*`, `.locks`) are never records.

The order of one write, for the caller:

1. `probe_lock`, held until the end, and `prepare_store`.
2. Read the old edge sectors (`savebin`).
3. `save_record`. Every write gets a record, also one without edge sectors (a manifest only). It
   starts with the mark "J-Link may still run": when tan is killed during the write, J-Link goes
   on, and the next run must see that.
4. Compare the old sectors with the board (`verifybin`) and write, in ANOTHER J-Link process than
   step 2. After a `savebin`, a `verifybin` of the same sector in the same process reads 0 bytes
   from the board and only checks J-Link's cache (measured with V10.16 and V9.74).
5. `set_jlink_may_run(record, False)`, only when the end of the J-Link process is proven.
6. `mark_done` after a good compare.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import ntpath
import os
import posixpath
import random
import re
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tan.core.atomic_write import atomic_write_bytes
from tan.core.dir_removal import is_link, remove_dir
from tan.core.file_lock import exclusive_lock
from tan.core.flash_plan import FlashPlanError
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.jlink_probe import canon_serial
from tan.core.sector_pad import Region, build_sector_image, edge_sectors

FORMAT_VERSION = 1
MANIFEST = "manifest.json"
OPEN = "open"
DONE = "done"
#: The board does not have all the saved data, and the user or a new image wanted that. Such a
#: record is never offered again and never deleted.
KEPT = "kept"
KEEP_DONE = 10

_WINDOWS = os.name == "nt"
_CHECKSUM = "manifestSha256"
_TMP = ".tmp-"
_DELETED = ".del-"
_LOCKS = ".locks"
#: How long a lock of another run must stay taken.
_LOOK_S = 0.5
#: Room for the manifest, the folder and whole disk blocks, on top of the sectors.
_SPARE_BYTES = 1 << 20
#: A POSIX system that cannot `fsync` a folder (or a parent we may not read) says one of these.
_NO_DIR_FSYNC = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EACCES, errno.EBADF}


class StoreError(FlashPlanError):
    """The store cannot be used, so the old bytes are not safe and nothing may be written."""


@dataclass(frozen=True)
class SavedSector:
    """One edge sector: its old bytes, the SHA-256 of what was planned there, and whether a later
    run still has to look at it: `OPEN`, `DONE` (the board has the data) or `KEPT`."""

    address: int
    old: bytes
    planned_sha256: str
    state: str = OPEN


@dataclass(frozen=True)
class Record:
    """One complete record. The chip and the probe are information only, never an identity.
    `write_good`: J-Link reported a good write, but tan could not read the board after it. The data
    is on the PC and, as far as J-Link knows, also on the board.
    `wrapper`: J-Link ran behind another program, so it can run on another PC (`None`: not known).
    `changed`: `(address, data)` of the other data that a failed write left beside the images.
    `session`: the folder of the J-Link session that writes (`tan.commands.jlink_detached`), until
    that J-Link has provably ended. `write_ended`: it has. The mark can stay for the sessions after it,
    which only read (`tan.commands.jlink_notes`).
    `boot_list`: `(address, SHA-256)` of each saved sector of the boot list, as the board had it
    before the write (`atoc-<ADDRESS>.bin`). Not a part of `sectors`: nothing offers or writes it
    back, and its files are not checked here, so a missing one does not damage the record. A tan
    before this field ignores it."""

    path: Path
    entry: str
    created: str
    state: str
    jlink_may_run: bool
    chip_id: str | None
    probe_serial: str | None
    usb_path: str | None
    images: tuple[Region, ...]
    sectors: tuple[SavedSector, ...]
    write_good: bool = False
    wrapper: bool | None = None
    changed: tuple[tuple[int, bytes], ...] = ()
    session: str | None = None
    write_ended: bool = False
    boot_list: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True)
class Damaged:
    """A folder in the store that is not a valid record. It is reported, not used or deleted."""

    path: Path
    reason: str


# ── where, and whether it can be used ───────────────────────────────────────


def default_store(env: Mapping[str, str], windows: bool = _WINDOWS) -> Path:
    """`%LOCALAPPDATA%\\tan\\flash-backups`, or `${XDG_STATE_HOME:-~/.local/state}/tan/...`. A
    relative value is ignored, as the XDG rules say. When a part of the path is a link or a
    junction, the real folder is returned, so every message names it. A link in the folder that the
    variable names is left alone: the user or the system chose it."""
    given = env.get("LOCALAPPDATA" if windows else "XDG_STATE_HOME", "")
    if (ntpath if windows else posixpath).isabs(given):
        store = Path(given) / "tan" / "flash-backups"
        parts = [store, store.parent]
    else:
        try:
            home = Path.home()
        except RuntimeError as err:
            raise StoreError(f"there is no folder for the flash backups: {err}") from None
        state = home / "AppData" / "Local" if windows else home / ".local" / "state"
        store = state / "tan" / "flash-backups"
        parts = [store, *store.parents]
    if any(is_link(str(part)) for part in parts):
        return Path(os.path.realpath(store))
    return store


def prepare_store(store: Path, needed_bytes: int) -> None:
    """Create the store and prove that `needed_bytes` can be written there. Call it before the
    board is touched."""
    try:
        _make_private_dirs(store)
        probe = store / f"{_TMP}{uuid.uuid4().hex}"
        try:
            _write_file(probe, b"tan")
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(probe)
        free = shutil.disk_usage(store).free
    except OSError as err:
        raise StoreError(f"cannot write to the flash backup folder {store}: {err}") from err
    if free < needed_bytes + _SPARE_BYTES:
        raise StoreError(
            f"not enough disk space for the flash backup in {store}: "
            f"{needed_bytes + _SPARE_BYTES} bytes are needed, {free} are free"
        )


# ── save ────────────────────────────────────────────────────────────────────


def save_record(
    store: Path,
    entry: str,
    images: Sequence[tuple[Region, bytes]],
    old: Mapping[int, bytes],
    *,
    chip_id: str | None = None,
    probe_serial: str | None = None,
    usb_path: str | None = None,
    wrapper: bool | None = None,
    jlink_may_run: bool = True,
    now: datetime | None = None,
    boot_list: Mapping[int, bytes] | None = None,
) -> Record:
    """Save the `old` edge sectors (by base address) of a write as an `open` record, with the mark
    "J-Link may still run" when `jlink_may_run`. They are what is written around the images, so they
    have the data of an earlier record that this write puts back. `boot_list`: the sectors of the
    boot list, exactly as the board has them. When this returns, the record is on disk."""
    sectors, listed = _planned_sectors(images, old), sorted((boot_list or {}).items())
    prepare_store(store, (len(sectors) + len(listed)) * SECTOR_BYTES)
    record = Record(
        path=store,
        entry=entry,
        created=(now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%S.%fZ"),
        state=OPEN,
        jlink_may_run=jlink_may_run,
        chip_id=chip_id,
        probe_serial=probe_serial,
        usb_path=usb_path,
        images=tuple(region for region, _ in images),
        sectors=sectors,
        wrapper=wrapper,
        boot_list=tuple((address, _sha256(data)) for address, data in listed),
    )
    tmp = store / f"{_TMP}{uuid.uuid4().hex}"
    try:
        os.mkdir(tmp, 0o700)
        for sector in record.sectors:
            _write_file(tmp / _sector_file(sector.address), sector.old)
        for address, data in listed:
            _write_file(tmp / list_file(address), data)
        _write_file(tmp / MANIFEST, _manifest_bytes(record))
        _sync_dir(tmp)
        return _name_record(store, replace(record, path=tmp))
    except OSError as err:
        with contextlib.suppress(OSError):
            remove_dir(str(tmp))
        raise StoreError(f"cannot save the flash backup in {store}: {err}") from err


def _name_record(store: Path, record: Record) -> Record:
    # The random end keeps two records of the same moment apart.
    path = store / f"{record.created}-{_safe_name(record.entry)}-{uuid.uuid4().hex[:8]}"
    _retry(lambda: os.rename(record.path, path))
    _sync_dir(store)
    return replace(record, path=path)


def unfinished(store: Path) -> list[Record]:
    """The complete records that still have their temporary name: tan or the PC stopped at the end
    of a save. On Windows the new name can be lost with the power, so a write can have followed.
    A folder that is not complete is left out: no write followed that one."""
    try:
        names = sorted(n for n in os.listdir(store) if n.startswith(_TMP))
    except OSError:
        return []
    found = [load_record(store / n) for n in names if os.path.isdir(store / n)]
    return sorted((r for r in found if isinstance(r, Record)), key=lambda r: r.created)


def adopt(record: Record) -> Record:
    """Give a record of `unfinished` its real name. The caller holds the lock of its probe, so no
    other tan is saving it."""
    if not re.fullmatch(r"\d{8}T\d{6}\.\d{6}Z", record.created):
        raise StoreError(f"the flash backup {record.path} has no valid time")
    try:
        return _name_record(record.path.parent, record)
    except OSError as err:
        raise StoreError(f"cannot rename the flash backup {record.path}: {err}") from err


def _planned_sectors(
    images: Sequence[tuple[Region, bytes]], old: Mapping[int, bytes]
) -> tuple[SavedSector, ...]:
    """The edge sectors with the planned data, computed here from the bytes that are written."""
    edge_sectors([region for region, _ in images])  # refuses images that share a sector
    sectors = []
    for region, data in images:
        image = build_sector_image(region, data, old)  # refuses missing or short old bytes
        for base in edge_sectors([region]):
            at = base - image.address
            sectors.append(
                SavedSector(base, bytes(old[base]), _sha256(image.data[at : at + SECTOR_BYTES]))
            )
    return tuple(sorted(sectors, key=lambda s: s.address))


# ── change ──────────────────────────────────────────────────────────────────


def set_jlink_may_run(record: Record, may_run: bool) -> Record:
    """Set or clear the mark "J-Link may still run". Clear it only when the end of the J-Link
    process is proven."""
    return _change(
        record, jlink_may_run=may_run, session=record.session if may_run else None,
        write_ended=record.write_ended and may_run)


def set_session(record: Record, folder: str | None) -> Record:
    """Name the session folder and set the mark, in one step, before J-Link starts. `None`: that
    J-Link has ended."""
    if folder is None:
        return _change(record, session=None, write_ended=True)
    return _change(record, session=folder, jlink_may_run=True, write_ended=False)


def set_write_good(record: Record, good: bool) -> Record:
    return _change(record, write_good=good)


def mark_done(record: Record) -> Record:
    """Close a record after a good compare, then remove old `done` records. A removal that fails
    is left for the next run. Refused while the mark "J-Link may still run" is set."""
    done = _change(record, state=DONE)
    with contextlib.suppress(StoreError):
        prune_done(done.path.parent, keep=done.path)
    return done


def set_changed(record: Record, changed: Sequence[tuple[int, bytes]]) -> Record:
    """A failed write left this data beside the images: `(address, data)`."""
    return _change(record, changed=tuple(changed))


def settle_sectors(record: Record, states: Mapping[int, str], incomplete: bool = False) -> Record:
    """Set the state of single sectors (by address), and close the record when no sector is `open`
    any more. Not while the mark "J-Link may still run" is set, and not when a program that `record` wrote may
    still be `incomplete`."""
    current = _load(record)
    sectors = tuple(
        replace(s, state=states[s.address]) if s.state == OPEN and s.address in states else s
        for s in current.sectors)
    left = {s.state for s in sectors}
    state = current.state
    if state == OPEN and OPEN not in left and not current.jlink_may_run and not incomplete:
        state = KEPT if KEPT in left else DONE
    if (sectors, state) == (current.sectors, current.state):
        return current
    return _change(record, sectors=sectors, state=state)


def _load(record: Record) -> Record:
    current = load_record(record.path)
    if isinstance(current, Damaged):
        raise StoreError(f"the flash backup {current.path} is damaged: {current.reason}")
    return current


def _change(record: Record, **changes: Any) -> Record:
    current = _load(record)
    if changes.get("state", OPEN) != OPEN and current.jlink_may_run:
        raise StoreError(f"the flash backup {current.path} says that J-Link may still run")
    changed = replace(current, **changes)
    try:
        _retry(lambda: atomic_write_bytes(str(record.path / MANIFEST), _manifest_bytes(changed)))
    except OSError as err:
        raise StoreError(f"cannot update the flash backup {record.path}: {err}") from err
    return changed


def _oldest_of_each_board(records: Sequence[Record]) -> set[Path]:
    """The records with the data from before tan's first flash. A board is a probe and a chip ID,
    so two boards of one type on one probe count as one. The USB port counts too, because probes
    can share a serial number: a probe on another port only keeps one record more."""
    first: dict[tuple[str | None, ...], Path] = {}
    for record in records:
        if record.sectors:
            first.setdefault((record.probe_serial, record.usb_path, record.chip_id), record.path)
    return set(first.values())


def prune_done(store: Path, keep: Path | None = None) -> None:
    """Delete all but the newest `KEEP_DONE` `done` records. `keep` always stays, even when a
    wrong clock makes it look old. `open`, `kept` and damaged records, those with the mark "J-Link
    may still run", and the oldest data of each board are never deleted."""
    records, _ = read_store(store)
    done = [
        r.path for r in records if r.state == DONE and not r.jlink_may_run and r.path != keep
    ]
    oldest = _oldest_of_each_board(records)
    for path in done[: max(0, len(done) - KEEP_DONE + (keep is not None))]:
        if path in oldest:
            continue
        # Renamed first: a crash in the middle must not leave a damaged record.
        with contextlib.suppress(OSError):
            os.rename(path, store / f"{_DELETED}{uuid.uuid4().hex}")
    with contextlib.suppress(OSError):
        for name in os.listdir(store):
            if name.startswith(_DELETED):
                with contextlib.suppress(OSError):
                    remove_dir(str(store / name))


# ── read back ───────────────────────────────────────────────────────────────


def read_store(store: Path) -> tuple[list[Record], list[Damaged]]:
    """Every record, sorted by the time in its name, and every damaged one. That is the real order
    only if the clock never went back. A store that does not exist is empty."""
    try:
        names = sorted(os.listdir(store))
    except FileNotFoundError:
        return [], []
    except OSError as err:
        raise StoreError(f"cannot read the flash backup folder {store}: {err}") from err
    records: list[Record] = []
    damaged: list[Damaged] = []
    for name in names:
        path = store / name
        if name.startswith(".") or not (os.path.isdir(path) or is_link(str(path))):
            continue
        found = load_record(path)
        if isinstance(found, Record):
            records.append(found)
        elif os.path.lexists(path):  # another tan may have removed it in the meantime
            damaged.append(found)
    return records, damaged


def load_record(path: Path) -> Record | Damaged:
    """Read one record strictly: anything unexpected makes it `Damaged`."""
    if is_link(str(path)):
        return Damaged(path, "it is a link, not a folder")
    try:
        return _parse(path, json.loads(_read(path / MANIFEST)))
    except OSError as err:
        return Damaged(path, f"cannot read it: {err}")
    except KeyError as err:
        return Damaged(path, f"the manifest has no {err}")
    except (ValueError, TypeError, RecursionError, FlashPlanError) as err:
        return Damaged(path, f"the manifest is not valid: {err}")


def raw_manifest(path: Path) -> dict[str, Any]:
    """What a `Damaged` record says, unchecked; empty when nobody can read it."""
    try:
        raw = {} if is_link(str(path)) else json.loads(_read(path / MANIFEST))
    except (OSError, ValueError, RecursionError):
        return {}
    return raw if type(raw) is dict else {}


def _parse(path: Path, raw: Any) -> Record:
    if type(raw) is not dict:
        raise ValueError("it is not an object")
    version = raw["formatVersion"]
    if type(version) is not int or version != FORMAT_VERSION:
        raise ValueError(f"unknown format version {version!r}")
    if raw[_CHECKSUM] != _manifest_sha256(raw):
        raise ValueError("the checksum of the manifest is wrong")
    if raw["sectorBytes"] != SECTOR_BYTES:
        raise ValueError(f"unknown sector size {raw['sectorBytes']!r}")
    images = tuple(
        Region(_typed(i, "name", str), _address(i), _typed(i, "size", int))
        for i in _typed(raw, "images", list)
    )
    sectors = tuple(_parse_sector(path, s) for s in _typed(raw, "sectors", list))
    if [s.address for s in sectors] != edge_sectors(images):
        raise ValueError("the saved sectors do not belong to the images")
    return Record(
        path=path,
        entry=_typed(raw, "entry", str),
        created=_typed(raw, "created", str),
        state=_state(raw),
        jlink_may_run=_typed(raw, "jlinkMayRun", bool),
        chip_id=_text_or_none(raw, "chipId"),
        probe_serial=_text_or_none(raw, "probeSerial"),
        usb_path=_text_or_none(raw, "usbPath"),
        images=images,
        sectors=sectors,
        write_good=_typed(raw, "writeGood", bool),
        wrapper=None if raw["wrapper"] is None else _typed(raw, "wrapper", bool),
        changed=tuple(
            (_address(c), bytes.fromhex(_typed(c, "data", str)))
            for c in _typed(raw, "changed", list)),
        session=_typed(raw, "session", str) if "session" in raw else None,
        write_ended=_typed(raw, "writeEnded", bool) if "writeEnded" in raw else False,
        boot_list=tuple(
            (_address(s), _digest(s, "sha256")) for s in _typed(raw, "bootList", list))
        if "bootList" in raw else (),
    )


def _state(raw: Any) -> str:
    if raw["state"] not in (OPEN, DONE, KEPT):
        raise ValueError(f"unknown state {raw['state']!r}")
    return raw["state"]


def _parse_sector(path: Path, raw: Any) -> SavedSector:
    address = _address(raw)
    if address % SECTOR_BYTES:
        raise ValueError(f"{hex_addr(address)} is not on a sector boundary")
    # The file name comes from the address, so a manifest cannot point outside its folder.
    old = _read(path / _sector_file(address))
    if len(old) != SECTOR_BYTES or _sha256(old) != _digest(raw, "oldSha256"):
        raise ValueError(f"the checksum of the sector {hex_addr(address)} is wrong")
    return SavedSector(address, old, _digest(raw, "plannedSha256"), _state(raw))


def _typed(raw: Any, key: str, kind: type) -> Any:
    value = raw[key]
    if type(value) is not kind:
        raise ValueError(f"{key} is {value!r}")
    return value


def _text_or_none(raw: dict[str, Any], key: str) -> str | None:
    return None if raw[key] is None else _typed(raw, key, str)


def _address(raw: Any) -> int:
    text = _typed(raw, "address", str)
    if not re.fullmatch(r"0x[0-9A-F]{8}", text):
        raise ValueError(f"address is {text!r}")
    return int(text, 16)


def _digest(raw: Any, key: str) -> str:
    text = _typed(raw, key, str)
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise ValueError(f"{key} is {text!r}")
    return text


def _manifest_bytes(record: Record) -> bytes:
    manifest: dict[str, Any] = {
        "formatVersion": FORMAT_VERSION,
        "entry": record.entry,
        "created": record.created,
        "state": record.state,
        "jlinkMayRun": record.jlink_may_run,
        "chipId": record.chip_id,
        "probeSerial": record.probe_serial,
        "usbPath": record.usb_path,
        "sectorBytes": SECTOR_BYTES,
        "images": [
            {"name": i.name, "address": hex_addr(i.address), "size": i.size}
            for i in record.images
        ],
        "sectors": [
            {
                "address": hex_addr(s.address),
                "oldSha256": _sha256(s.old),
                "plannedSha256": s.planned_sha256,
                "state": s.state,
            }
            for s in record.sectors
        ],
        "writeGood": record.write_good,
        "wrapper": record.wrapper,
        "changed": [
            {"address": hex_addr(a), "data": data.hex()} for a, data in record.changed],
        **({"session": record.session} if record.session is not None else {}),
        **({"writeEnded": True} if record.write_ended else {}),
        **({"bootList": [{"address": hex_addr(a), "sha256": h} for a, h in record.boot_list]}
           if record.boot_list else {}),
    }
    manifest[_CHECKSUM] = _manifest_sha256(manifest)
    return (json.dumps(manifest, indent=2) + "\n").encode("ascii")


def _manifest_sha256(manifest: dict[str, Any]) -> str:
    """Over the content without this field, with sorted keys and no white space."""
    body = {key: value for key, value in manifest.items() if key != _CHECKSUM}
    return _sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii"))


# ── the lock ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Holder:
    """The tan that has a lock, for the message of another one."""

    #: for example `tan probe dump`
    command: str
    pid: int
    #: of that process; the number alone can be a later one
    start: str
    #: it has done all that changes the board
    only_reads: bool = False


#: The command that writes the flash.
FLASH = "tan flash"


@contextlib.contextmanager
def probe_lock(
    store: Path, serial: str | None, usb_path: str | None, holder: Holder | None = None,
) -> Iterator[bool]:
    """Hold the lock of one probe, from before the first J-Link to after the last one. Yields
    `False` when another tan holds it. Give everything that is known about the probe: see
    `other_run_can_be_it` for those that know more or less. All runs that know nothing, as is usual
    on Windows and macOS, share one lock."""
    path = lock_path(store, serial, usb_path)
    try:
        _make_private_dirs(path.parent)
        lock = exclusive_lock(path)
        held = lock.__enter__()
    except OSError as err:
        raise StoreError(f"cannot open the probe lock {path}: {err}") from err
    try:
        if held:
            set_holder(path, holder)
        yield held
    finally:
        if held:
            set_holder(path, None)
        lock.__exit__(None, None, None)


def set_holder(path: Path, holder: Holder | None) -> None:
    """Only with the lock held. The first byte is left alone: Windows locks that one, and then nobody
    else can read it. Without a name the lock is as good, so an error is no reason to stop."""
    text = json.dumps(asdict(holder)) if holder is not None else ""
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.lseek(fd, 1, os.SEEK_SET)
            os.write(fd, f"{text}\n".encode("ascii"))
        finally:
            os.close(fd)


def holder_of(path: Path) -> Holder | None:
    """What the last tan that had this lock said. It can have ended: compare `start`."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            os.lseek(fd, 1, os.SEEK_SET)
            raw = json.loads(os.read(fd, 4096).partition(b"\n")[0])
        finally:
            os.close(fd)
        return Holder(str(raw["command"]), int(raw["pid"]), str(raw["start"]),
                      raw["only_reads"] is True)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def other_run_can_be_it(store: Path, serial: str | None, usb_path: str | None) -> Path | None:
    """The lock of another tan that works now and can mean the same probe, because one of the two does
    not know its probe, or only its serial number. Ask with the own lock held: of two runs that start
    together, one or both see it. A look at a lock takes it for a moment, also the look of another
    run, so only a lock that stays taken counts."""
    until = time.monotonic() + _LOOK_S
    while (taken := _other_lock_that_is_held(store, serial, usb_path)) is not None:
        if time.monotonic() >= until:
            return taken
        time.sleep(random.uniform(0.02, 0.08))  # not in step with the other run
    return None


def _other_lock_that_is_held(store: Path, serial: str | None, usb_path: str | None) -> Path | None:
    for path in locks_that_can_be_it(store, serial, usb_path)[1:]:
        if path.exists():
            try:
                with exclusive_lock(path) as free:
                    if not free:
                        return path
            except OSError as err:
                raise StoreError(f"cannot open the probe lock {path}: {err}") from err
    return None


def locks_that_can_be_it(store: Path, serial: str | None, usb_path: str | None) -> list[Path]:
    """The own lock first, then the others that can mean the same probe."""
    own, unnamed = lock_path(store, serial, usb_path), lock_path(store, None, None)
    if own == unnamed:
        others = lock_files(store)
    elif own == lock_path(store, serial, None):
        others = [unnamed, *sorted(own.parent.glob(f"{own.name.partition('-')[0]}-*.lock"))]
    else:
        others = [unnamed, lock_path(store, serial, None)]
    return [own, *(path for path in others if path != own)]


def lock_files(store: Path) -> list[Path]:
    return sorted((store / _LOCKS).glob("*.lock"))


def lock_path(store: Path, serial: str | None, usb_path: str | None) -> Path:
    """The first part of the name is the same for all USB paths of a serial number."""
    parts = [canon_serial(serial or ""), (usb_path or "").strip()]
    return store / _LOCKS / f"{'-'.join(_sha256(p.encode('utf-8'))[:16] for p in parts)}.lock"


# ── files ───────────────────────────────────────────────────────────────────


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sector_file(address: int) -> str:
    return f"{address:08X}.bin"


def list_file(address: int) -> str:
    """Of one sector of the boot list, here and in the folder of the run."""
    return f"atoc-{address:08X}.bin"


def _safe_name(entry: str) -> str:
    """`entry` as a part of a folder name: no separator, dot, colon or control character."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", entry)[:40] or "entry"


def _make_private_dirs(path: Path) -> None:
    """Create `path` and its missing parents, each `0700` and flushed; narrow `path` itself."""
    missing = []
    current = path
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    for folder in reversed(missing):
        with contextlib.suppress(FileExistsError):
            os.mkdir(folder, 0o700)
        _sync_dir(folder.parent)
    if os.name != "nt" and stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        os.chmod(path, 0o700)


def _write_file(path: Path, data: bytes) -> None:
    """Create `path` (`0600`) and flush it to disk."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _read(path: Path) -> bytes:
    """Read a file of a record. A link is refused: a state change would rewrite its target."""
    if is_link(str(path)):
        raise ValueError(f"{path.name} is a link")
    return _retry(path.read_bytes)


def _sync_dir(path: Path) -> None:
    """Flush the names in a folder. Windows has no such call."""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as err:
        if err.errno not in _NO_DIR_FSYNC:
            raise


def _retry[T](action: Callable[[], T]) -> T:
    """On Windows, a file cannot be opened or replaced while another process (tan or a virus
    scanner) uses it for a moment."""
    attempt = 1
    while True:
        try:
            return action()
        except PermissionError:
            if not _WINDOWS or attempt == 5:
                raise
        time.sleep(0.1 * attempt)
        attempt += 1
