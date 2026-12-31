# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` says when a signal ends it (tan-cli#1731).

During the write session, `flash_detached` handles the signals, and `flash_jlink` during a read session
after a write that is not proven good: tan waits for the end of J-Link (`heard`). This is for the rest of
the time: tan ends at once, as without this module, and says in a few words what happened to the flash. Only
when it holds the other M55 and has written nothing, it first lets that core go on (tan-cli#1825).
It says so only for the ways to flash that tell it about their write: Flow D and `--raw`. An entry of any
other kind calls `cannot_tell`, and `flash_long_write` has the signals while it writes."""
from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import replace
from typing import Any

from tan.commands.jlink_detached import End
from tan.core import flow_d_messages as messages
from tan.core import interrupt_note, long_write_messages
from tan.core.flow_d_messages import State, Write
from tan.core.other_core_messages import stopped_while_held
from tan.core.other_core_plan import Why
from tan.core.watchdog import LEFT_OFF, MAY_BE_OFF, STAYS_OFF
from tan.envelope import Issue

#: What the write of this run has done; `None` when this module does not know it. This is the only
#: place that says so, for the text on stderr and for the JSON output.
_write: Write | None = None
#: The same before the entry that writes now.
_before: Write | None = None
#: The signals of this run that did not end tan at once.
_heard: list[int] = []
#: What to say about them when they came during a write without J-Link (`flash_long_write`).
_without_jlink: str | None = None
#: That write was cut off, so the text is needed also when another signal ends tan.
_was_cut = False
#: This run switched the watchdog of the old program off, and the core has not restarted since.
_watchdog_off = False
#: A gate has proven that (`tan.core.watchdog`).
_off_is_proven = False
#: The M55 that tan holds, or left halted, and whether an earlier flash of this board is open.
_other_core: tuple[str, bool] | None = None
#: Why tan leaves that core halted although nothing was written: it was halted before this command.
_halted_before: Why | None = None
#: `_write` before the first HOLD of the entry.
_at_halt: Write | None = None
#: This command has halted that core, and `OtherCore.finish` still follows, or runs.
_gives_back = False
#: The signal that ends tan after that `finish`.
_ends_by: int | None = None


def write_starts(folder: str | None = None, log: str | None = None) -> None:
    """J-Link starts to write now. It "may write" from here until its end is proven."""
    global _write, _before
    _before, _write = _write, Write(State.MAY_WRITE, folder, None, log)


def write_session(end: End, pid: int | None) -> None:
    """What `jlink_detached` found out. Without a proven end, J-Link may still write."""
    global _write
    if end is End.NOT_STARTED:
        _write = _before
    elif _write is not None:
        _write = replace(
            _write, pid=pid, state=State.NOT_GOOD if end is End.ENDED else State.MAY_WRITE)


def watchdog(off: bool | None, earlier_open: bool, proven: bool) -> None:
    """`off`: `flash_watchdog.is_off` of the write session that has just ended. `earlier_open`: an earlier
    flash of this board is open, so no text may speak of a restart. `proven`: a gate showed CTRL = 0."""
    global _watchdog_off, _off_is_proven
    if off is not None:
        _watchdog_off, _off_is_proven = off and not earlier_open, proven


def other_core(core: str | None, earlier_open: bool = False, before: Why | None = None) -> None:
    """`core` is halted, or may be (`flash_other_core`). `None`: it goes on. `before`: `_halted_before`."""
    global _other_core, _halted_before, _gives_back
    _other_core, _halted_before = (core, earlier_open) if core else None, before
    _gives_back = False


def halts(core: str, earlier_open: bool, before: Why | None, first: bool) -> None:
    """tan sends HOLD to `core` now. `first`: of this entry."""
    global _at_halt, _gives_back
    other_core(core, earlier_open, before)
    _at_halt, _gives_back = _write if first else _at_halt, before is None


def nothing_since_halt() -> bool:
    """No write session has started since the first HOLD of this entry, or it is shown that it wrote nothing. Both
    are `None` after an earlier entry of another kind (`cannot_tell`)."""
    return _write is _at_halt


def judged(outcome: Any, verdict: Any) -> None:
    """The verdict about the write (`flash_write_guard.judge_write`)."""
    if _write is None or _write.state is not State.NOT_GOOD:
        return
    if verdict.facts.get("written") == "nothing":
        if not verdict.old_data_changed:
            wrote_nothing()  # else only a second read shows it (`flash_sector_guard`)
    elif outcome.success and verdict.problem is None:
        write_is_there()


def wrote_nothing() -> None:
    """It is shown that the last write session wrote nothing."""
    write_session(End.NOT_STARTED, None)


def write_is_there() -> None:
    """J-Link reported a good write, or tan read all the new data on the board."""
    global _write
    if _write is not None and _write.state is State.NOT_GOOD:
        _write = replace(_write, state=State.WRITTEN)


def board_differs() -> None:
    """A write that J-Link calls good is not proven good after all: tan read other data on the board, or
    another check of it failed."""
    global _write
    if _write is not None and _write.state in (State.WRITTEN, State.UNCLEAR):
        _write = replace(_write, state=State.NOT_GOOD)


def read_again(answer: bool = False) -> None:
    """After a write that J-Link calls good, only a read with a halted core can say whether the board
    has the new data. `answer`: such a read found it."""
    global _write
    before, after = (State.UNCLEAR, State.WRITTEN) if answer else (State.WRITTEN, State.UNCLEAR)
    if _write is not None and _write.state is before:
        _write = replace(_write, state=after)


def in_doubt() -> bool:
    """This run has written, and nothing shows that the write is good."""
    return _write is not None and _write.state in (State.MAY_WRITE, State.NOT_GOOD, State.UNCLEAR)


def wrote_well() -> bool:
    """J-Link reported a good write, or tan read all of it, and nothing speaks against that."""
    return _write is not None and _write.state is State.WRITTEN


def heard(signals: Iterable[int], ended: bool = True) -> None:
    """The signals that tan got while it waited for a J-Link that it must not stop. `ended`: `False`
    when a J-Link that only reads may still run."""
    global _write
    _heard.extend(signals)
    if _write is not None:
        _write = replace(_write, read_runs=not ended)


def had_ctrl_c() -> bool:
    return signal.SIGINT in _heard


def end_if_told() -> None:
    """Before another write of the same entry: a signal that tan got while it waited for the read before
    it ends tan now, as when no J-Link runs."""
    if had_ctrl_c():
        raise KeyboardInterrupt
    for number in _heard:
        _end(number, None)


def cannot_tell() -> None:
    """A write starts whose state this module does not follow."""
    global _write
    _write = None


def told_during(signals: Iterable[int], text: str, cut: bool) -> None:
    """A signal other than Ctrl-C came during a write without J-Link. `text`: what the user must know.
    `cut`: it ended the write."""
    global _without_jlink, _was_cut
    heard(signals)
    _without_jlink, _was_cut = text, cut


def run(what: Callable[..., Any], **options: Any) -> Any:
    """`what(**options)`, the whole run. A signal that ends it leaves its text on stderr, and
    Ctrl-C also in the JSON output."""
    global _write, _watchdog_off, _without_jlink, _was_cut, _at_halt, _ends_by
    other_core(None)
    _at_halt = _ends_by = None
    _write = None if options.get("ram") or options.get("dry_run") else Write(State.NOTHING)
    _watchdog_off, _without_jlink, _was_cut = False, None, False
    _heard.clear()
    try:
        with _told():
            return what(**options)
    except KeyboardInterrupt:
        leave_note()
        raise
    except SystemExit:
        if _ends_by is not None:
            _die(_ends_by)
        if _other_core is not None and (note := _note()):
            say(note)  # SIGQUIT, or Ctrl-Break on Windows, during a session (`jlink_process`)
        raise
    finally:
        _write = None


def leave_note() -> None:
    """Ctrl-C ends tan: the text on stderr and for the JSON output, once."""
    if not interrupt_note.is_left() and (note := _note()):
        interrupt_note.leave(note)
        say(note)


def _note() -> str | None:
    if _was_cut:
        return _without_jlink
    if _write is None:
        return _still_held(None).strip() or None
    off = {State.NOTHING: LEFT_OFF, State.WRITTEN: f" {STAYS_OFF}"} if _watchdog_off else {}
    if not _off_is_proven:
        off = dict.fromkeys(off, MAY_BE_OFF)
    return messages.stopped(_write) + off.get(_write.state, "") + _still_held(_write.state)


def say_still_held() -> None:
    """An exception ends tan while it holds the other M55."""
    if text := _still_held(_write.state if _write else None):
        say(text.strip())


def _still_held(state: State | None) -> str:
    """`None`: nobody knows what was written."""
    if _other_core is None:
        return ""
    core, earlier_open = _other_core
    runs = _write is not None and _write.read_runs  # a J-Link that only reads
    return stopped_while_held(
        core, state in (State.NOTHING, State.WRITTEN) and not (earlier_open or runs), _halted_before)


@contextlib.contextmanager
def _told() -> Iterator[None]:
    """SIGTERM and SIGHUP end tan at once. While a J-Link runs that ends with tan, `jlink_process` has
    them, and `end_by` follows. An ignored one stays ignored."""
    old: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for number in (getattr(signal, n, None) for n in ("SIGTERM", "SIGHUP")):
            if number is not None and signal.getsignal(number) is signal.SIG_DFL:
                old[number] = signal.signal(number, _end)
    try:
        yield
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def _end(number: int, _frame: Any) -> None:
    """At once, or after `OtherCore.finish` when this command holds the other M55 and has written nothing: that
    lets the core go on first."""
    global _ends_by
    if _gives_back and nothing_since_halt():
        _ends_by = number
        raise SystemExit(128 + number)
    _die(number)


def _die(number: int) -> None:
    if note := _note():
        say(note)
    signal.signal(number, signal.SIG_DFL)
    os.kill(os.getpid(), number)


def end_by(err: SystemExit) -> None:
    """`err`: from `jlink_process`, which has stopped J-Link after a signal. tan ends by that signal, as
    when no J-Link runs."""
    for name in ("SIGTERM", "SIGHUP"):
        if (number := getattr(signal, name, None)) is not None and err.code == 128 + number:
            _end(number, None)


def say(text: str) -> None:
    # The terminal may be closed. AttributeError: with `2>&-` there is nothing behind `cli._TeeStderr`.
    with contextlib.suppress(AttributeError, OSError, ValueError, RuntimeError):
        print(text, file=sys.stderr, flush=True)


# ── a run that a signal ended after its write ───────────────────────────────


def end_of_run(
    entries: Iterable[Mapping[str, Any]], data: dict[str, Any], lines: list[str],
    issues: list[Issue],
) -> bool:
    """Say that a signal ended the run (`data.interrupted`). Then the run has failed."""
    name = next((
        s["signal"] for e in entries
        if "signal" in (s := (e.get("jlink") or {}).get("session") or {})), None)
    if name is None:  # not during the write, but perhaps during a read session after it
        name = next((signal.Signals(n).name for n in _heard if n != signal.SIGINT), None)
    if name is None:
        return False
    data["interrupted"] = name
    message = messages.told_to_end(name, _write or Write(State.NOT_GOOD)) if (
        _without_jlink is None) else long_write_messages.told_to_end(name, _without_jlink)
    issues.append(Issue("cli.interrupted", "error", message))
    # The line of the entry has the text already.
    lines.append(f"flash: {long_write_messages.told_to_end(name) if _was_cut else message}")
    return True


def exit_status(data: Mapping[str, Any], json_mode: bool, code: int) -> int:
    """In text mode the usual 128 + signal, as for Ctrl-C. The JSON output has only 0 to 5."""
    name = data.get("interrupted")
    return code if json_mode or name is None else 128 + int(signal.Signals[name])
