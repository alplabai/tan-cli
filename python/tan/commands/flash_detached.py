# SPDX-License-Identifier: Apache-2.0
"""The one J-Link session of `tan flash` that writes the MRAM (tan-cli#1731), for Flow D and
`--raw`. `jlink_detached` starts it: once, without a time limit, and so that it goes on when tan
ends. Every other session is one of `flash_jlink`.

- The record of the write (`flash_backup.Record.session`) names the session folder before J-Link
  starts. So a later tan knows whether this J-Link still runs (`flash_old_records`).
- At the end, the record forgets the folder, and the folder is deleted. Without a proven end, both
  stay: J-Link may still use the files.
- The first Ctrl-C and SIGTERM or SIGHUP let tan wait for the end of the write. After SIGTERM or
  SIGHUP, tan starts no further session or entry (`messages.STOP_SIGNAL`)."""
from __future__ import annotations

import codecs
import contextlib
import shutil
import signal
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped, jlink_notes
from tan.commands import jlink_detached as jd
from tan.commands.flash_sessions import judge, known_chip
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core.flash_backup import StoreError
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_crash import crashed
from tan.core.jlink_ending import ended_cleanly

#: After an end that only J-Link's last line shows, J-Link may still be closing the probe.
CLOSING_S = 2.0
_FOLDER = "jlink-sessions"
#: Its name in `data.connection`.
SESSION = "MRAM write"
#: No tan needs this long between the last change in a session folder and its use of it.
MIN_AGE_S = 3600.0


@dataclass
class WriteOutcome(fc._Outcome):
    """`ended`: whether J-Link has ended, from the session itself instead of only its output.
    `None`: it was never started."""

    ended: bool | None = None
    #: the first error of tan while it looked at J-Link
    look_error: str | None = None
    #: `flash_cmd._now()` when tan saw the end of J-Link, before the wait of `CLOSING_S`. The program
    #: on the board already runs then, and its uptime is compared with this moment.
    ended_at: float | None = None


def execute(plan: FlashPlan, sectors: Any, folder: str | None) -> WriteOutcome:
    """Run the write session of `plan`, whose record is saved. `sectors`: the `SectorGuard` of the
    entry. `folder`: where the old data is. A second Ctrl-C raises `KeyboardInterrupt`."""
    ctx, exe, guard = sectors.ctx, sectors.jlink_exe, sectors.probe
    if exe is None:
        return _not_started(ctx, fc._NO_TRUSTED_JLINK)
    if not jlink_notes.rest(guard, exe):
        return _not_started(ctx, messages.probe_not_stable())
    if guard is not None:
        guard.before = SESSION
        refusal = fc._probe_guard_refusal(guard, exe, None, ctx.workspace)
        if refusal is not None:
            return WriteOutcome(success=False, stderr=refusal, captured=ctx.capture)
    try:
        ticket = jd.open_session(
            sectors.store.parent / _FOLDER, plan.jlink_script or "", options(plan.argv))
    except (OSError, ValueError) as err:
        return _not_started(ctx, f"could not write the J-Link Commander script: {err}")
    ticket.argv[:-1] = plan.argv  # the same options, in the order that `plan` shows
    ticket.env, ticket.cwd = dict(guard.env() or {}) if guard is not None else {}, ctx.workspace
    try:
        sectors.note_session(str(ticket.folder))
    except StoreError as err:
        ticket.close()
        _remove(ticket.folder)
        return _not_started(ctx, f"could not note the session in the flash backup: {err}")
    flash_stopped.write_starts(folder, str(ticket.folder / "stdout.log"))
    result = jd.run_write(ticket, exe, None if ctx.capture else Follow(ticket.folder).show)
    outcome = _finished(result, sectors)
    # A write is never repeated. The next try of a flash whose old data had changed gets the next
    # number, because the session before it wrote nothing.
    ctx.sessions.add(
        SESSION, js.Kind.MRAM_WRITE, outcome, judge(outcome, known_chip(sectors.report["jlink"])),
        plan.jlink_script or "", ctx.build_root)
    return outcome


def options(argv: Sequence[str]) -> list[str]:
    """What `open_session` checks: `argv` of a `FlashPlan` without the program, `-NoGui 1` and the
    option of the script, which it adds itself."""
    pairs = list(zip(argv[1:-1:2], argv[2:-1:2]))
    return [text for pair in pairs if pair != ("-NoGui", "1") for text in pair]


def _not_started(ctx: Any, why: str) -> WriteOutcome:
    return WriteOutcome(success=False, stderr=why, captured=ctx.capture, started=False)


def _finished(result: jd.WriteResult, sectors: Any) -> WriteOutcome:
    ended_at = fc._now() if result.end is jd.End.ENDED else None
    ctx, entry_id = sectors.ctx, sectors.entry_id
    flash_stopped.write_session(result.end, result.pid)
    flash_stopped.heard(result.signals)
    told = next((n for n in result.signals if n != signal.SIGINT), None)
    sectors.report.setdefault("jlink", {})["session"] = {
        "folder": str(result.folder), "pid": result.pid, "end": str(result.end),
        "survivesParent": result.survives_parent,
        **({"signal": signal.Signals(told).name} if told is not None else {}),
        **({"lookError": result.look_error} if result.look_error else {})}
    if signal.SIGINT in result.signals:
        ctx.ctrl_c_in.append(entry_id)
    if result.end is jd.End.STILL_RUNNING:
        flash_stopped.leave_note()
        raise KeyboardInterrupt
    if told is not None:
        ctx.stopped_by.append((entry_id, messages.STOP_SIGNAL))
    if result.end is jd.End.UNPROVEN:
        if result.look_error:
            _say(messages.look_failed(result.look_error))
    else:
        if result.end is jd.End.ENDED and not ended_cleanly(
                result.stdout, result.stderr, result.returncode):
            # Before the record forgets the session: tan can be stopped in between.
            jlink_notes.left_early(jlink_notes.probe_names(sectors.probe), broken=(
                result.returncode is not None and crashed(result.returncode)))
        if result.by_output and told is None:
            time.sleep(CLOSING_S)
        # Only now: when tan is stopped before this, the folder still shows that J-Link has ended.
        sectors.forget_session(str(result.folder))
    if result.end is jd.End.NOT_STARTED:
        return _not_started(ctx, f"could not spawn: {result.error}")
    return WriteOutcome(
        success=result.returncode == 0, stdout=result.stdout, stderr=result.stderr,
        returncode=-1 if result.returncode is None else result.returncode, captured=ctx.capture,
        ended=result.end is jd.End.ENDED, look_error=result.look_error, ended_at=ended_at)


# ── the folders ─────────────────────────────────────────────────────────────


def _remove(folder: str | Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def delete_ended(store: Path, named: Iterable[str | None]) -> None:
    """Delete the session folders that a stopped tan left: J-Link has provably ended, or never
    started. Not the folders in `named`: a record still needs them. And not a young one: another
    tan, with another probe, may be about to name it or to read it."""
    keep = {Path(name) for name in named if name}
    with contextlib.suppress(OSError):
        for folder in (store.parent / _FOLDER).glob("jlink-*"):
            if (folder not in keep and time.time() - folder.stat().st_mtime > MIN_AGE_S
                    and (jd.session_runs(folder) is jd.Runs.NO
                         or not (folder / "started").exists())):
                _remove(folder)


def folders(store: Path) -> list[str]:
    """Every session folder."""
    return sorted(str(folder) for folder in (store.parent / _FOLDER).glob("jlink-*"))


def output_of(folder: str | Path) -> tuple[str, str]:
    """J-Link's stdout and stderr in the session `folder`."""
    return jd._text(Path(folder), "stdout.log"), jd._text(Path(folder), "stderr.log")


class Follow:
    """Shows J-Link's output while it grows, in text mode."""

    def __init__(self, folder: Path) -> None:
        self._files = [
            (folder / name, codecs.getincrementaldecoder("utf-8")("replace"), [0])
            for name in ("stdout.log", "stderr.log")]

    def show(self) -> None:
        for path, decoder, at in self._files:
            with contextlib.suppress(OSError):
                with open(path, "rb") as fh:
                    fh.seek(at[0])
                    data = fh.read()
                at[0] += len(data)
                if text := decoder.decode(data).replace("\r\n", "\n"):
                    _print(text)


def _print(text: str) -> None:
    """A Windows console may not know every character. Then `?` stands for it."""
    try:
        print(text, end="", file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        known = sys.stderr.encoding or "ascii"
        print(text.encode(known, "replace").decode(known), end="", file=sys.stderr, flush=True)


def _say(text: str) -> None:
    # A closed terminal must not hide the result.
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)
