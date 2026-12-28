# SPDX-License-Identifier: Apache-2.0
"""What one J-Link start left behind on Linux and macOS, and how to stop it (tan-cli#1693).

Every start gets its own process group and, in its environment, its own `MARKER`. On Linux
`/proc` shows both, so a J-Link that a wrapper moved out of the group (`setsid`) is found
too. macOS shows only whether the group still has members.

The number of a group is free for others once its first process has been reaped and no member
is left. So the group is signalled only before tan reaps that process (`_held`). A marked
process outside the group is checked again right before its signal."""
from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable

MARKER = "TAN_JLINK_RUN_ID"
_POLL_S = 0.05


def _sees_all() -> bool:
    """`/proc` shows every process of the user: the look is complete. (Not covered: a program
    that clears its environment and leaves the group, or that runs as another user.) `/proc` must
    be the one of tan's own PID namespace. In another one (`unshare -pf` without a new `/proc`)
    its numbers belong to unrelated processes, which tan would signal."""
    try:
        return os.readlink("/proc/self") == str(os.getpid()) and os.path.isfile("/proc/self/stat")
    except OSError:
        return False


#: `False`: only the group is stopped, and tan says that it cannot tell what else still runs.
SEES_ALL = _sees_all()


def new_marker() -> dict[str, str]:
    return {MARKER: uuid.uuid4().hex}


def has_ended(fields: list[str]) -> bool:
    """`fields`: `/proc/<pid>/stat` after the name. A process is listed as ended ("Z") when its first
    thread has ended; its other threads can still use the probe."""
    return fields[:1] in (["Z"], ["X"]) and (len(fields) < 18 or int(fields[17]) <= 1)


def _stat(pid: int) -> tuple[bool, int, str, bool] | None:
    """`(runs, process group, start time, its first thread has ended)`; `None` when the process is gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            fields = fh.read().rpartition(")")[2].split()  # the name may contain `)` and spaces
        return not has_ended(fields), int(fields[2]), fields[19], fields[0] == "Z"
    except (OSError, IndexError, ValueError):
        return None


def _marked(pid: int, marker: str, first_ended: bool) -> bool:
    """`first_ended`: from `_stat`. Then Linux shows the environment only for the other threads."""
    folder = f"/proc/{pid}"
    try:
        places = [f"{folder}/task/{n}" for n in os.listdir(f"{folder}/task")] if first_ended else [folder]
    except OSError:
        return False
    for place in places:
        with contextlib.suppress(OSError):  # gone, or of another user
            with open(f"{place}/environ", "rb") as fh:
                if f"{MARKER}={marker}".encode() in fh.read().split(b"\0"):
                    return True
    return False


def marked_pids(run_id: str) -> list[int] | None:
    """The processes with this marker that run. `None`: tan cannot tell. Always empty on macOS and
    Windows, which do not show the marker."""
    if not sys.platform.startswith("linux"):
        return []
    if not SEES_ALL:
        return None
    try:
        pids = [int(n) for n in os.listdir("/proc") if n.isdigit()]
    except OSError:
        return None
    return [pid for pid in pids if (stat := _stat(pid)) is not None and stat[0]
            and _marked(pid, run_id, stat[3])]


def named(pids: Iterable[int]) -> list[str]:
    """`PID 12 (JLinkExe)` for each of them, for a message."""
    out = []
    for pid in pids:
        name = ""
        with contextlib.suppress(OSError):
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as fh:
                name = fh.read().strip()
        out.append(f"PID {pid} ({name})" if name.isprintable() and name else f"PID {pid}")
    return out


def shows_children() -> bool:
    """`marked_pids` finds what a program started."""
    return SEES_ALL and sys.platform.startswith("linux")


def start_time(pid: int) -> str | None:
    """Of a program that runs, else `None`. With the number it names one program (Linux)."""
    stat = _stat(pid)
    return stat[2] if stat is not None and stat[0] else None


def exited(pid: int) -> bool:
    """Whether tan's own child has ended, without reaping it. Needs `os.waitid`."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


class Tree:
    """The processes of one start: `proc` (its group's first process) and all below it."""

    def __init__(self, proc: subprocess.Popen, marker: str) -> None:
        self._proc, self.marker = proc, marker
        self._seen: dict[int, str] = {}

    def _held(self) -> bool:
        """tan has not reaped the first process, so the group's number is still its own."""
        return self._proc.returncode is None

    def _members(self) -> dict[int, str]:
        """PID -> start time of every process that still runs (Linux). A killed process loses its
        environment, and with it the marker, before it closes its files and its USB device. So one
        that was seen before counts until it has ended (tan-cli#1741)."""
        found = {}
        for pid in (int(n) for n in os.listdir("/proc") if n.isdigit()):
            stat = _stat(pid)
            if stat is None or not stat[0]:
                continue
            if ((self._held() and stat[1] == self._proc.pid) or self._seen.get(pid) == stat[2]
                    or _marked(pid, self.marker, stat[3])):
                found[pid] = stat[2]
        self._seen.update(found)
        return found

    def _group_answers(self) -> bool:
        """Whether the group has a member that tan may signal (macOS; an ended one does not
        count there)."""
        try:
            os.killpg(self._proc.pid, 0)
            return True
        except (ProcessLookupError, PermissionError):
            return False

    def look(self) -> None:
        """Remember what runs now, for the time after it has lost its marker (Linux)."""
        if SEES_ALL:
            self._members()

    def _signal(self, sig: int) -> None:
        self.look()
        if self._held():
            try:
                os.killpg(self._proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass  # all ended, or some run as another user: the look afterwards tells
        for pid, start in self._members().items() if SEES_ALL else ():
            stat = _stat(pid)
            if stat is None or stat[2] != start or not _marked(pid, self.marker, stat[3]):
                continue
            if self._held() and stat[1] == self._proc.pid:
                continue  # has just got it with the group
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass

    def ended(self, grace_s: float) -> bool:
        """Wait until nothing runs any more, at most `grace_s` seconds."""
        end = time.monotonic() + grace_s
        while self._members() if SEES_ALL else self._group_answers():
            if time.monotonic() >= end:
                return False
            time.sleep(_POLL_S)
        return True

    def stop(self, term_s: float, kill_s: float) -> bool:
        """Stop everything; whether nothing is known to run any more. Reaps `proc`."""
        done = False
        for sig, grace_s in ((signal.SIGTERM, term_s), (signal.SIGKILL, kill_s)):
            if not done:
                self._signal(sig)
                done = self.ended(grace_s)
        # On macOS only the look after the reaping counts: before it, the ended first process may
        # or may not answer for the group.
        return self.reap(kill_s) and (done or not SEES_ALL)

    def reap(self, grace_s: float) -> bool:
        """Reap `proc`, then look for the last time. From here on tan sends the group nothing."""
        try:
            self._proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            return False
        return self.ended(0) if SEES_ALL else self._group_gone(grace_s)

    def _group_gone(self, grace_s: float) -> bool:
        end = time.monotonic() + grace_s
        while True:
            try:
                os.killpg(self._proc.pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass  # an ended member nobody has reaped, or one of another user
            if time.monotonic() >= end:
                return False
            time.sleep(_POLL_S)
