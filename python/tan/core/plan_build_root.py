# SPDX-License-Identifier: Apache-2.0
"""The `${BUILD_ROOT}` plan path token's value and guards (alp-sdk#3223,
tan-cli#1665). Pure -- no IO; the caller compares real directories.

`${BUILD_ROOT}` is the plan's `buildRoot` (e.g. `build`) under the
materialise base dir (`tan build --build-root`, the project dir by default).
A plan that uses it is substituted, never relocated
(`tan.core.plan_relocation`), so a plan that ALSO spells a build-root path as
`${PROJECT_ROOT}/<buildRoot>/...` would split its generated files across two
roots once `--build-root` moves them; `mixed_build_root_field` finds that.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath, PureWindowsPath

from tan.core.build_plan import BuildPlan
from tan.core.plan_tokens import TOKEN_PROJECT_ROOT, PlanTokenError, substituted_sites

__all__ = ["InvalidBuildRoot", "build_root_value", "mixed_build_root_field"]


class InvalidBuildRoot(PlanTokenError):
    """The plan's `buildRoot`, or the base dir, cannot anchor `${BUILD_ROOT}`."""


def _relative_build_root(plan_build_root: str) -> str:
    """`plan_build_root` normalised, forward-slashed; `""` for the base dir
    itself. Refuses a rooted, drive-qualified or `..`-escaping value."""
    win = PureWindowsPath(plan_build_root)
    if PurePosixPath(plan_build_root).is_absolute() or win.drive or win.root:
        raise InvalidBuildRoot(
            f"plan `buildRoot` `{plan_build_root}` is not a path relative to the build root"
        )
    rel = posixpath.normpath(plan_build_root.replace("\\", "/")) if plan_build_root else "."
    if rel == ".." or rel.startswith("../"):
        raise InvalidBuildRoot(
            f"plan `buildRoot` `{plan_build_root}` escapes the build root with `..`"
        )
    return "" if rel == "." else rel


def build_root_value(base_dir: str, plan_build_root: str) -> str:
    """`${BUILD_ROOT}`: `plan_build_root` joined once under `base_dir`,
    forward-slashed. `base_dir` never carries the plan's `buildRoot`."""
    if not base_dir.strip():
        raise InvalidBuildRoot("no build root directory to anchor `${BUILD_ROOT}` under")
    rel = _relative_build_root(plan_build_root)
    base = base_dir.replace("\\", "/").rstrip("/") or "/"
    return posixpath.join(base, rel) if rel else base


def mixed_build_root_field(plan: BuildPlan) -> str | None:
    """The first slice field (pre-substitution) that names a build-root path
    as `${PROJECT_ROOT}/<buildRoot>` -- a whole path component, never
    `<buildRoot>-other` -- or `None`. Only meaningful for a plan that also
    uses `${BUILD_ROOT}`, built with the build root away from the project."""
    rel = _relative_build_root(plan.build_root)
    if not rel:
        return None
    pattern = re.compile(
        re.escape(f"{TOKEN_PROJECT_ROOT}/{rel}") + r"(?=[/;:,\"'>\s]|$)"
    )
    for field, value in substituted_sites(plan):
        if field.startswith("slices[") and pattern.search(value.replace("\\", "/")):
            return field
    return None
