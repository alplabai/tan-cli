# SPDX-License-Identifier: Apache-2.0
"""What the next command must know about a J-Link that did not end cleanly (tan-cli#1731).

A J-Link that was stopped or crashed makes the probe leave USB about 3 s later, for 1 to 2 s, and
the chip can restart then. A write in that moment would be cut off. And when tan is killed, its
J-Link goes on. The write has its own record (`flash_detached`); this is for every other session.

Every session has a note in the state folder from its start, which goes when it ends normally. A
note without the end of its session always makes the next command wait one time. The marker (Linux),
or the number and the start time of the program that tan started, tie a program to its note. A read
session that tan must not stop (`flash_jlink`) has a folder too, as a write has, and its note names it.

Behind a wrapper, J-Link can run on another PC, where tan cannot list it. tan goes on then, after
the wait for the probe: a refusal would never end, because nothing on this PC could ever answer it.
That J-Link can still hold the probe during the write, or make it restart when somebody stops it
later. Nothing here protects against that. Only a read session that tan must not stop is a refusal
until its end is proven or the user confirms it (`--jlink-ended`), like a write."""
from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

from tan.commands import jlink_detached as jd
from tan.commands import jlink_proc_tree as pt
from tan.commands import jlink_program, jlink_runner, jlink_running
from tan.commands.jlink_detached import is_jlink_itself
from tan.core import flash_backup as backup
from tan.core import flow_d_messages as messages
from tan.core import jlink_lease_messages as lease_messages
from tan.core.jlink_binary import ENV_OVERRIDE, is_venv_bin
from tan.core.jlink_crash import crashed
from tan.core.jlink_ending import ended_cleanly, session_end
from tan.core.jlink_probe import canon_serial
from tan.core.jlink_stop_messages import Cut

_FOLDER = "jlink-notes"
#: The folders of the read sessions that tan must not stop. Not beside those of the writes: a folder
#: there that no record names counts as a write (`jlink_lease`).
_READS = "jlink-reads"
#: A line of a script that writes the flash.
WRITES = re.compile(r"^\s*load(bin|file)\b", re.M | re.I)
#: This long after the end of a session, the probe has restarted long ago.
FRESH_S = 180.0
#: The longest time limit of a session that reads, and some time to start and to end. A J-Link that
#: tan cannot tie to an older note is another one.
REFUSES_S = 900.0 + 60.0
#: How long tan waits for an earlier J-Link that still runs. The whole read of a check takes less.
LEFT_POLLS, LEFT_POLL_S = 40, 0.25
_sleep = time.sleep

#: The serial number and the USB path of a probe, as far as they are known.
Names = tuple[str | None, str | None]


@dataclass(frozen=True)
class Note:
    path: Path
    run_id: str
    serial: str
    usb_path: str
    #: tan saw the end of the program that it started
    ended: bool
    #: its script does not write the flash
    reads: bool
    #: when its J-Link started, was stopped, or was last seen, whichever is the latest
    at: float
    #: when its J-Link started
    since: float
    #: the program that tan started; 0 when the system did not tell
    pid: int = 0
    start: str = ""
    #: that program is J-Link itself and no wrapper
    direct: bool = False
    #: the folder of a read session after a write that is not proven good, or (`reads` is `False`) of a
    #: `west flash` that starts J-Link by itself (`flash_west`)
    session: str = ""
    #: a `west flash`. When it has ended, a program with its marker is a helper of its rebuild
    west: bool = False
    #: tan stopped this J-Link, or saw that it crashed. `False`: tan does not know how it ended
    broken: bool = False
    #: the `at` for which a command has waited in vain for this probe to come back (`jlink_missing`)
    sought: float = 0.0
    #: where its probe was, for a note without `usb_path` (`_of`: it can have another port now). Only
    #: `jlink_missing` uses it: a second probe with the same serial number is not this one
    last_path: str = ""
    #: when the first write stopped after such a wait
    sought_at: float = 0.0

    @property
    def fresh(self) -> bool:
        """The probe may still restart. A session without a seen end counts at any age, and one from the
        future as well: the clock was changed."""
        return not self.ended or time.time() - self.at <= FRESH_S

    @property
    def refuses(self) -> bool:
        """A J-Link that is not tied to this note may still be the one of it."""
        return not self.ended and 0 <= time.time() - self.since <= REFUSES_S

    @property
    def unproven(self) -> bool:
        """A session that tan must not stop, without a proof of its end: its J-Link can still run
        where tan sees nothing, for example on another PC. No age changes that, only the user does."""
        return bool(self.session) and not self.ended and (
            jd.session_runs(self.session) is jd.Runs.UNKNOWN)

    def data(self) -> dict[str, Any]:
        return {"runId": self.run_id, "serial": self.serial, "usbPath": self.usb_path,
                "ended": self.ended, "reads": self.reads, "at": self.at, "since": self.since,
                "pid": self.pid, "start": self.start, "direct": self.direct,
                **({"session": self.session} if self.session else {}),
                **({"west": True} if self.west else {}),
                **({"broken": True} if self.broken else {}),
                **({"sought": self.sought} if self.sought else {}),
                **({"lastPath": self.last_path} if self.last_path else {}),
                **({"soughtAt": self.sought_at} if self.sought_at else {})}


def probe_names(guard: Any) -> Names:
    if guard is None:
        return None, None
    return guard.serial_seen or guard.selection.serial, guard.selection.usb_path


# ── the files ───────────────────────────────────────────────────────────────

#: tan has said that it cannot write notes.
_told = False


def _store() -> Path | None:
    try:
        return backup.default_store(os.environ).parent / _FOLDER
    except backup.StoreError:
        return None


def _new(run_id: str, names: Names, ended: bool, reads: bool) -> Note:
    now = time.time()
    return Note((_store() or Path()) / f"{run_id}.json", run_id, names[0] or "", names[1] or "",
                ended, reads, now, now)


def _write(note: Note) -> None:
    global _told
    try:
        if _store() is None:
            raise OSError("there is no folder for it")
        os.makedirs(note.path.parent, mode=0o700, exist_ok=True)
        # Not flushed to the disk: when the power goes, the J-Link of the note goes too.
        part = note.path.with_name(f"{uuid.uuid4().hex}.tan-tmp")
        part.write_text(json.dumps(note.data()), encoding="ascii")
        os.replace(part, note.path)
    except OSError as err:
        if not _told:
            _told = True
            _say(messages.no_notes(str(note.path.parent), err.strerror or str(err)))


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


def reads_folder() -> Path:
    """`StoreError`, which is an `OSError` for the caller, when there is no state folder."""
    try:
        return backup.default_store(os.environ).parent / _READS
    except backup.StoreError as err:
        raise OSError(str(err)) from err


def _remove_folder(note: Note) -> None:
    with contextlib.suppress(OSError):
        if note.session and Path(note.session).parent == reads_folder():
            shutil.rmtree(note.session, ignore_errors=True)


def _drop(note: Note) -> None:
    _remove_folder(note)
    _remove(note.path)


def _read(path: Path) -> Note | None:
    """`None` for a file that is gone, and for one without a valid note, which goes."""
    try:
        text = path.read_bytes()
    except OSError:
        return None
    try:
        raw = json.loads(text)
        at = float(raw["at"])
        return Note(path, str(raw["runId"]), str(raw["serial"]), str(raw["usbPath"]),
                    raw["ended"] is True, raw["reads"] is True, at, float(raw.get("since", at)),
                    int(raw.get("pid", 0)), str(raw.get("start", "")), raw.get("direct") is True,
                    str(raw.get("session", "")), raw.get("west") is True, raw.get("broken") is True,
                    float(raw.get("sought", 0.0)), str(raw.get("lastPath", "")),
                    float(raw.get("soughtAt", 0.0)))
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        _remove(path)
        return None


def _all() -> list[Note]:
    folder, paths = _store(), []
    with contextlib.suppress(OSError):
        paths = sorted(folder.glob("*.json")) if folder is not None else []
        for rest_of_write in folder.glob("*.tan-tmp") if folder is not None else ():
            # tan was stopped while it wrote a note. A new one can be of a tan that works now.
            if time.time() - rest_of_write.stat().st_mtime > FRESH_S:
                _remove(rest_of_write)
    return [note for path in paths if (note := _read(path)) is not None]


def _of(names: Names) -> list[Note]:
    """The notes that can be about this probe. Another serial number shows another one, and so does
    another USB path: two probes can have the same serial number."""
    serial, usb_path = canon_serial(names[0] or ""), names[1]
    return [
        n for n in _all()
        if (not serial or not n.serial or canon_serial(n.serial) == serial)
        and (not usb_path or not n.usb_path or n.usb_path == usb_path)]


# ── around one session ──────────────────────────────────────────────────────


def left_early(
    names: Names, last_path: str | None = None, *, ended: bool = True, reads: bool = True,
    run_id: str = "", broken: bool = False,
) -> None:
    """The J-Link of this probe was stopped or crashed (`broken`), or tan did not see its clean end.
    `ended`: it does not run any more. `last_path`: `Note.last_path`."""
    _write(replace(_new(run_id or uuid.uuid4().hex, names, ended, reads), broken=broken,
                   last_path=last_path or ""))
    _remove_old()


def _broken(outcome: Any) -> bool:
    """tan knows that this J-Link was stopped or crashed."""
    return bool(outcome.timed_out or getattr(outcome, "killed", False) or crashed(outcome.returncode))


def _remove_old() -> None:
    for note in _all():  # so that they do not pile up where nobody runs `tan flash`
        if note.ended and not note.fresh:
            _drop(note)


def noted(
    guard: Any, start: Callable[[dict[str, str], Callable[[int], None]], Any],
    jlink_exe: str | None = None,
) -> Any:
    """The outcome of `start(marker, started)`, one J-Link session that only reads and that tan waits
    for. `marker`: for its environment. `started`: gets the number of its program."""
    marker = pt.new_marker()
    (run_id,) = marker.values()
    note = _new(run_id, probe_names(guard), False, True)
    _write(note)

    def started(pid: int) -> None:
        nonlocal note
        note = _with_program(note, pid, jlink_exe)

    normal = last_line = broken = False
    stopped = True  # `False`: tan knows that a part of it runs on
    try:
        outcome = start(marker, started)
        stopped = getattr(outcome, "stopped", True)
        normal, broken = stopped and _normal(outcome), _broken(outcome)
        last_line = session_end(outcome.stdout, outcome.stderr, 0).ended
        return outcome
    except BaseException as err:
        if (cut := getattr(err, "jlink_output", None)) is not None:
            stopped, broken = cut.stopped, _broken(cut)
            normal = cut.cut is Cut.ENDED and stopped and _normal(cut)  # before the signal
        raise
    finally:
        if normal:
            _remove(note.path)
        else:
            # Behind a script, J-Link can go on where tan cannot stop it, for example on another PC.
            _write(replace(note, ended=stopped and (note.direct or last_line), at=time.time(),
                           broken=stopped and broken))


def _normal(outcome: Any) -> bool:
    return not crashed(outcome.returncode) and session_end(
        outcome.stdout, outcome.stderr, outcome.returncode, started=outcome.started,
        timed_out=outcome.timed_out, ended=getattr(outcome, "ended", None)).ended


def apart(guard: Any, ticket: jd.Ticket) -> Note:
    """The note of a read session, or of a `west flash`, that tan must not stop. It must be there before
    the start."""
    note = replace(_new(ticket.run_id, probe_names(guard), False, not ticket.west),
                   session=str(ticket.folder), west=ticket.west)
    _write(note)
    return note


def apart_ended(note: Note, outcome: Any) -> None:
    """tan does not wait for it any more. Without a proven end, the folder and the note stay."""
    if not outcome.ended:
        _write(replace(note, at=time.time()))
    elif _normal(outcome) if note.reads else outcome.success:
        _drop(note)
    else:
        # The exit status of `west` says nothing about its J-Link.
        _write(replace(note, ended=True, at=time.time(), session="",
                       broken=note.reads and _broken(outcome)))
        _remove_folder(note)


# ── before the next one ─────────────────────────────────────────────────────


class Runs(Enum):
    #: this very program runs
    YES = "yes"
    #: a J-Link runs on this PC, perhaps another one
    SOME = "some"
    #: no program of this session runs on this PC
    NO = "no"
    UNKNOWN = "unknown"


def _runs(note: Note, jlink_exe: str | None) -> tuple[Runs, list[str]]:
    """Whether a program of this session runs, and the names of those programs for a message."""
    if note.west and note.ended:
        return Runs.NO, []  # proven, or said by the user: only the probe can still restart (`rest`)
    if note.session and (runs := jd.session_runs(note.session)) is not jd.Runs.UNKNOWN:
        return (Runs.YES, jd.programs(note.session)) if runs is jd.Runs.YES else (Runs.NO, [])
    own = bool(note.pid and note.start and jlink_program.started_at(note.pid) == note.start)
    pids = pt.marked_pids(note.run_id) if sys.platform.startswith("linux") else None
    if own or pids:
        return Runs.YES, pt.named(sorted({*(pids or ()), *([note.pid] if own else ())}))
    if note.unproven:
        return Runs.UNKNOWN, []
    # A note with an end: that J-Link has gone, so one in the list is another one.
    if pids is not None or note.ended or (note.direct and note.pid):
        return Runs.NO, []
    listed = jlink_running.running(jlink_exe)
    return (Runs.UNKNOWN if listed is None else Runs.SOME if listed else Runs.NO), []


def _is_jlink(name: str, note: Note) -> bool:
    """`name`: from `pt.named`. J-Link itself, or the program that tan started for it. Any other one
    only has the marker, for example an ssh connection that a wrapper opened and shares."""
    return name.partition(" (")[0] == f"PID {note.pid}" or _named_jlink(name)


def _named_jlink(name: str) -> bool:
    return name.partition(" (")[2].rstrip(")") in jlink_running.NAMES


def still_run(guard: Any, jlink_exe: str | None) -> str | None:
    """The refusal when a program of an earlier session still runs after a short wait, or when tan cannot
    know whether a read session that it must not stop has ended."""
    notes, some = _of(probe_names(guard)), list[Note]()
    for n in range(LEFT_POLLS + 1):
        ours, programs, some, unproven, may_end = [], [], [], [], True
        for note in notes:
            runs, names = _runs(note, jlink_exe)
            if runs is Runs.YES:
                # The probe can restart when this one ends, however long ago it started.
                _write(replace(note, ended=False, at=time.time(), broken=False))
                ours.append(note)
                programs += names
                may_end = may_end and all(_is_jlink(name, note) for name in names)
            if runs is Runs.SOME and note.refuses:
                some.append(note)
            if runs is Runs.UNKNOWN and note.unproven:
                unproven.append(note)
        if not ours and unproven:  # waiting shows nothing new
            return lease_messages.read_unknown(
                way_out(probe_names(guard), [n.run_id for n in unproven], jlink_exe),
                [n.session for n in unproven], all(n.reads for n in unproven))
        if not ours and not some:
            return None
        if n == 0:
            _say(lease_messages.waits_for_earlier(programs))
        if n < LEFT_POLLS:
            _sleep(LEFT_POLL_S)
    if some:
        left = max(n.since for n in some) + REFUSES_S - time.time()
        return messages.some_jlink_runs(math.ceil(max(left, 1.0) / 60)) + lease_messages.if_another(
            way_out(probe_names(guard), [n.run_id for n in some], jlink_exe), all(n.reads for n in some))
    return lease_messages.earlier_runs(
        programs, all(n.reads for n in ours), may_end, next(map(_log, filter(_log, ours)), None),
        any(map(_named_jlink, programs)))


def _log(note: Note) -> str | None:
    """The output of a J-Link that nobody may stop."""
    return str(Path(note.session) / "stdout.log") if note.session else None


def way_out(names: Names, sessions: list[str], jlink_exe: str | None) -> str:
    """`ended_command`, which must use the same J-Link program, for example a wrapper of `--jlink`."""
    return lease_messages.ended_command(names, sessions, None if _found_again(jlink_exe) else jlink_exe)


def _found_again(jlink_exe: str | None) -> bool:
    """tan finds this program by its own search, also in another terminal: `TAN_JLINK` can be missing
    there, and a virtualenv of the project is skipped."""
    if not jlink_exe or os.environ.get(ENV_OVERRIDE) or is_venv_bin(os.path.dirname(jlink_exe)):
        return False
    usual = jlink_runner.find_jlink(None, None)
    return usual is not None and usual.path == jlink_exe


def west_runs() -> Note | None:
    """The note of a `west flash` whose J-Link runs, or can run, through any probe."""
    return next((n for n in _all() if n.session and not n.reads and not n.ended
                 and jd.session_runs(n.session) is not jd.Runs.NO), None)


def of_id(wanted: str) -> Note | None:
    """The note that `still_run` offered under this ID. One that writes only when it is of a `west flash`."""
    return next((n for n in _all() if (n.reads or n.session) and lease_messages.ended_id(n.run_id) == wanted
                 and (n.refuses or n.unproven)), None)


def set_ended(note: Note, jlink_exe: str | None) -> str | None:
    """The user says that its J-Link has ended. The refusal when tan sees it. Nobody saw when it ended, so
    the next command still waits for the probe."""
    runs, programs = _runs(note, jlink_exe)
    if runs is Runs.YES:
        return lease_messages.earlier_runs(
            programs, note.reads, all(_is_jlink(p, note) for p in programs), _log(note),
            any(map(_named_jlink, programs)))
    if not note.reads and jlink_running.running(jlink_exe):
        return lease_messages.write_perhaps_runs(note.session)
    _write(replace(note, ended=True, at=time.time()))
    if (now := _read(note.path)) is None or not now.ended:
        raise backup.StoreError(f"cannot write {note.path}")
    return None


#: The notes that this tan has waited for and that must stay: `(run_id, at)`.
_waited: set[tuple[str, float]] = set()


def rest(guard: Any, jlink_exe: str | None = None) -> bool:
    """After a J-Link without a clean end: wait until the probe stays on USB. `False`: it did not.
    Without such a note there is no wait. A program of that J-Link that still runs changes nothing: the
    probe can restart all the same, and `still_run` is for the program."""
    notes = [(n, _runs(n, jlink_exe)[0]) for n in _of(probe_names(guard))]
    count = [n for n, _ in notes if n.fresh and (n.run_id, n.at) not in _waited]
    if count:
        _say(messages.WAITS_FOR_PROBE if any(n.broken for n in count) else messages.WAITS_AFTER_UNSEEN)
        # Nobody knows when a J-Link without a seen end has ended: perhaps just now.
        since = min(max(0.0, time.time() - n.at) if n.ended else 0.0 for n in count)
        if not jlink_runner.wait_until_stable(guard, since):
            return False
    for note, runs in notes:
        if runs is not Runs.YES and (
                note.ended or runs is Runs.NO or not (note.refuses or note.unproven)) and (
                not note.last_path or probe_names(guard)[1] in (None, note.last_path)):
            _drop(note)
        else:  # its J-Link, or a program of it, may still run
            _waited.add((note.run_id, note.at))
    return True


def _say(text: str) -> None:
    # The terminal may be closed.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)


# ── for `jlink_runner` ──────────────────────────────────────────────────────


class Session:
    """The note of one J-Link session of another command. It is there before the start, so also when
    tan is killed. A normal end removes it."""

    def __init__(self, names: Names, script: str, jlink_exe: str, opens_probe: bool = True) -> None:
        self.marker = pt.new_marker()
        (run_id,) = self.marker.values()
        self._exe, self._opens_probe = jlink_exe, opens_probe
        #: the program was started
        self.begun = False
        self.note = _new(run_id, names, False, not WRITES.search(script))
        if opens_probe:
            _write(self.note)

    def started(self, pid: int) -> None:
        self.begun = True
        if self._opens_probe:
            self.note = _with_program(self.note, pid, self._exe)

    def ended(self, out: Any) -> str | None:
        """`out`: `jlink_process.Spawned`. The ID of the note when it stays."""
        silent = out.returncode == 0 and not out.stdout.strip() and not out.stderr.strip()
        if not out.started or out.stopped and not _broken(out) and (
                silent or ended_cleanly(out.stdout, out.stderr, out.returncode)):
            _remove(self.note.path)
            return None
        _write(replace(self.note, ended=out.stopped, at=time.time(),
                       broken=out.stopped and _broken(out)))
        _remove_old()
        return self.note.run_id


def _with_program(note: Note, pid: int, jlink_exe: str | None) -> Note:
    """`note` with the program that tan has just started, also in its file."""
    if start := jlink_program.started_at(pid):
        note = replace(note, pid=pid, start=start,
                       direct=jlink_exe is not None and is_jlink_itself(jlink_exe))
        _write(note)
    return note


def forget(run_ids: Iterable[str]) -> None:
    """The runner has waited for the probe itself."""
    if (folder := _store()) is not None:
        for run_id in run_ids:
            _remove(folder / f"{run_id}.json")
