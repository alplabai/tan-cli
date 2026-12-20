# SPDX-License-Identifier: Apache-2.0
"""Whether a relocating `tan bootstrap` may rewrite `~/.alp/sdk-default`
(tan-cli#1645). Pure: bytes and paths in, a decision and messages out.

`~/.alp/sdk-default` is shared by every project that passes no `--sdk-root`.
A relocation used to overwrite it unconditionally, so a pointer that named a
different SDK for months was replaced at exit 0 with no copy and no issue.
The rule:

* no pointer yet, or it already names the checkout being moved (old or new
  location): write it -- the pointer follows the move, nothing is lost;
* it names a different SDK (or cannot be read) and this run installs a west
  workspace (no `--no-west`): replace it, after the caller backs the old
  bytes up, and warn `bootstrap.global-default-replaced`;
* the same under `--no-west`: keep it and warn `bootstrap.global-default-kept`.
  A `--no-west` run installs no workspace for that SDK to be the default of;
  the project's own `~/.alp/sdk-defaults.json` entry still resolves the moved
  checkout from the project directory.
"""

from __future__ import annotations

import json
import os
from enum import Enum


class GlobalDefaultAction(str, Enum):
    """What the relocation does to `~/.alp/sdk-default`."""

    WRITE = "write"
    REPLACE = "replace"
    KEEP = "keep"


def pointer_sdk_path(raw: bytes | None) -> str | None:
    """The `sdkPath` in a pointer file's bytes; `None` when absent or unreadable."""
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
    previous: bytes | None, old_root: str, new_root: str, *, installing: bool
) -> GlobalDefaultAction:
    """`previous` is the pointer's bytes before this run (`None` = no file)."""
    if previous is None:
        return GlobalDefaultAction.WRITE
    target = pointer_sdk_path(previous)
    if target is not None and (_same_path(target, old_root) or _same_path(target, new_root)):
        return GlobalDefaultAction.WRITE
    return GlobalDefaultAction.REPLACE if installing else GlobalDefaultAction.KEEP


def _describe(previous: bytes | None) -> str:
    target = pointer_sdk_path(previous)
    return target if target is not None else "an unreadable value"


#: Why a different default was kept: `--no-west`, or the backup failed.
KEPT_NO_WEST = "--no-west installs no workspace to make the default"
KEPT_BACKUP_FAILED = "its old value could not be backed up to {backup} ({error})"


def kept_message(
    previous: bytes | None, new_root: str, pointer: str, reason: str, *, dry_run: bool
) -> str:
    """`bootstrap.global-default-kept`: names the kept and the unused value."""
    verb = "would leave" if dry_run else "left"
    return (
        f"{verb} the default SDK in {pointer} at {_describe(previous)}, not the relocated "
        f"checkout {new_root}: {reason}. This project still resolves {new_root} through "
        f"~/.alp/sdk-defaults.json; to make it the default for every project, run "
        f"`tan bootstrap` without --no-west, or edit {pointer} (tan-cli#1645)."
    )


def replaced_message(
    previous: bytes | None, new_root: str, pointer: str, backup: str, *, dry_run: bool
) -> str:
    """`bootstrap.global-default-replaced`: names old, new and the backup."""
    if dry_run:
        return (
            f"would change the default SDK in {pointer} from {_describe(previous)} to "
            f"{new_root}, after copying the old value to {backup} (tan-cli#1645)."
        )
    return (
        f"changed the default SDK in {pointer} from {_describe(previous)} to {new_root}; "
        f"the old value is saved in {backup} (tan-cli#1645)."
    )
