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


def _add_owner_access(path: Path | str) -> None:
    if not _is_link(Path(path)):  # `chmod` on a link would change its target
        os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) | stat.S_IRWXU)


def delete_tree(path: Path) -> None:
    """Delete ``path``, one of this tool's own directories, whatever is read-only
    inside it, retrying for a bounded time. Raises when it stays locked."""

    def make_writable(func, failed, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        _add_owner_access(failed)  # Windows: the entry itself must be writable
        if Path(failed) != path:
            _add_owner_access(Path(failed).parent)  # POSIX: its directory must be
        if func not in (os.unlink, os.rmdir):
            raise exc  # an unreadable directory: the next attempt can enter it
        func(failed)

    def attempt() -> None:
        _refuse_link(path)
        if not _present(path):
            return
        _add_owner_access(path)
        marker = path / MARKER
        if _present(marker):
            _add_owner_access(marker)
            marker.unlink()
        shutil.rmtree(path, onexc=make_writable)

    _retry(attempt, OSError)


def _clear_leftover(path: Path) -> None:
    """Delete what an earlier run left, or stop and say how to do it by hand."""
    try:
        delete_tree(path)
    except OSError as err:
        raise SystemExit(
            f"could not delete {path}, which an earlier run left ({err}). Close or pause "
            "any program that uses it (a sync client, for example) and delete that "
            "directory by hand, then capture again."
        ) from err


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
        self._replacing: bool | None = None  # set by `stage`: was there an `out`?
        self._swapped = False  # both renames succeeded

    def prepare(self) -> None:
        """Refuse what cannot be replaced safely, and clear up after an earlier
        run that was killed or could not clean up."""
        _refuse_link(self.previous)
        _refuse_link(self.staged)
        for path in (self.out, self.previous, self.staged):
            if _present(path) and not path.is_dir():
                raise SystemExit(f"{path} is a file, but this tool needs a directory there. "
                                 "Move the file away, then capture again.")
        if _present(self.previous):
            if _complete(self.out):
                _clear_leftover(self.previous)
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
                f"no complete one at {self.out}. To use it, "
                + (f"first move {self.out} away, then " if _present(self.out) else "")
                + f"rename {self.staged} to {self.out}. To discard it, delete it. "
                "Then capture again."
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
            _clear_leftover(self.staged)
        self._staging = True
        self._replacing = _present(self.out)
        if not self._replacing:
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
        if not self._replacing and _present(self.out):
            raise SystemExit(f"{self.out} did not exist when this capture started, and "
                             "something else has created it since.")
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

    def _out_is_original(self) -> bool:
        """Whether ``out`` is what was there before this run. `prepare` leaves no
        `previous`, so one that exists now means ``out`` was moved aside."""
        return self._replacing is None or (self._replacing and not _present(self.previous))

    def _out_is_new(self) -> bool:
        """Whether ``out`` is this run's capture. The disk answers when an
        interrupt landed between the second rename and the flag: `staged` is
        gone, and what is at ``out`` is complete and not the original."""
        return self._swapped or (
            not self._out_is_original() and not _present(self.staged) and _complete(self.out))

    def abandon(self) -> None:
        """After a failure, drop what this run staged, unless it is complete and
        ``out`` does not hold the original."""
        if not self._staging or self._out_is_new() or not _present(self.staged):
            return
        if _complete(self.staged) and not (_present(self.out) and self._out_is_original()):
            return
        try:
            delete_tree(self.staged)
        except OSError as err:
            print(f"note: could not delete {self.staged} ({err}). Delete it by hand, or "
                  "let the next capture do it.", file=sys.stderr)

    def describe(self) -> str:
        """Which capture is on disk, and where."""
        doubt = f"may be incomplete, because it has no {MARKER}"
        if _present(self.out) and not self.out.is_dir():
            return f"On disk: {self.out} is a file, not a capture."
        if self._out_is_new():
            return f"On disk: the complete NEW capture, at {self.out}."
        stray = _present(self.out) and not self._out_is_original()
        if stray:
            text = (f"On disk: {self.out} is NOT a capture from this tool; something else "
                    "created it during this run.")
        elif not _present(self.out):
            text = f"On disk: NOTHING at {self.out}."
        elif _complete(self.out):
            text = f"On disk: the PREVIOUS capture, unchanged, at {self.out}."
        else:
            text = f"On disk: {self.out} as it was before this run; it {doubt}."

        if _present(self.staged):
            which = "NEW capture" if self._staging else "capture from an earlier run"
            text += (f" The complete {which} is at {self.staged}." if _complete(self.staged)
                     else f" What is at {self.staged} {doubt}.")
        if _present(self.previous):
            text += (f" The complete PREVIOUS capture is at {self.previous}."
                     if _complete(self.previous) else f" What is at {self.previous} {doubt}.")

        if not _present(self.out) and _complete(self.previous):
            text += " The next capture puts the previous one back first."
        elif not _complete(self.out) or stray:
            if _complete(self.staged) or _present(self.previous):
                first = f"Move {self.out} away, then rename" if _present(self.out) else "Rename"
                text += f" {first} the one to keep to {self.out}."
        return text
