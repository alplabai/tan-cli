# SPDX-License-Identifier: Apache-2.0
"""Replace a fixture directory as a whole, or not at all (tan-cli#1652).

`capture_planner_oracle.py` used to delete `emits/` and then write the new one.
Under a syncing folder on Windows (OneDrive) that delete fails part-way with
`WinError 5`, which leaves a mixture of two captures. Here the new content is
written completely to a sibling directory and swapped in with two renames.

There is no portable single-step exchange of two directories, so for a moment
between the renames nothing is at the target. A failure there is rolled back.
After a hard kill there, or a failed rollback, the next run puts the previous
capture back. Every state this module cannot be sure about is refused, with
the directories named: it never guesses which one to delete.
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

#: The file whose presence says a directory holds a complete capture: written
#: last into a new one, and removed first from one that is being deleted.
MARKER = "PROVENANCE.txt"


def _present(path: Path) -> bool:
    return os.path.lexists(path)  # unlike `exists`, true for a dangling link


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _refuse_link(path: Path) -> None:
    if _is_link(path):
        raise SystemExit(
            f"refusing to work through {path}: it is a symlink or junction, so its "
            "content belongs to another directory. Remove the link, then capture again."
        )


def _complete(path: Path) -> bool:
    return (path / MARKER).is_file()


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
    if func not in (os.unlink, os.rmdir) or _is_link(Path(path)):
        raise exc  # `chmod` on a link would change its target
    os.chmod(path, os.lstat(path).st_mode | stat.S_IRWXU)
    func(path)


def delete_tree(path: Path) -> None:
    """Delete ``path``, retrying for a bounded time. Raises when it stays locked."""

    def attempt() -> None:
        _refuse_link(path)
        marker = path / MARKER
        if _present(marker):
            if not _is_link(marker):
                os.chmod(marker, stat.S_IREAD | stat.S_IWRITE)
            marker.unlink()
        if _present(path):
            shutil.rmtree(path, onexc=_clear_read_only)

    _retry(attempt, OSError)


def _rename(source: Path, target: Path) -> None:
    _retry(lambda: os.rename(source, target), PermissionError)


def _copy_writable(source: str, target: str) -> None:
    """Copy content and mode, plus owner write so that it can be overwritten."""
    shutil.copyfile(source, target)
    os.chmod(target, stat.S_IMODE(os.stat(source).st_mode) | stat.S_IWUSR)


class FixtureSwap:
    """One replacement of the directory ``out``.

    Call `prepare`, `stage`, write into `staged`, `seal`, then `commit`. After
    any exception call `abandon`; `describe` says what is on disk.
    """

    def __init__(self, out: Path) -> None:
        self.out = out.resolve()
        # Names no other tool uses, because a leftover is deleted by name.
        self.staged = self.out.with_name(f".{self.out.name}.tan-capture-new")
        self.previous = self.out.with_name(f".{self.out.name}.tan-capture-old")
        self._staging = False  # `staged` was created by this run
        self._replacing: bool | None = None  # set by `commit`: was there an `out`?
        self._swapped = False  # both renames succeeded

    def prepare(self) -> None:
        """Refuse what cannot be replaced safely, and clear up after an earlier
        run that was killed or could not clean up."""
        _refuse_link(self.previous)
        _refuse_link(self.staged)
        if _present(self.previous):
            if _complete(self.out):
                delete_tree(self.previous)
            elif _present(self.out):
                raise SystemExit(
                    f"cannot tell which capture to keep: {self.out} has no {MARKER}, so it "
                    f"may be incomplete, and {self.previous} was left by an earlier run. "
                    f"Put the right one at {self.out} and delete the other, then capture again."
                )
            elif _complete(self.previous):
                _rename(self.previous, self.out)
                print(f"restored the previous capture to {self.out}: an earlier run "
                      "stopped half-way through replacing it", file=sys.stderr)
            else:
                raise SystemExit(
                    f"{self.out} is missing, and {self.previous} has no {MARKER}, so it "
                    "may be incomplete. Restore the fixture (the committed one with "
                    f"`git restore`), delete {self.previous}, then capture again."
                )
        if _complete(self.staged) and not _complete(self.out):
            raise SystemExit(
                f"{self.staged} holds a complete capture from an earlier run, and there is "
                f"no complete one at {self.out}. Rename it to {self.out} to use it, or "
                "delete it, then capture again."
            )
        for directory, folders, files in os.walk(self.out):
            for name in (*folders, *files):
                _refuse_link(Path(directory, name))

    def stage(self, *, without: str) -> None:
        """Start `staged` as a copy of ``out``, minus its ``without`` subtree
        and its `MARKER`, which `seal` writes.

        Everything else is carried over because the swap replaces the whole
        directory: the hand-written synthetic boards live there, and an
        ``--out`` directory may hold files that are not this tool's.
        """
        if _present(self.staged):
            delete_tree(self.staged)
        self._staging = True
        if not self.out.exists():
            self.staged.mkdir(parents=True)
            return

        def ignore(directory: str, names: list[str]) -> list[str]:
            return [n for n in (without, MARKER) if n in names] if Path(directory) == self.out else []

        shutil.copytree(self.out, self.staged, symlinks=True, ignore=ignore,
                        copy_function=_copy_writable)
        for directory, _, _ in os.walk(self.staged):
            os.chmod(directory, stat.S_IMODE(os.stat(directory).st_mode) | stat.S_IRWXU)

    def seal(self, marker_text: str) -> None:
        """Declare `staged` complete. Nothing may be written to it after this."""
        partial = self.staged / f"{MARKER}.partial"
        partial.write_text(marker_text, encoding="utf-8", newline="")
        os.replace(partial, self.staged / MARKER)

    def commit(self) -> None:
        """Swap `staged` in. On return the new content is complete at ``out``."""
        self._replacing = _present(self.out)
        try:
            if self._replacing:
                _rename(self.out, self.previous)
            _rename(self.staged, self.out)
            self._swapped = True
        except BaseException:
            if _present(self.previous) and not _present(self.out):
                _rename(self.previous, self.out)
            raise
        if _present(self.previous):
            try:
                delete_tree(self.previous)
            except OSError as err:
                print(f"note: the new capture is complete, but the previous one could not "
                      f"be deleted ({err}). Delete {self.previous} by hand, or let the "
                      "next capture do it.", file=sys.stderr)

    def _is_new(self) -> bool:
        """Whether ``out`` is this run's capture. The disk answers when an
        interrupt landed between the second rename and the flag: `prepare` left
        no `previous`, so one that exists means ``out`` was moved aside."""
        if self._swapped:
            return True
        return self._replacing is not None and _present(self.out) and (
            _present(self.previous) or not self._replacing)

    def abandon(self) -> None:
        """After a failure, drop what this run staged, unless it is complete and
        there is nothing at ``out``."""
        if not self._staging or self._is_new() or not _present(self.staged):
            return
        if _complete(self.staged) and not _present(self.out):
            return
        try:
            delete_tree(self.staged)
        except OSError as err:
            print(f"note: could not delete {self.staged} ({err}); the next capture "
                  "will try again.", file=sys.stderr)

    def describe(self) -> str:
        """Which capture is on disk."""
        doubt = f"it may be incomplete, because it has no {MARKER}"
        if self._is_new():
            return f"On disk: the complete NEW capture, at {self.out}."
        if _present(self.out):
            if _complete(self.out):
                return f"On disk: the PREVIOUS capture, unchanged, at {self.out}."
            return f"On disk: {self.out} as it was before this run; {doubt}."
        text = f"On disk: NOTHING at {self.out}."
        new_kept = _complete(self.staged)
        if new_kept:
            text += f" The complete NEW capture is at {self.staged}."
        if _complete(self.previous):
            return (f"{text} The complete PREVIOUS capture is at {self.previous}; "
                    "the next capture puts it back first.")
        if _present(self.previous):
            text += f" An earlier directory is at {self.previous}; {doubt}."
        if new_kept:
            text += f" Rename the one to keep to {self.out}."
        return text
