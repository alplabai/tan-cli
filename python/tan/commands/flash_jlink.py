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

import contextlib
import signal
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_detached, flash_stopped, jlink_notes, jlink_process
from tan.commands import jlink_detached as jd
from tan.core import jlink_session as js
from tan.core.jlink_probe import urb_count
from tan.core.jlink_read_script import Only, refuse_others
from tan.core.jlink_stop_messages import interrupted

#: After this time, tan says what it waits for. A good list took at most 3.6 s in 400 trials.
SAYS_AFTER_S = 10.0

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
    #: tan stopped it because it showed no sign of the board (`HangWatch`). Then `timed_out` too.
    hung: bool = False
    #: and nothing used the probe on USB just before that
    idle: bool = False
    #: tan stopped it, or a part of it that was left behind
    killed: bool = False
    #: what J-Link got: `_pinned` can add a line
    script: str | None = None


def sent(outcome: Any, script: str) -> Any:
    outcome.script = script
    return outcome


def _pinned(script: str, guard: Any) -> str:
    """`script`, with the serial number of the probe that the list before it showed, when nothing chose
    one: the system may not show tan the USB devices. Only then does J-Link's output prove that a
    crash came before the board (`jlink_crash`). `verify_listing` has seen that it names one probe."""
    seen = getattr(guard, "serial_seen", None)
    return f"SelectEmuBySN {seen}\n{script}" if seen and "SelectEmuBySN " not in script else script


def _watch(script: str, guard: Any) -> jlink_process.HangWatch | None:
    """For a session that opens the board, as in `jlink_runner`."""
    path = getattr(getattr(guard, "selection", None), "usb_path", None)
    return jlink_process.HangWatch(
        js.HANG_LIMIT_S, lambda: urb_count(path) if path else None) if js.connects(script) else None


def run(
    argv: Sequence[str], script: str, timeout: float, exe: str, guard: Any = None,
    cwd: str | None = None, *, listing: bool = False, script_prefix: str = "tan-flash-",
    only: Only = Only.READS,
) -> ReadOutcome:
    """One session. `ValueError`: `script` has a command that `only` does not need. `listing`:
    it does not touch the board, and leaves no note unless tan must not stop it."""
    script = script if listing else _pinned(script, guard)
    refuse_others(script, only=only)
    env = dict(guard.env() or {}) if guard is not None else {}
    what = "which lists the probes. A try takes" if listing else (
        f"in the {getattr(guard, 'before', None) or 'session that only reads'}. It takes")
    with _says_after(f"tan waits for J-Link, {what} at most {timeout:.0f} s."):
        return _run(argv, script, timeout, exe, guard, cwd, env, listing, script_prefix)


@contextlib.contextmanager
def _says_after(text: str) -> Iterator[None]:
    timer = threading.Timer(SAYS_AFTER_S, flash_stopped.say, (text,))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _run(
    argv: Sequence[str], script: str, timeout: float, exe: str, guard: Any, cwd: str | None,
    env: dict[str, str], listing: bool, script_prefix: str,
) -> ReadOutcome:
    if flash_stopped.in_doubt():
        return sent(_apart(argv, script, timeout, exe, guard, cwd, env), script)

    def one(marker: dict[str, str], started: Callable[[int], None] | None = None) -> ReadOutcome:
        return start(argv, script, timeout, exe, cwd, extra_env={**env, **marker},
                     script_prefix=script_prefix, started=started, watch=_watch(script, guard))

    try:
        return sent(one({}) if listing else jlink_notes.noted(guard, one, exe), script)
    except (KeyboardInterrupt, SystemExit) as err:
        if (cut := getattr(err, "jlink_output", None)) is not None:
            # The list and the chip ID check read no data: nobody measured what stopping them does.
            kind = js.Kind.READ if js.connects(script) else js.Kind.IDENTIFY
            flash_stopped.say(interrupted(kind, cut.stopped, cut.certain, cut.cut))
        if isinstance(err, SystemExit):
            flash_stopped.end_by(err)
        raise


def start(
    argv: Sequence[str], script: str, timeout: float, exe: str, cwd: str | None = None, *,
    extra_env: dict[str, str] | None = None, script_prefix: str = "tan-flash-",
    started: Callable[[int], None] | None = None, watch: jlink_process.HangWatch | None = None,
) -> ReadOutcome:
    """The one start of a J-Link that ends with tan."""
    out = jlink_process.spawn(
        argv, script, timeout, exe, extra_env=extra_env, script_prefix=script_prefix, cwd=cwd,
        listener=jlink_process.Listener(started) if started is not None else None, watch=watch)
    if out.timed_out or out.hung:
        why = (f"J-Link printed nothing for {out.limit_s:.0f}s and showed no sign of the board" if (
            out.hung) else f"J-Link did not end within {timeout:.0f}s")
        reset = js.PROBABLY_RESET if js.connects(script) and not out.hung else js.MAY_BE_RESET
        flash_stopped.say(f"{why}, so " + (
            f"tan stopped it and every program that it had started on this PC. {reset}"
            if out.stopped and out.certain else
            "tan tried to stop it, but a part of it may still run and hold the probe."))
    return ReadOutcome(
        out.success, out.stdout, out.stderr, out.returncode, captured=True, started=out.started,
        timed_out=out.timed_out or out.hung, stopped=out.stopped, certain=out.certain, hung=out.hung,
        idle=out.idle, killed=out.killed)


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
