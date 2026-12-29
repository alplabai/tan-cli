# SPDX-License-Identifier: Apache-2.0
"""`tan probe ... --jlink-ended ID` (tan-cli#1731): the user has checked that the J-Link of an earlier
command has ended, where tan cannot see it: behind a wrapper, on another PC, or in a container.

An ID stands for one session: a write (its record in `flash_backup`) or another one (its note in
`jlink_notes`). The answer never counts for a session that tan can see, nor for a write while any
J-Link runs on this PC, as with `--old-data`. It takes only the mark "J-Link may still run" away. The
record stays open, so the next `tan flash` still compares the board with the saved data."""
from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import typer

from tan.commands import jlink_detached, jlink_lease, jlink_notes, jlink_running
from tan.commands.jlink_runner import find_jlink
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.envelope import Issue
from tan.exit_codes import ExitCode

OPTION = typer.Option(
    None, "--jlink-ended", metavar="ID", help="You have checked that the J-Link of an earlier command "
    "does not run any more, on the PC with the probe too. Use it only when a message of tan shows it, with "
    "the ID from there; repeatable. It does not close an interrupted flash.")

#: What a command of `tan probe` returns: exit code, data, issues, lines.
_Result = tuple[Any, dict[str, Any], list[Issue], list[str]]


class _Refused(Exception):
    def __init__(self, issue: Issue) -> None:
        super().__init__(issue.message)
        self.issue = issue


def before(
    given: Sequence[str] | None, verb: str, jlink: str | None, project_dir: str | None,
    run: Callable[[], _Result],
) -> _Result:
    """Clear the sessions `given`, then `run()`. When one may not be cleared, nothing is run. `jlink`: the
    value of `--jlink`."""
    if not given or not isinstance(given, (list, tuple)):
        return run()
    found = find_jlink(jlink if isinstance(jlink, str) else None, project_dir)
    jlink_exe = found.path if found else None  # a wrapper can have another name than J-Link
    report: dict[str, Any] = {"cleared": [], "notFound": []}
    try:
        for wanted in dict.fromkeys(g.strip().lower() for g in given):
            row = _write(wanted, jlink_exe) or _reading(wanted, jlink_exe)
            report["cleared" if row else "notFound"].append(row or wanted)
        refused = None
    except _Refused as err:
        refused = err.issue
    except backup.StoreError as err:
        refused = Issue("flash.backup-store-unusable", "error", messages.not_cleared(str(err)))
    code, data, issues, lines = run() if refused is None else (
        ExitCode.RUNTIME_FAILURE, {"schemaVersion": "1", "verb": verb}, [refused],
        [f"probe {verb}: {refused.message}"])
    said = [*(messages.cleared(r["id"], r["kind"], r["folder"]) for r in report["cleared"]),
            *(messages.not_found(wanted) for wanted in report["notFound"])]
    return code, {**data, "jlinkEnded": report}, issues, [*said, *lines]


def _write(wanted: str, jlink_exe: str | None) -> dict[str, Any] | None:
    store = backup.default_store(os.environ)
    for record in backup.read_store(store)[0]:
        if record.jlink_may_run and messages.ended_id(record.path.name) == wanted:
            return _clear(store, record, wanted, jlink_exe)
    return None


def _clear(
    store: Path, record: backup.Record, wanted: str, jlink_exe: str | None,
) -> dict[str, Any] | None:
    # A run saves its record before its J-Link starts. Its lock shows that it still works.
    with backup.probe_lock(store, record.probe_serial, record.usb_path, jlink_lease.me("tan probe")) as held:
        if not held:
            raise _Refused(Issue("flash.probe-busy", "error", messages.busy(None)))
        now = backup.load_record(record.path)
        if not isinstance(now, backup.Record) or not now.jlink_may_run:
            return None  # a `tan flash` has just had the answer
        record = now
        if record.session and jlink_detached.session_runs(record.session) is jlink_detached.Runs.YES:
            raise _Refused(Issue(
                "flash.jlink-still-running", "error", jlink_lease.runs_text(record.path, record.session, None)))
        if jlink_running.running(jlink_exe):
            raise _Refused(Issue(
                "flash.jlink-still-running", "error", messages.write_perhaps_runs(str(record.path))))
        if not (record.session and jlink_detached.ended_well(record.session)):
            # before the mark goes, see `OldRecords`
            jlink_notes.left_early((record.probe_serial, None), record.usb_path)
        backup.set_jlink_may_run(record, False)
    return _row(wanted, "write", record.path, record.probe_serial, record.usb_path)


def _reading(wanted: str, jlink_exe: str | None) -> dict[str, Any] | None:
    note = jlink_notes.of_id(wanted)
    if note is None:
        return None
    if (refusal := jlink_notes.set_ended(note, jlink_exe)) is not None:
        raise _Refused(Issue("flash.jlink-still-running", "error", messages.for_a_reader(refusal)))
    return _row(wanted, "session", note.path, note.serial, note.usb_path)


def _row(
    wanted: str, kind: str, folder: Path, serial: str | None, usb_path: str | None,
) -> dict[str, Any]:
    return {"id": wanted, "kind": kind, "folder": str(folder), "probeSerial": serial or None,
            "usbPath": usb_path or None}
