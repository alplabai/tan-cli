# SPDX-License-Identifier: Apache-2.0
"""The one place that writes J-Link transcripts (tan-cli#1693): their names, their text, and which old ones
go. There are two kinds:

* one for the whole run of a command (`create`, `append`), in `<build root>/flash-logs`, or without a
  build folder in `~/.cache/tan/probe-logs` (`run_file`). It grows with each session, so it can belong to
  a command that still runs. Only files older than a day are removed;
* one for a single session of `tan flash` (`write_whole`), in `<build root>/flash-logs`. It appears only
  when it is complete, and the oldest ones go whatever their age.

Who writes one decides what a file error means. Nothing here catches it."""
from __future__ import annotations

import os
import re
import tempfile
import time
from collections.abc import Iterator
from typing import Any

from tan.core import jlink_session as js

FOLDER = "flash-logs"
#: A file younger than this may belong to a command that still runs (`js.command_limit_s`),
#: so it is never removed.
_MIN_AGE_S = 24 * 3600.0


# ── names ───────────────────────────────────────────────────────────────────


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _stamp(now: time.struct_time | None = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", now or time.gmtime())


def run_file(name: str, build_root: str | None = None) -> str:
    """Where a command run keeps its J-Link transcript: `<build root>/flash-logs`, or without
    a build root one stable cache directory (`$XDG_CACHE_HOME/tan/probe-logs`, else
    `~/.cache/tan/probe-logs`); old files are pruned in both."""
    if build_root and os.path.isdir(build_root):
        directory = os.path.join(build_root, FOLDER)
    else:
        root = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        directory = os.path.join(root, "tan", "probe-logs")
    return os.path.join(directory, _safe(f"{name}-{_stamp()}.log"))


def session_file(
    build_root: str, method: str, entry_id: str, now: time.struct_time | None = None
) -> str:
    """`<build>/flash-logs/<method>-<core>-<UTC YYYYmmddTHHMMSSZ>.log` -- one file per session,
    never overwritten (a failed run's evidence must survive the next one)."""
    return os.path.join(
        build_root, FOLDER, f"{method}-{_safe(entry_id) or 'entry'}-{_stamp(now)}.log")


def _directory_of(path: str) -> str:
    directory = os.path.dirname(path)
    if os.path.islink(directory):
        raise OSError(f"{directory} is a symlink; not writing the transcript through it")
    os.makedirs(directory, exist_ok=True)
    return directory


def _names(path: str) -> Iterator[str]:
    """`path`, then `path` with `-1`, `-2` ... before `.log`."""
    yield path
    n = 0
    while True:
        n += 1
        yield f"{path[:-4]}-{n}.log"


# ── the text ────────────────────────────────────────────────────────────────


def of_session(label: str, script: str, out: Any, more: str = "") -> str:
    """One session in the transcript of a run."""
    return (f"## {label} script (exactly as sent)\n{js.full_script(script)}\n"
            f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n{more}")


def whole(title: str, script: str, out: Any) -> str:
    """The transcript of a single session. `script`: all of it, also its first line."""
    return (f"# {title} rc={out.returncode}\n## J-Link Commander script\n{script}\n"
            f"## stdout\n{out.stdout}\n## stderr\n{out.stderr}\n")


# ── the files ───────────────────────────────────────────────────────────────


def _write(path: str, flags: int, text: str) -> None:
    flags |= os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def append(path: str, text: str) -> None:
    _write(path, os.O_APPEND, text)


def create(path: str, text: str, keep: int) -> str:
    """Write `text` to a new file, `path` or `path` with `-1`, `-2` ... before `.log`; its
    name. The exclusive open makes sure that two runs in one second never share a file. Then the
    oldest finished transcripts of the same command beyond `keep` are removed."""
    directory = _directory_of(path)
    for final in _names(path):
        try:
            _write(final, os.O_CREAT | os.O_EXCL, text)
            break
        except FileExistsError:
            pass
    try:
        for stale in _beyond(directory, path, keep):
            if time.time() - os.path.getmtime(stale) > _MIN_AGE_S:
                os.unlink(stale)
    except OSError:
        pass  # another run may be pruning the same files
    return final


def write_whole(path: str, text: str, keep: int) -> str:
    """Write `text` to a NEW file near `path` and return its final path. Written via a
    temp file + `os.replace` in the same directory, so a symlink planted at the target
    name is replaced, never followed (tan-cli#1343 review, minor d); a symlinked log
    DIRECTORY is refused; a same-second name collision gets a `-N` suffix. Then the
    oldest transcripts for this core beyond `keep` are removed."""
    directory = _directory_of(path)
    final = next(name for name in _names(path) if not os.path.lexists(name))
    handle, tmp = tempfile.mkstemp(prefix=".tan-flash-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, final)
    except BaseException:
        _unlink(tmp)
        raise
    try:
        for stale in _beyond(directory, path, keep):
            _unlink(stale)
    except OSError:
        pass
    return final


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _beyond(directory: str, path: str, keep: int) -> list[str]:
    """The oldest files beyond `keep` with the name of `path` and another time. Matched exactly, so
    core `m55` never rotates the logs of core `m55-hp` (tan-cli#1344 review)."""
    family = re.match(r"^(.*)-\d{8}T\d{6}Z\.log$", os.path.basename(path))
    if family is None:
        return []
    own = re.compile(re.escape(family.group(1)) + r"-\d{8}T\d{6}Z(?:-\d+)?\.log")
    mine = sorted(n for n in os.listdir(directory) if own.fullmatch(n))
    return [os.path.join(directory, n) for n in mine[: max(len(mine) - keep, 0)]]
