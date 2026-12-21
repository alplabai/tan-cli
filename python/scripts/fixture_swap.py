# SPDX-License-Identifier: Apache-2.0
"""Replace a fixture directory as a whole, or not at all (tan-cli#1652).

`capture_planner_oracle.py` used to delete `emits/` and then write the new one.
Under a syncing folder on Windows (OneDrive) that delete fails part-way with
`WinError 5`, which leaves a mixture of two captures. Here the new content is
written completely to a sibling directory and swapped in with two renames.

Neither Windows nor POSIX has a portable single-step exchange of two
directories, so there is a moment between the renames when nothing is at the
target. A failure there is rolled back. If the process is killed there, or the
rollback fails too, both captures are still complete in the sibling
directories and the next run puts the previous one back (`recover`).
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path

#: Seconds between attempts. A sync client normally lets go of a file within a
#: second or two; the total (about 6 s) bounds the wait when it does not.
RETRY_DELAYS = (0.2, 0.4, 0.8, 1.6, 3.2)

#: The file whose presence says a directory holds a complete capture. It is
#: removed FIRST from a directory about to be deleted, so that an interrupted
#: delete can never be mistaken for something to restore.
MARKER = "PROVENANCE.txt"


def _retry(action: Callable[[], object], retry_on: type[OSError]) -> None:
    for delay in RETRY_DELAYS:
        try:
            action()
            return
        except FileNotFoundError:
            raise  # waiting does not bring a missing path back
        except retry_on:
            time.sleep(delay)
    action()


def _clear_read_only(func, path, exc: BaseException) -> None:
    """`shutil.rmtree` error handler: make ``path`` writable and try it again."""
    if isinstance(exc, FileNotFoundError):
        return
    if func not in (os.unlink, os.rmdir):
        raise exc
    os.chmod(path, os.lstat(path).st_mode | stat.S_IRWXU)
    func(path)


def delete_tree(path: Path) -> None:
    """Delete ``path``, retrying for a bounded time. Raises when it stays locked."""

    def attempt() -> None:
        marker = path / MARKER
        if marker.exists():
            os.chmod(marker, stat.S_IREAD | stat.S_IWRITE)
            marker.unlink()
        if path.exists():
            shutil.rmtree(path, onexc=_clear_read_only)

    _retry(attempt, OSError)


def _rename(source: Path, target: Path) -> None:
    _retry(lambda: os.rename(source, target), PermissionError)


class FixtureSwap:
    """One replacement of the directory ``out``.

    Call `recover`, `stage`, write into `staged`, then `commit`. After any
    exception, `abandon` cleans up and `describe` says what is on disk.
    """

    def __init__(self, out: Path) -> None:
        self.out = out.resolve()
        self.staged = self.out.with_name(f".{self.out.name}.new")
        self.previous = self.out.with_name(f".{self.out.name}.old")
        self._swapping = False

    def recover(self) -> None:
        """Clear up after an earlier run that was killed or could not clean up."""
        if not self.previous.exists():
            return
        if self.out.exists():
            delete_tree(self.previous)
        elif (self.previous / MARKER).is_file():
            _rename(self.previous, self.out)
            print(f"restored the previous capture to {self.out}: an earlier run "
                  "stopped half-way through replacing it", file=sys.stderr)
        else:
            raise SystemExit(
                f"{self.out} is missing, and {self.previous} has no {MARKER}, so it "
                "may be incomplete. Restore the fixture (for the committed one: "
                f"`git restore`), delete {self.previous}, then capture again."
            )

    def stage(self, *, without: str) -> None:
        """Start `staged` as a copy of ``out``, minus its ``without`` subtree.

        Everything else is carried over because the swap replaces the whole
        directory: the hand-written synthetic boards live there, and an
        ``--out`` directory may hold files that are not this tool's.
        """
        if self.staged.exists():
            delete_tree(self.staged)
        if not self.out.exists():
            self.staged.mkdir(parents=True)
            return

        def ignore(directory: str, names: list[str]) -> list[str]:
            return [without] if Path(directory) == self.out and without in names else []

        # `copyfile`, not the default `copy2`: a read-only golden must not
        # become a read-only copy that cannot be overwritten.
        shutil.copytree(self.out, self.staged, symlinks=True, ignore=ignore,
                        copy_function=shutil.copyfile)

    def commit(self) -> None:
        """Swap `staged` in. On return the new content is complete at ``out``."""
        self._swapping = True
        try:
            if self.out.exists():
                _rename(self.out, self.previous)
            _rename(self.staged, self.out)
        except BaseException:
            if self.staged.exists() and self.previous.exists() and not self.out.exists():
                _rename(self.previous, self.out)
            raise
        if self.previous.exists():
            try:
                delete_tree(self.previous)
            except OSError as err:
                print(f"note: the new capture is complete, but the previous one could not "
                      f"be deleted ({err}). Delete {self.previous} by hand, or let the "
                      "next capture do it.", file=sys.stderr)

    def _split(self) -> bool:
        return self.previous.exists() and not self.out.exists()

    def abandon(self) -> None:
        """Drop `staged` after a failure, unless it is needed to recover."""
        if self._split() or not self.staged.exists():
            return
        self._swapping = False  # `staged` is about to go without having been swapped in
        try:
            delete_tree(self.staged)
        except OSError as err:
            print(f"note: could not delete {self.staged} ({err}); the next capture "
                  "will try again.", file=sys.stderr)

    def describe(self) -> str:
        """Which capture is on disk, read from the disk itself."""
        if self._split():
            text = f"On disk: NOTHING at {self.out}. The previous capture is at {self.previous}"
            if self._swapping:
                text += f" and the new one at {self.staged}, both complete"
            if (self.previous / MARKER).is_file():
                return f"{text}. The next capture puts the previous one back first."
            return f"{text}. Rename the one to keep to {self.out} by hand."
        if not self.out.exists():
            return f"On disk: no capture at {self.out}; there was none before this run."
        if self._swapping and not self.staged.exists():
            return f"On disk: the complete NEW capture, at {self.out}."
        return f"On disk: the PREVIOUS capture, unchanged, at {self.out}."
