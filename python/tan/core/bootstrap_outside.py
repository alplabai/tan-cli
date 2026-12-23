# SPDX-License-Identifier: Apache-2.0
"""What `tan bootstrap` changes outside the workspace, for `--dry-run`
(tan-cli#1716).

There is no second list to keep up to date: each bootstrap step calls
`OutsideChanges.add` on its way to the write, in a real run and in a dry run,
and only the write itself is left out of a dry run. Pure -- no IO."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from tan.core.toolchain_provision import INSTALLED_COMPONENTS, ToolchainManifest


@dataclass(frozen=True)
class ToolchainStep:
    """The cross toolchain step: what is installed where, or that it already is."""

    version: str
    path: str
    installed: bool
    #: Sum of the pinned archives' `sizeBytes`; 0 when installed already.
    download_bytes: int

    def payload(self) -> dict[str, object]:
        return {
            "version": self.version,
            "path": self.path,
            "installed": self.installed,
            "downloadBytes": self.download_bytes,
        }

    def describe(self) -> str:
        return (
            f"the Zephyr SDK {self.version} + arm-zephyr-eabi toolchain in {self.path} "
            f"(download: {megabytes(self.download_bytes)})"
        )


def toolchain_step(
    manifest: ToolchainManifest, path: str, host_key: str, *, installed: bool
) -> ToolchainStep:
    """`host_key`'s step. A component without exactly one row counts 0 bytes,
    because tan refuses to download it."""
    size = 0
    for component in () if installed else INSTALLED_COMPONENTS:
        rows = [a for a in manifest.artifacts_for_host(host_key) if a.component == component]
        size += rows[0].size_bytes if len(rows) == 1 else 0
    return ToolchainStep(manifest.version, path, installed, size)


def megabytes(size: int) -> str:
    """Decimal megabytes, as a browser shows a download."""
    return f"{size / 1_000_000:.0f} MB" if size >= 1_000_000 else f"{size} bytes"


@dataclass
class OutsideChanges:
    #: `(path, change)` in run order. `path` is `None` for a place tan does not know.
    items: list[tuple[str | None, str]] = field(default_factory=list)

    def add(self, path: str | None, change: str) -> None:
        if (path, change) not in self.items:
            self.items.append((path, change))

    def outside(self, workspace: Path) -> list[tuple[str | None, str]]:
        """The items that are not in `workspace`: `ALP_TOOLCHAIN_ROOT`, for
        example, can point into it. A registry key is not a path and stays."""
        return [
            (path, change)
            for path, change in self.items
            if path is None or not os.path.isabs(path) or not _within(path, workspace)
        ]

    def payload(self, workspace: Path) -> list[dict[str, str | None]]:
        return [{"path": path, "change": change} for path, change in self.outside(workspace)]

    def lines(self, workspace: Path) -> list[str]:
        items = self.outside(workspace)
        if not items:
            return ["The real run changes nothing outside the workspace"]
        return [
            "Outside the workspace, the real run also changes:",
            *(f"  {path}: {change}" if path else f"  {change}" for path, change in items),
        ]


def _within(path: str, parent: Path) -> bool:
    child, root = (Path(os.path.normcase(os.path.abspath(p))) for p in (path, parent))
    return child.is_relative_to(root)
