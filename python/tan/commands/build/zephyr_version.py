# SPDX-License-Identifier: Apache-2.0
"""`tan build`'s Zephyr pin-vs-workspace check, the IO half (tan-cli#1606). The
decision is `tan.core.zephyr_skew`; this reads the SDK's `west.yml` and the
resolved workspace's `zephyr/VERSION` and turns the verdict into an issue.
"""
from __future__ import annotations

from pathlib import Path

from tan.core.venv import west_workspace_dir
from tan.core.zephyr_skew import MISMATCH, PATCHLEVEL, zephyr_skew
from tan.envelope import Issue


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def zephyr_version_issues(
    build_root: Path, sdk_root: str | None, *, has_zephyr_slice: bool
) -> list[Issue]:
    """At most one issue for a plan with a Zephyr slice. Empty when there is no
    SDK root or no resolvable west workspace (other checks report those)."""
    if not has_zephyr_slice or not sdk_root:
        return []
    workspace = west_workspace_dir(str(build_root), Path(sdk_root))
    if workspace is None:
        return []
    verdict = zephyr_skew(
        _read(Path(sdk_root) / "west.yml"), _read(workspace / "zephyr" / "VERSION"), str(workspace)
    )
    if verdict is None:
        return []
    kind, message = verdict
    if kind == MISMATCH:
        return [Issue("build.zephyr-version-mismatch", "error", message)]
    if kind == PATCHLEVEL:
        return [Issue("build.zephyr-patchlevel-mismatch", "warning", message)]
    return [Issue("build.zephyr-version-unchecked", "info", message)]
