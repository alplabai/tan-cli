# SPDX-License-Identifier: Apache-2.0
"""Anchor a command-line path once, at the CLI boundary (tan-cli#1651, #1660).

The rule: a path the user typed on the command line resolves against the
directory tan was started in; a path written inside a `board.yaml` resolves
against the project directory. The planner tokens `${SDK_ROOT}` into every
SDK-relative path it emits (`appDir: ${SDK_ROOT}/firmware/alp-stock-shim`, a
`cores.<id>.app` that points into the SDK). Substituting a RELATIVE
`--sdk-root` into those tokens left a relative path that the build engine then
joined onto the build root, i.e. the project -- so `tan build --sdk-root sdk
--project sdk/examples/x` looked for `sdk/examples/x/sdk/...`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tan.core.plan_exec import normalize_path

#: `sourceTier` of an SDK root that came from the `--sdk-root` flag.
SDK_ROOT_FLAG_TIER = "sdkRootFlag"


def anchor_cli_path(raw: str, cwd: Path) -> Path:
    """`raw` as typed on the command line, made absolute against `cwd`.

    Lexical only (no symlink resolution, no filesystem access); an absolute
    `raw` is returned normalised and otherwise unchanged."""
    return normalize_path(cwd / raw)


@dataclass(frozen=True)
class AnchoredSdkRoot:
    """The SDK root the build engine acts on, and its sdk-switch stamp key.

    `engine` feeds `${SDK_ROOT}` substitution and every slice; `stamp` is the
    normalised identity the sdk-switch-pristine guard compares (tan-cli#163).
    """

    engine: str | None
    stamp: str | None


def anchor_sdk_root(
    sdk_root: str | None, tier: str, *, cwd: Path, workspace_root: Path
) -> AnchoredSdkRoot:
    """Anchor a resolved SDK root for the build engine.

    A `--sdk-root` flag is a command-line path: it anchors on `cwd`, never on
    `--project`. Any other tier (project pin, global default, discovery)
    keeps its value for the engine and stamps it against `workspace_root`,
    exactly as before."""
    if sdk_root is None:
        return AnchoredSdkRoot(None, None)
    if tier == SDK_ROOT_FLAG_TIER:
        anchored = str(anchor_cli_path(sdk_root, cwd))
        return AnchoredSdkRoot(anchored, anchored)
    return AnchoredSdkRoot(sdk_root, str(normalize_path(workspace_root / sdk_root)))
