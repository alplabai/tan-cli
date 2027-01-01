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
        saved = Saved(str(record.path), record.created, record.probe_serial or "", record.usb_path or "")
        same = bool(ours[0]) and record_key(record)[0] == ours[0]
        return words.about_record(command, record.entry, saved, same, usb_path or ""), dict(
            zip(_KEYS, (saved.path, record.entry, record.created)))
    for found in reversed(damaged):
        theirs = backup.raw_manifest(found.path).get("probeSerial")
        if not (ours[0] and isinstance(theirs, str) and theirs and canon_serial(theirs) != ours[0]):
            return words.about_unread(command, f"{found.path}: {found.reason}"), {
                **dict.fromkeys(_KEYS), "folder": str(found.path)}
    return None
