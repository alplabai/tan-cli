# SPDX-License-Identifier: Apache-2.0
"""Which record on this PC says that the board of a probe may hold an incomplete program (tan-cli#1712,
tan-cli#1731). Reads the flash backup store and nothing else. Used by tan and by the board tests in
`python/scripts`, so it needs only the standard library."""
from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.jlink_output import same_id
from tan.core.jlink_probe import canon_serial
from tan.core.old_data_question import Saved

#: `earlierFlash` of a run without a folder to name.
_KEYS = ("folder", "entry", "created")


def probe_key(serial: str | None, usb_path: str | None) -> tuple[str, str]:
    return canon_serial(serial or ""), usb_path or ""


def record_key(record: backup.Record) -> tuple[str, str]:
    return probe_key(record.probe_serial, record.usb_path)


def can_be(record: backup.Record, ours: tuple[str, str]) -> bool:
    """Only another serial number shows another probe: the same probe can be on another USB port
    now, and a record without a probe can be of any."""
    theirs = record_key(record)[0]
    return not theirs or not ours[0] or theirs == ours[0]


def newest_open(records: Sequence[backup.Record], ours: tuple[str, str]) -> backup.Record | None:
    """The newest flash that did not end well and can be of the board on the probe `ours`."""
    return next((r for r in reversed(records) if r.state == backup.OPEN and not r.write_good
                 and can_be(r, ours)), None)


def _was_good(record: backup.Record) -> bool:
    """tan read this write back. `done` alone does not say it: a later write also closes a failed one, sector
    by sector. Without a saved sector the two look the same, and then this says no."""
    return record.state == backup.DONE and any(s.state == backup.OPEN for s in record.sectors)


def _covers(later: backup.Record, old: backup.Record) -> bool:
    """Every byte that `old` may have left incomplete. Its images touch all its sectors."""
    left = [(i.address, i.end) for i in old.images]
    for image in later.images:
        left = [part for lo, hi in left for part in (
            (lo, min(hi, image.address)), (max(lo, image.end), hi)) if part[0] < part[1]]
    return not left


def later_good(records: Sequence[backup.Record], old: backup.Record) -> backup.Record | None:
    """A good flash after `old` at the same places, with a probe of the same serial number. tan does not know
    that it was the same board: two probes can have one serial number. Another chip ID shows another one."""
    serial, after = record_key(old)[0], records[list(records).index(old) + 1:]
    return next((
        r for r in reversed(after) if serial and record_key(r)[0] == serial and _was_good(r)
        and not (r.chip_id and old.chip_id and not same_id(r.chip_id, old.chip_id))
        and _covers(r, old)), None)


def _saved(record: backup.Record) -> Saved:
    return Saved(str(record.path), record.created, record.probe_serial or "", record.usb_path or "")


def find(command: str, serial: str | None, usb_path: str | None) -> tuple[str, dict[str, Any]] | None:
    """What may happen, and the facts for the JSON output. `None`: no open flash can be of this board."""
    try:
        store = backup.default_store(os.environ)
    except backup.StoreError:
        return None  # without that folder no flash could start either
    ours = probe_key(serial, usb_path)
    try:
        records, damaged = backup.read_store(store)
    except backup.StoreError as err:
        return words.about_unread(command, str(err)), dict.fromkeys(_KEYS)
    if (record := newest_open(records, ours)) is not None:
        later = later_good(records, record)
        return words.about_record(
            command, record.entry, _saved(record), bool(ours[0]) and record_key(record)[0] == ours[0],
            usb_path or "", _saved(later) if later else None,
        ), dict(zip(_KEYS, (str(record.path), record.entry, record.created)))
    for found in reversed(damaged):
        theirs = backup.raw_manifest(found.path).get("probeSerial")
        if not (ours[0] and isinstance(theirs, str) and theirs and canon_serial(theirs) != ours[0]):
            return words.about_unread(command, f"{found.path}: {found.reason}"), {
                **dict.fromkeys(_KEYS), "folder": str(found.path)}
    return None
