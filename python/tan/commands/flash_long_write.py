# SPDX-License-Identifier: Apache-2.0
"""The wait for a program that writes a device and is not J-Link: `dd` with its decompressor,
`bmaptool`, `west flash`, CMake, `ssh` (tan-cli#1739).

tan cannot tell a slow write from a stuck one, and a write that is cut off can leave a device that does
not start. So there is no time limit: tan says now and then that the program still runs. Only a signal
ends it, and then tan says what may be incomplete.

A signal is only noted while the program runs. So none can hit tan between the start of a program and the
wait for it, or while tan stops it, and leave a program behind. The write of J-Link is in
`flash_detached`: that one goes on after a signal."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from typing import Any

from tan.commands import flash_cmd as fc
from tan.commands import flash_stopped
from tan.commands import jlink_proc_tree as pt
from tan.core import flow_d_messages, interrupt_note
from tan.core import long_write_messages as words

#: The first text after this time, as for J-Link, and then one each time this time is over.
FIRST_NOTE_S = 75.0
NOTE_EVERY_S = 300.0
#: Ctrl-C in a terminal reaches the program too: the time to end by itself. Then after SIGTERM, and
#: after SIGKILL. A `dd` that waits for a slow card can take longer even then.
OWN_END_S = 1.0
TERM_S = 3.0
KILL_S = 3.0
_STEP_S = 0.25
_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK")
_clock = time.monotonic


@dataclass
class WriteOutcome(fc._Outcome):
    #: the signals that tan got meanwhile
    signals: tuple[int, ...] = ()
    #: the first of them came while the program still ran
    cut: bool = False
    #: what the user must know about it
    text: str = ""


class Write:
    """One write, also when two programs do it. `argv`: of the one that writes the device. `shown`: its
    output goes to the terminal, so a text of tan may have to begin on a new line."""

    def __init__(self, argv: Any, shown: bool) -> None:
        self.job, self._shown = words.job(argv), shown
        self.signals: list[int] = []
        self.cut = False
        #: In the environment of the programs, so that tan finds those that they started (Linux).
        self.marker = pt.new_marker()
        self._procs: list[subprocess.Popen] = []
        self._running: list[str] = []
        self._old: dict[int, Any] = {}
        self._began = _clock()
        self._next = self._began + FIRST_NOTE_S

    def __enter__(self) -> Write:
        if threading.current_thread() is threading.main_thread():
            for number in (getattr(signal, n, None) for n in _SIGNALS):
                # An ignored signal (`nohup`) stays ignored.
                if number is not None and signal.getsignal(number) not in (signal.SIG_IGN, None):
                    self._old[number] = signal.signal(number, self._heard)
        return self

    def __exit__(self, kind: Any, *_exc: Any) -> None:
        try:
            if kind is not None:
                self._stop()
        finally:
            for number, handler in self._old.items():
                signal.signal(number, handler)

    def _heard(self, number: int, _frame: Any) -> None:
        self.signals.append(number)

    def started(self, proc: subprocess.Popen) -> subprocess.Popen:
        self._procs.append(proc)
        return proc

    # ── the wait ────────────────────────────────────────────────────────────

    def wait(
        self, proc: subprocess.Popen, said: Callable[[], str] | None = None,
        limit_s: float | None = None,
    ) -> bool:
        """Until `proc` has ended, by itself or because a signal came: then every program of this write
        is stopped. `said`: the end of its output so far, when tan sees it. `False`: `limit_s` is over."""
        end = None if limit_s is None else _clock() + limit_s
        while True:
            ended = _ended(proc, _STEP_S)
            # Before `ended`: Ctrl-C in a terminal ends the program at the same moment.
            if self.signals:
                self.cut = True
                self._stop()
                return True
            if ended:
                return True
            if end is not None and _clock() >= end:
                return False
            if _clock() >= self._next:
                self._next = _clock() + NOTE_EVERY_S
                self._note(said() if said is not None else None)

    def _note(self, said: str | None) -> None:
        text = words.still_running(
            self.job, _clock() - self._began, words.written(self.job, said or ""))
        on_a_line = self._shown and (said is None or bool(said) and not said.endswith("\n"))
        flash_stopped.say(f"\n{text}" if on_a_line else text)

    # ── the end after a signal ──────────────────────────────────────────────

    def _stop(self) -> None:
        if self.signals and self.signals[0] == signal.SIGINT and self._gone(OWN_END_S):
            return
        for kill, limit_s in ((False, TERM_S), (True, KILL_S)):
            self._send(kill)
            if self._gone(limit_s, last=kill):
                return
        self._running = [
            f"{os.path.basename(p.args[0])} (PID {p.pid})" for p in self._procs if p.poll() is None
        ] + pt.named(self._others())

    def _gone(self, limit_s: float, last: bool = False) -> bool:
        """Whether all have ended. Another signal shortens the wait, but not the last one."""
        end, before = _clock() + limit_s, len(self.signals)
        while any(p.poll() is None for p in self._procs) or self._others():
            if _clock() >= end or (not last and len(self.signals) > before):
                return False
            time.sleep(0.05)
        return True

    def _others(self) -> list[int]:
        """What the programs started, for example the runner of `west` (Linux only). A helper that has
        separated itself, such as the server of `sccache`, does not belong to the write."""
        if os.name == "nt":
            return []
        own, found = {p.pid for p in self._procs}, []
        for pid in pt.marked_pids(self.marker[pt.MARKER]) or []:
            with contextlib.suppress(OSError):
                if pid not in own and os.getpgid(pid) == os.getpgrp():
                    found.append(pid)
        return found

    def _send(self, kill: bool) -> None:
        for proc in self._procs:
            with contextlib.suppress(OSError, ValueError):
                if proc.poll() is not None:
                    continue
                if os.name == "nt":
                    from tan.commands.jlink_process import _kill_tree_windows  # noqa: PLC0415

                    _kill_tree_windows(proc)  # `terminate` would leave its children
                elif kill:
                    proc.kill()
                else:
                    proc.terminate()
        for pid in self._others():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL if kill else signal.SIGTERM)

    def outcome(self, made: fc._Outcome) -> fc._Outcome:
        """`made`, or what a signal made of it."""
        if not self.signals:
            return made
        out = WriteOutcome(
            **{f.name: getattr(made, f.name) for f in fields(made)}, signals=tuple(self.signals),
            cut=self.cut, text=words.ended_before(self.job))
        if self.cut:  # also with code 0: `west` ends with 0 after a Ctrl-C
            out.text = out.stderr = words.interrupted(self.job, self._running)
            out.success = False
        return out


def _ended(proc: subprocess.Popen, limit_s: float) -> bool:
    try:
        proc.wait(timeout=limit_s)
        return True
    except subprocess.TimeoutExpired:
        return False


def one_step(outcome: Any, argv: Any) -> Any:
    """For a write of several programs one after the other: a signal ends it also when this program had
    ended just before."""
    if not getattr(outcome, "signals", ()):
        return outcome
    text = words.interrupted(words.job(argv))
    return replace(outcome, cut=True, success=False, text=text, stderr=text)


def settled(outcome: Any, ctx: Any, entry_id: str) -> Any:
    """After the write, and after everything that must follow it: what a signal means for the run. Ctrl-C
    ends it. After SIGTERM and SIGHUP the entry has failed and no other one starts, so there is a complete
    JSON output. tan never starts the write again."""
    signals = getattr(outcome, "signals", ())
    if not signals:
        return outcome
    if any(n != signal.SIGINT for n in signals):
        flash_stopped.told_during(signals, outcome.text)
        ctx.stopped_by.append((entry_id, flow_d_messages.STOP_SIGNAL))
        return outcome
    if not outcome.cut:
        ctx.ctrl_c_in.append(entry_id)
        return outcome
    interrupt_note.leave(outcome.text)
    # On a terminal, `^C` or a progress line is there. The stderr of a JSON run has no `isatty`.
    terminal = getattr(sys.stderr, "isatty", None)
    flash_stopped.say(f"\n{outcome.text}" if terminal is not None and terminal() else outcome.text)
    raise KeyboardInterrupt
