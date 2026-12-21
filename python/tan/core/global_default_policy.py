# SPDX-License-Identifier: Apache-2.0
"""Whether a relocating `tan bootstrap` may rewrite `~/.alp/sdk-default`
(tan-cli#1645). Pure: a snapshot and paths in, a decision and messages out.

`~/.alp/sdk-default` is shared by every project that passes no `--sdk-root`.
A relocation used to overwrite it unconditionally, so a pointer that named a
different SDK for months was replaced at exit 0 with no copy and no issue.
The rule:

* no pointer yet, or it already names the checkout being moved (old or new
  location): write it -- the pointer follows the move, nothing is lost;
* the path exists but cannot be read (permissions, a dangling symlink, not a
  regular file): keep it -- bytes tan cannot read cannot be backed up;
* it names a different SDK: replace it (after the caller backs the old bytes
  up) when this run installs a west workspace, or when the old value is
  useless anyway -- unparseable, or naming a path with no alp-sdk checkout;
* otherwise (`--no-west`, old value still a live SDK): keep it. A `--no-west`
  run installs no workspace for the moved checkout to be the default of; the
  project's own `~/.alp/sdk-defaults.json` entry still resolves it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum


class GlobalDefaultAction(str, Enum):
    """What the relocation does to `~/.alp/sdk-default`."""

    WRITE = "write"
    REPLACE = "replace"
    KEEP = "keep"


@dataclass(frozen=True)
class PointerSnapshot:
    """`~/.alp/sdk-default` before this run: `raw` when it could be read,
    `error` when the path exists but could not be, neither when absent."""

    raw: bytes | None = None
    error: str | None = None

    @property
    def absent(self) -> bool:
        return self.raw is None and self.error is None


def pointer_sdk_path(raw: bytes | None) -> str | None:
    """The `sdkPath` in a pointer file's bytes; `None` when absent or unparseable."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    value = parsed.get("sdkPath") if isinstance(parsed, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _same_path(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        return os.path.normcase(os.path.normpath(p.replace("\\", "/")))

    return norm(a) == norm(b)


def decide_global_default(
    previous: PointerSnapshot,
    old_root: str,
    new_root: str,
    *,
    installing: bool,
    target_is_sdk: bool,
) -> GlobalDefaultAction:
    """`target_is_sdk`: whether the old pointer's `sdkPath` is a live alp-sdk."""
    if previous.absent:
        return GlobalDefaultAction.WRITE
    if previous.error is not None:
        return GlobalDefaultAction.KEEP
    target = pointer_sdk_path(previous.raw)
    if target is not None and (_same_path(target, old_root) or _same_path(target, new_root)):
        return GlobalDefaultAction.WRITE
    if installing or target is None or not target_is_sdk:
        return GlobalDefaultAction.REPLACE
    return GlobalDefaultAction.KEEP


def describe(previous: PointerSnapshot, *, target_is_sdk: bool = True) -> str:
    """The old value, as a warning names it."""
    if previous.absent:
        return "nothing (there was no pointer)"
    if previous.error is not None:
        return f"an unreadable file ({previous.error})"
    target = pointer_sdk_path(previous.raw)
    if target is None:
        return "an unparseable value"
    return target if target_is_sdk else f"{target} (no alp-sdk checkout there)"


#: Why the old default stays, and what to do about it: `(reason, advice)`.
#: `{error}` / `{backup}` / `{pointer}` are filled by `kept_message`'s caller.
KEPT_NO_WEST = (
    "--no-west installs no workspace to make the default",
    "to make it the default for every project, run `tan bootstrap` without --no-west, "
    "or edit {pointer}",
)
KEPT_UNREADABLE = (
    "it could not be read, so it could not be backed up",
    "fix its permissions, or move away what is at {pointer} (a directory or a dangling "
    "symlink), then run `tan bootstrap` again",
)
KEPT_BACKUP_FAILED = (
    "its old value could not be backed up to {backup} ({error})",
    "make the directory of {pointer} writable (or free disk space), then run "
    "`tan bootstrap` again",
)
KEPT_WRITE_FAILED = (
    "the new pointer could not be written ({error})",
    "make {pointer} and its directory writable, then run `tan bootstrap` again",
)


def kept_message(
    previous_text: str,
    new_root: str,
    pointer: str,
    why: tuple[str, str],
    *,
    dry_run: bool,
    **fill: object,
) -> str:
    """`bootstrap.global-default-kept`: names the kept and the unused value, and
    gives the advice that fits `why` (one of the `KEPT_*` pairs)."""
    reason, advice = (part.format(pointer=pointer, **fill) for part in why)
    verb = "would leave" if dry_run else "left"
    return (
        f"{verb} the default SDK in {pointer} at {previous_text}, not the relocated "
        f"checkout {new_root}: {reason}. This project still resolves {new_root} through "
        f"~/.alp/sdk-defaults.json; {advice} (tan-cli#1645)."
    )


def replaced_message(
    previous_text: str, new_root: str, pointer: str, backup: str, *, dry_run: bool
) -> str:
    """`bootstrap.global-default-replaced`: names old, new and the backup."""
    if dry_run:
        return (
            f"would change the default SDK in {pointer} from {previous_text} to "
            f"{new_root}, after backing the old value up in {backup} (tan-cli#1645)."
        )
    return (
        f"changed the default SDK in {pointer} from {previous_text} to {new_root}; "
        f"the old value is saved in {backup} (tan-cli#1645)."
    )
