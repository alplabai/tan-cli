# SPDX-License-Identifier: Apache-2.0
"""Does any J-Link Commander run on this PC (tan-cli#1712)? Asked once, only when an earlier
flash did not end properly. A J-Link on another PC, behind a wrapper, is not seen here."""
from __future__ import annotations

import csv
import io
import ntpath
import os
import subprocess
import sys

from tan.commands.jlink_proc_tree import has_ended
from tan.core.subprocess_env import spawn_env

NAMES = ("JLinkExe", "JLink", "JLink.exe", "JLinkCommander")
#: Linux keeps only this many characters of a program's name.
_COMM = 15


def running(jlink_exe: str | None = None) -> bool | None:
    """`None` when the programs cannot be listed. `jlink_exe`: also look for this name."""
    try:
        names = _windows() if os.name == "nt" else _linux() if sys.platform == "linux" else _macos()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not names:  # there is always at least tan itself
        return None
    wanted = {*NAMES, *([os.path.basename(jlink_exe)] if jlink_exe else [])}
    if os.name == "nt":
        return bool({n.lower() for n in wanted} & {n.lower() for n in names})
    return bool({n[:_COMM] for n in wanted} & {n[:_COMM] for n in names})


def _linux() -> list[str]:
    """Empty when `/proc` hides the programs of other users (`hidepid`): then process 1 is not
    there. With `hidepid=1` it is there, but reading it raises `PermissionError`."""
    pids = [n for n in os.listdir("/proc") if n.isdigit()]
    if "1" not in pids:
        return []
    names = []
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                head, _, tail = fh.read().rpartition(")")
        except (FileNotFoundError, ProcessLookupError):  # it has just ended
            continue
        if not has_ended(tail.split()):  # or ended, only not collected
            names.append(head.partition("(")[2])
    return names


def _output(argv: list[str]) -> str:
    done = subprocess.run(
        argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=True,
        env=spawn_env())
    return done.stdout.decode("utf-8", "replace")


def _macos() -> list[str]:
    lines = _output(["/bin/ps", "-Ao", "comm="]).splitlines()
    return [os.path.basename(line.strip()) for line in lines if line.strip()]


def _windows() -> list[str]:
    tool = ntpath.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "tasklist.exe")
    rows = csv.reader(io.StringIO(_output([tool, "/FO", "CSV", "/NH"])))
    return [row[0] for row in rows if len(row) > 1]
