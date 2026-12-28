# SPDX-License-Identifier: Apache-2.0
"""The wait for a program that writes a device and is not J-Link: `dd` with its decompressor,
`bmaptool`, `west flash`, CMake, `ssh` (tan-cli#1739).

tan cannot tell a slow write from a stuck one, and a write that is cut off can leave a device that does
not start. So there is no time limit: tan says now and then that the program still runs. Only a signal
ends it, and then tan says what may be incomplete, or still runs.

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
from dataclasses import dataclass, fields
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
#: For one text on stderr.
SAY_S = 1.0
#: For the last one in text mode, which is nowhere else.
LAST_SAY_S = 10.0
_STEP_S = 0.25
_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGBREAK")
_clock = time.monotonic


@dataclass
class WriteOutcome(fc._Outcome):
    """Of a write during which tan got a signal."""

    #: the signal came while a program of the write still ran
    cut: bool = False
    #: what the user must know about it
    text: str = ""


#: The one that has the signals now. A `Write` inside of it uses it.
_now: Held | None = None


class Held:
    """The signals during the writes of one entry, only noted until the end of the block. `tell` turns them
    into the end of the run. When it had none to report, one that comes after it goes to the old handlers as
    soon as they are back. When it has reported one, later ones are dropped: the run ends already. So no
    other entry starts after a signal.

    When nobody reads stderr and it is full, the first signal still ends the write, but tan can wait with its
    own end. After Ctrl-C it ends too, in text mode after about `LAST_SAY_S`. But when the output of the tool
    itself filled stderr, `_Tee` hangs there with the lock, and Ctrl-C does not end tan. After SIGTERM in text
    mode it waits with its result. A second SIGTERM ends it in both cases."""

    def __init__(self) -> None:
        self.signals: list[int] = []
        self.job: words.Job | None = None  # of the last write
        self._told = self._ctrl_c = False
        self._last: threading.Thread | None = None
        self._old: dict[int, Any] = {}

    def __enter__(self) -> Held:
        global _now
        _now = self
        if threading.current_thread() is threading.main_thread():
            for number in (getattr(signal, n, None) for n in _SIGNALS):
                # An ignored signal (`nohup`) stays ignored.
                if number is not None and signal.getsignal(number) not in (signal.SIG_IGN, None):
                    self._old[number] = signal.signal(number, self._heard)
        return self

    def __exit__(self, *_exc: Any) -> None:
        global _now
        _now = None
        # SIGINT, the first one, comes back last: its handler raises, and then the others must be back.
        for number, handler in reversed(self._old.items()):
            signal.signal(number, handler)
        if self._ctrl_c:
            if self._last is not None:
                self._last.join(LAST_SAY_S)  # another Ctrl-C ends this
            raise KeyboardInterrupt
        for number in () if self._told else dict.fromkeys(self.signals):
            signal.raise_signal(number)

    def _heard(self, number: int, _frame: Any) -> None:
        self.signals.append(number)

    def seen(self) -> None:
        """The caller has the signals from the outcome."""
        self._told = self._told or bool(self.signals)

    def tell(self, outcome: Any, ctx: Any, entry_id: str) -> Any:
        """After the write: what a signal means for the run. Ctrl-C during it ends the run after this
        block; the text is out before. After SIGTERM and SIGHUP the entry has failed and no other one
        starts, so there is a complete JSON output. tan never starts the write again."""
        if not self.signals:
            return outcome
        self._told = True
        cut = getattr(outcome, "cut", False)
        text = outcome.text if cut else words.not_cut(self.job, outcome.started)
        if any(n != signal.SIGINT for n in self.signals):
            flash_stopped.told_during(self.signals, text, cut)
            ctx.stopped_by.append((entry_id, (
                flow_d_messages.STOP_SIGNAL_GOOD if outcome.success else flow_d_messages.STOP_SIGNAL)))
        elif cut:
            interrupt_note.leave(text)
            said = _say(text)
            self._last = None if getattr(ctx, "capture", False) else said
            self._ctrl_c = True
        else:
            ctx.ctrl_c_in.append(entry_id)
        return outcome


class Write:
    """One write, also when two programs do it. `argv`: of the one that writes the device. `shown`: its
    output goes to the terminal, so a text of tan may have to begin on a new line."""

    def __init__(self, argv: Any, shown: bool) -> None:
        self.job, self._shown = words.job(argv), shown
        self._held, self._own = _now or Held(), _now is None
        self._held.job, self.signals = self.job, self._held.signals
        self.cut = False
        #: In the environment of the programs, so that tan finds those that they started (Linux).
        self.marker = pt.new_marker()
        self._procs: list[subprocess.Popen] = []
        self._found: dict[int, str | None] = {}
        self._running: list[str] = []
        self._apart: list[str] = []
        #: the program that tan waits for after the end of the one that writes, and its good end
        self._after, self._good = "", False
        self._began = _clock()
        self._next = self._began + FIRST_NOTE_S

    def __enter__(self) -> Write:
        if self._own:
            self._held.__enter__()
        return self

    def __exit__(self, kind: Any, *exc: Any) -> None:
        try:
            if kind is not None:
                self._stop()
        finally:
            if self._own:
                self._held.__exit__(kind, *exc)

    def started(self, proc: subprocess.Popen) -> subprocess.Popen:
        self._procs.append(proc)
        return proc

    def only_waits_for(self, program: str, good: bool) -> None:
        """The program that writes has ended. `good`: with code 0."""
        self._after, self._good = program, good
        self._began = _clock()
        self._next = self._began + FIRST_NOTE_S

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
                self._stop()
                # Once for both programs. The terminal shows `^C` itself.
                if not self.cut and (self._on_a_line(said and said())
                                     or self._shown and signal.SIGINT in self.signals):
                    _say("")
                self.cut = True
                return True
            if ended:
                return True
            if end is not None and _clock() >= end:
                return False
            if _clock() >= self._next:
                self._next = _clock() + NOTE_EVERY_S
                self._note(said() if said is not None else None)

    def _note(self, said: str | None) -> None:
        seconds = _clock() - self._began
        text = words.waits_for(self.job, self._after, seconds) if self._after else words.still_running(
            self.job, seconds, words.written(self.job, said or ""))
        _say(f"\n{text}" if self._on_a_line(said) else text)

    def _on_a_line(self, said: str | None) -> bool:
        """The program has left the terminal in the middle of a line, or can have."""
        return self._shown and (said is None or bool(said) and not said.endswith("\n"))

    # ── the end after a signal ──────────────────────────────────────────────

    def _stop(self) -> None:
        self._end_all()
        self._apart = pt.named(self._others(apart=True))

    def _end_all(self) -> None:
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

    def _others(self, apart: bool = False) -> list[int]:
        """What the programs started, for example the runner of `west` (Linux only). `apart`: those in
        another process group. That can be a helper of the build such as the server of `sccache`, so tan
        only names it. One that tan is ending counts until it is gone, also when it shows no marker any
        more (as in `jlink_proc_tree`)."""
        own, found = {p.pid for p in self._procs}, []
        for pid in pt.marked_pids(self.marker[pt.MARKER]) or []:
            with contextlib.suppress(OSError):
                if pid in own:
                    continue
                if (os.getpgid(pid) != os.getpgrp()) is apart:
                    found.append(pid)
                    if not apart:
                        self._found[pid] = pt.start_time(pid)
        if not apart:
            found += [p for p, start in self._found.items()
                      if p not in found and start is not None and pt.start_time(p) == start]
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
        if self._own:
            self._held.seen()
        out = WriteOutcome(**{f.name: getattr(made, f.name) for f in fields(made)}, cut=self.cut)
        if self.cut:  # also with code 0: a runner can end so after a signal
            out.text = out.stderr = words.interrupted(
                self.job, self._running, self._apart, not pt.shows_children(),
                self._after if self._good else "")
            out.success = False
        return out


def _say(text: str) -> threading.Thread | None:
    """A stderr that nobody reads must not hold tan here: the signals are only noted, so none could end it.

    The thread does not use `sys.stderr`: it would keep the lock of that one while it hangs, and Python
    crashes at its end when it cannot get it. Nothing of tan waits in the buffer of `sys.stderr`: it is
    flushed at each end of a line, and by `_Tee` after each write."""
    try:
        number = getattr(sys.stderr, "real_fileno", None) or sys.stderr.fileno
        # Without a buffer, so without a lock. For a Windows console `open` takes the writer that knows UTF-8.
        out = open(number(), "wb", buffering=0, closefd=False)  # noqa: SIM115
    except (AttributeError, OSError, ValueError):  # no real handle, as in a test
        flash_stopped.say(text)
        return None
    said = threading.Thread(
        target=_write_raw, args=(out, f"{text}\n".encode("utf-8", "backslashreplace")), daemon=True)
    try:
        said.start()
    except RuntimeError:  # no thread to be had: a text must not end a write
        return None
    said.join(SAY_S)
    return said


def _write_raw(out: Any, data: bytes) -> None:
    with contextlib.suppress(OSError, ValueError):
        while data and (done := out.write(data)):
            data = data[done:]


def _ended(proc: subprocess.Popen, limit_s: float) -> bool:
    try:
        proc.wait(timeout=limit_s)
        return True
    except subprocess.TimeoutExpired:
        return False


def one_step(outcome: Any, argv: Any, held: Held) -> Any:
    """For a write of several programs one after the other: a signal ends it also when this program had
    ended just before."""
    if not held.signals:
        return outcome
    text = words.interrupted(words.job(argv))
    return WriteOutcome(**{
        **{f.name: getattr(outcome, f.name) for f in fields(fc._Outcome)},
        "cut": True, "success": False, "text": text, "stderr": text})
