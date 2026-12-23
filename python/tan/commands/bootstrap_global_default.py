# SPDX-License-Identifier: Apache-2.0
"""The IO half of tan-cli#1645: read `~/.alp/sdk-default`, apply
`global_default_policy`'s decision for a relocating `tan bootstrap`, and back a
replaced pointer up to `~/.alp/sdk-default.<UTC>.bak` before it is overwritten.

A backup is never overwritten: each replace gets its own timestamped file, or
reuses an existing backup that already holds the same bytes."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tan.core.atomic_write import atomic_write_bytes
from tan.core.bootstrap_outside import OutsideChanges
from tan.core.global_default_policy import (
    KEPT_BACKUP_FAILED,
    KEPT_NO_WEST,
    KEPT_UNREADABLE,
    KEPT_WRITE_FAILED,
    GlobalDefaultAction,
    PointerSnapshot,
    decide_global_default,
    describe,
    kept_message,
    pointer_sdk_path,
    replaced_message,
)
from tan.core.sdk_default_registry import registry_path

POINTER_NAME = "sdk-default"
BACKUP_GLOB = "sdk-default.*.bak"


@dataclass(frozen=True)
class GlobalDefaultPlan:
    """`write`: the pointer now names the relocated checkout (under `--dry-run`:
    would). `written`: this run actually wrote it, so a rollback must restore it.
    `warning`: a `(code, message)` for `Log.warn`, or None."""

    write: bool
    warning: tuple[str, str] | None
    written: bool = False


def read_pointer(home_alp: Path) -> PointerSnapshot:
    """Absent only when nothing at all is at the path; anything else that cannot
    be read as a regular file -- a dangling symlink, a directory, a permission
    error -- is `error`, never mistaken for "absent"."""
    pointer = home_alp / POINTER_NAME
    try:
        if not os.path.lexists(pointer):
            return PointerSnapshot()
        if pointer.is_symlink() and not pointer.exists():
            return PointerSnapshot(error=f"dangling symlink to {os.readlink(pointer)}")
        if not pointer.is_file():
            return PointerSnapshot(error="not a regular file")
        return PointerSnapshot(raw=pointer.read_bytes())
    except OSError as err:
        return PointerSnapshot(error=str(err))


def backup_pointer(home_alp: Path, raw: bytes) -> Path:
    """Write `raw` to a NEW `sdk-default.<UTC>[-N].bak`, or return an existing
    backup holding the same bytes. Raises `OSError`."""
    for existing in sorted(home_alp.glob(BACKUP_GLOB)):
        try:
            if existing.is_file() and existing.read_bytes() == raw:
                return existing
        except OSError:
            continue
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    candidate = home_alp / f"{POINTER_NAME}.{stamp}.bak"
    n = 1
    while os.path.lexists(candidate):
        n += 1
        candidate = home_alp / f"{POINTER_NAME}.{stamp}-{n}.bak"
    atomic_write_bytes(str(candidate), raw)
    return candidate


def relocated_default_clause(
    plan: GlobalDefaultPlan, *, dry_run: bool, no_west: bool, fix_hint: str
) -> str:
    """The tail of `bootstrap.workspace-relocated`: why `--no-west` still
    moves the checkout, and what happened to the default SDK."""
    note = (
        " (--no-west skips west, not this move: a later run without it puts the "
        "workspace here)" if no_west else ""
    )
    if plan.write:
        # `tan sdk switch --global` refuses in this build (tan-cli#305) -- naming
        # the pointer mechanism itself keeps this true even once that changes.
        verb = "would set" if dry_run else "set"
        default = f"{verb} it as your default SDK (to change later: {fix_hint})"
    else:
        verb = "would leave" if dry_run else "left"
        default = f"{verb} your default SDK as it was (bootstrap.global-default-kept)"
    return f"{note}, and {default} (tan-cli#185)"


def record_relocation(
    outside: OutsideChanges,
    old_root: str,
    new_root: str,
    default: GlobalDefaultPlan,
    *,
    home_alp: Path,
    project_pin: Path | None,
    native: Callable[[Path | str], str],
) -> None:
    """What moving the checkout changes outside the workspace. `project_pin` is
    the project's own `.alp/sdk-path` when the move rewrites it."""
    new = native(new_root)
    outside.add(native(old_root), f"the alp-sdk checkout is moved to {new}")
    if default.write:
        outside.add(native(home_alp / POINTER_NAME), f"the default SDK is set to {new}")
        if default.warning is not None:  # `global-default-replaced`
            outside.add(native(home_alp / BACKUP_GLOB), "gets a backup of the old default SDK")
    outside.add(native(registry_path(home_alp)), f"this project's SDK is set to {new}")
    if project_pin is not None:
        outside.add(native(project_pin), f"the SDK path is changed to {new}")


def plan_global_default(
    previous: PointerSnapshot,
    old_root: str,
    new_root: str,
    *,
    installing: bool,
    dry_run: bool,
    home_alp: Path,
    native: Callable[[Path | str], str],
    is_sdk: Callable[[str], bool],
    write_pointer: Callable[[], None],
) -> GlobalDefaultPlan:
    """Decide; for a real run, back up then call `write_pointer` (raises
    `OSError`). A failed backup or write keeps the old value and says so."""
    target = pointer_sdk_path(previous.raw)
    live = target is not None and is_sdk(target)
    action = decide_global_default(
        previous, old_root, new_root, installing=installing, target_is_sdk=live
    )
    pointer, shown_root = native(home_alp / POINTER_NAME), native(new_root)
    old_text = describe(previous, target_is_sdk=live or target is None)

    def kept(why: tuple[str, str], **fill: object) -> GlobalDefaultPlan:
        message = kept_message(old_text, shown_root, pointer, why, dry_run=dry_run, **fill)
        return GlobalDefaultPlan(False, ("global-default-kept", message))

    if action is GlobalDefaultAction.KEEP:
        return kept(KEPT_UNREADABLE if previous.error is not None else KEPT_NO_WEST)
    backup: Path | None = None
    if action is GlobalDefaultAction.REPLACE:
        if dry_run:
            message = replaced_message(
                old_text, shown_root, pointer, native(home_alp / BACKUP_GLOB), dry_run=True
            )
            return GlobalDefaultPlan(True, ("global-default-replaced", message))
        try:
            backup = backup_pointer(home_alp, previous.raw or b"")
        except OSError as err:
            return kept(KEPT_BACKUP_FAILED, backup=native(home_alp / BACKUP_GLOB), error=err)
    if dry_run:
        return GlobalDefaultPlan(True, None)
    try:
        write_pointer()
    except OSError as err:
        return kept(KEPT_WRITE_FAILED, error=err)
    if backup is None:
        return GlobalDefaultPlan(True, None, written=True)
    message = replaced_message(old_text, shown_root, pointer, native(backup), dry_run=False)
    return GlobalDefaultPlan(True, ("global-default-replaced", message), written=True)
