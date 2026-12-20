# SPDX-License-Identifier: Apache-2.0
"""The IO half of tan-cli#1645: apply `global_default_policy`'s decision for a
relocating `tan bootstrap`, backing up a replaced `~/.alp/sdk-default` to
`~/.alp/sdk-default.bak` before the caller overwrites it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from tan.core.atomic_write import atomic_write_bytes
from tan.core.global_default_policy import (
    KEPT_BACKUP_FAILED,
    KEPT_NO_WEST,
    GlobalDefaultAction,
    decide_global_default,
    kept_message,
    replaced_message,
)

#: Beside the pointer, so `ls ~/.alp` shows it; one slot, the latest replaced value.
BACKUP_NAME = "sdk-default.bak"


@dataclass(frozen=True)
class GlobalDefaultPlan:
    """`write`: whether the caller writes the pointer (under `--dry-run`:
    whether it would). `warning`: a `(code, message)` for `Log.warn`, or None."""

    write: bool
    warning: tuple[str, str] | None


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
        default = "left your default SDK as it was (bootstrap.global-default-kept)"
    return f"{note}, and {default} (tan-cli#185)"


def plan_global_default(
    previous: bytes | None,
    old_root: str,
    new_root: str,
    *,
    installing: bool,
    dry_run: bool,
    home_alp: Path,
    native: Callable[[Path | str], str],
) -> GlobalDefaultPlan:
    """Decide, and for a real replace write the backup first. A backup that
    fails turns the replace into a keep: the old value is never lost."""
    action = decide_global_default(previous, old_root, new_root, installing=installing)
    if action is GlobalDefaultAction.WRITE:
        return GlobalDefaultPlan(True, None)
    pointer = native(home_alp / "sdk-default")
    shown_root = native(new_root)
    if action is GlobalDefaultAction.KEEP:
        message = kept_message(previous, shown_root, pointer, KEPT_NO_WEST, dry_run=dry_run)
        return GlobalDefaultPlan(False, ("global-default-kept", message))
    backup = home_alp / BACKUP_NAME
    if not dry_run:
        try:
            atomic_write_bytes(str(backup), previous or b"")
        except OSError as err:
            reason = KEPT_BACKUP_FAILED.format(backup=native(backup), error=err)
            message = kept_message(previous, shown_root, pointer, reason, dry_run=False)
            return GlobalDefaultPlan(False, ("global-default-kept", message))
    message = replaced_message(previous, shown_root, pointer, native(backup), dry_run=dry_run)
    return GlobalDefaultPlan(True, ("global-default-replaced", message))
