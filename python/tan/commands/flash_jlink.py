# SPDX-License-Identifier: Apache-2.0
"""The J-Link sessions of `tan flash` that only read (tan-cli#1693): the list of the probes, the chip ID
check, the halt check, the boot list, the read-backs and the boot check. The write is in
`flash_detached`, and the repeats are in `flash_read_session`.

Usually such a J-Link ends with tan: at the time limit, or when a signal ends tan, `jlink_process` stops
it with every program that it started here. One that is left behind would block the probe.

After a write of this run that is not proven good, that could reset a chip with an incomplete program. So
a read session then starts like a write (`jlink_detached`), and tan never stops it. Its note names its
folder, so the next command finds it (`jlink_notes`). It has no record: it is no write."""
from __future__ import annotations

import signal
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_detached, flash_stopped, jlink_notes, jlink_process
from tan.commands import jlink_detached as jd
from tan.core import jlink_session as js
from tan.core.jlink_read_script import refuse_others


@dataclass
class ReadOutcome(fc._Outcome):
    #: whether J-Link has ended, when the session itself shows it and not only its output
    ended: bool | None = None
    #: `False`: tan could not stop all of it
    stopped: bool = True
    #: the first error of tan while it looked at J-Link
    look_error: str | None = None
    #: the signals that tan got while it waited for a J-Link that it must not stop
    signals: tuple[int, ...] = ()
    #: `stopped` rests on a complete look at the programs on this PC
    certain: bool = True


def run(
    argv: Sequence[str], script: str, timeout: float, exe: str, guard: Any = None,
    cwd: str | None = None, *, listing: bool = False, script_prefix: str = "tan-flash-",
) -> ReadOutcome:
    """One session. `ValueError`: `script` has a command that a read session does not need. `listing`:
    it does not touch the board, and leaves no note unless tan must not stop it."""
    refuse_others(script)
    env = dict(guard.env() or {}) if guard is not None else {}
    if flash_stopped.in_doubt():
        return _apart(argv, script, timeout, exe, guard, cwd, env)

    def one(marker: dict[str, str], started: Callable[[int], None] | None = None) -> ReadOutcome:
        return start(argv, script, timeout, exe, cwd, extra_env={**env, **marker},
                     script_prefix=script_prefix, started=started)

    try:
        return one({}) if listing else jlink_notes.noted(guard, one, exe)
    except (KeyboardInterrupt, SystemExit) as err:
        if (cut := getattr(err, "jlink_output", None)) is not None:
            flash_stopped.say(js.interrupted(js.Kind.READ, cut.stopped, cut.certain))
        if isinstance(err, SystemExit):
            flash_stopped.end_by(err)
        raise


def start(
    argv: Sequence[str], script: str, timeout: float, exe: str, cwd: str | None = None, *,
    extra_env: dict[str, str] | None = None, script_prefix: str = "tan-flash-",
    started: Callable[[int], None] | None = None,
) -> ReadOutcome:
    """The one start of a J-Link that ends with tan."""
    out = jlink_process.spawn(
        argv, script, timeout, exe, extra_env=extra_env, script_prefix=script_prefix, cwd=cwd,
        listener=jlink_process.Listener(started) if started is not None else None)
    if out.timed_out:
        flash_stopped.say(f"J-Link did not end within {timeout:.0f}s, so " + (
            f"tan stopped it and every program that it had started on this PC. {js.MAY_BE_RESET}"
            if out.stopped and out.certain else
            "tan tried to stop it, but a part of it may still run and hold the probe."))
    return ReadOutcome(
        out.success, out.stdout, out.stderr, out.returncode, captured=True, started=out.started,
        timed_out=out.timed_out, stopped=out.stopped, certain=out.certain)


def _apart(
    argv: Sequence[str], script: str, timeout: float, exe: str, guard: Any, cwd: str | None,
    env: dict[str, str],
) -> ReadOutcome:
    """A session that tan never stops. The first Ctrl-C waits for it and the second one ends only tan. At
    the time limit tan stops waiting."""
    try:
        ticket = jd.open_session(
            jlink_notes.reads_folder(), script, flash_detached.options(argv))
    except (OSError, ValueError) as err:
        return ReadOutcome(
            False, stderr=f"could not write the J-Link Commander script: {err}", captured=True,
            started=False)
    ticket.argv[:-1] = argv
    ticket.env, ticket.cwd = env, cwd
    note = jlink_notes.apart(guard, ticket)
    result = jd.run_read(ticket, exe, timeout, flash_stopped.had_ctrl_c())
    over = result.end in (jd.End.ENDED, jd.End.NOT_STARTED)
    flash_stopped.heard(result.signals, over)
    late = result.end is jd.End.STILL_RUNNING
    said = f"could not spawn: {result.error}" if result.end is jd.End.NOT_STARTED else result.stderr
    if late:
        said = f"{said.rstrip()}\ntan stopped waiting after {timeout:.0f}s, and J-Link goes on".lstrip()
    outcome = ReadOutcome(
        result.returncode == 0, result.stdout, said,
        -1 if result.returncode is None else result.returncode, captured=True,
        started=result.end is not jd.End.NOT_STARTED, timed_out=late,
        ended=over, look_error=result.look_error, signals=result.signals)
    jlink_notes.apart_ended(note, outcome)
    if late and result.signals.count(signal.SIGINT) > 1:
        flash_stopped.leave_note()
        raise KeyboardInterrupt
    if result.by_output:  # it may still be closing the probe
        time.sleep(flash_detached.CLOSING_S)
    return outcome
