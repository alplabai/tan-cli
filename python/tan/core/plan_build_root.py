# SPDX-License-Identifier: Apache-2.0
"""The `${BUILD_ROOT}` plan path token's value and guards (alp-sdk#3223,
tan-cli#1665). Pure -- no IO; the caller compares real directories.

`${BUILD_ROOT}` is the plan's `buildRoot` (e.g. `build`) under the
materialise base dir (`tan build --build-root`, the project dir by default).
tan moves no path in a plan, so a plan that spells a build-root path as
`${PROJECT_ROOT}/<buildRoot>/...` -- an older alp-sdk's plan, or a newer one
that mixes both forms -- would name files materialise wrote somewhere else
once `--build-root` moves them; `literal_build_root_field` finds that.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import PurePosixPath, PureWindowsPath

from tan.core.build_plan import BuildPlan
from tan.core.plan_tokens import (
    TOKEN_BUILD_ROOT,
    TOKEN_PROJECT_ROOT,
    PlanTokenError,
    plan_uses_token,
    substituted_sites,
)

__all__ = [
    "InvalidBuildRoot",
    "build_root_value",
    "literal_build_root_field",
    "project_build_root_path",
]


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


def literal_build_root_field(plan: BuildPlan, *project_roots: str) -> str | None:
    """The first slice field (pre-substitution) that names a build-root path
    under the project, or `None`: a whole path component, never
    `<buildRoot>-other`. Only meaningful with the build root away from the
    project.

    In a tokened plan that is `${PROJECT_ROOT}/<buildRoot>`; a spelled-out
    path there is the user's own (a `-D` value, a `.conf` line). A plan without
    `planPathMode` has no tokens, so it is `<root>/<buildRoot>` for any of
    `project_roots`, without case for a Windows root. With no `project_roots`
    (the project is unknown) an absolute path with `<buildRoot>` anywhere after
    its start counts, so a space or comma in it does not matter.

    `buildRoot` itself is named when a plan without `${BUILD_ROOT}` builds into
    the project directory: its build paths look like source paths."""
    rel = _relative_build_root(plan.build_root)
    if not rel:
        return None if plan_uses_token(plan, TOKEN_BUILD_ROOT) else "buildRoot"
    end = "/" + re.escape(rel) + r"(?=[/;:,\"'>\s]|$)"
    if plan.plan_path_mode is not None:
        patterns = [re.compile(re.escape(TOKEN_PROJECT_ROOT) + end)]
    else:
        # The root must start its path: after a separator, or `-I` / `-L`.
        start = r"(?:(?<![\w.~)}])|(?<=-[IL]))"
        patterns = [
            re.compile(start + re.escape(root.rstrip("/")) + end,
                       re.IGNORECASE if PureWindowsPath(root).drive else 0)
            for root in (r.replace("\\", "/") for r in project_roots)
            if root.startswith("/") or PureWindowsPath(root).drive
        ]
        if not project_roots:
            patterns = [re.compile(start + r"(?:[A-Za-z]:)?/.*?" + end)]
    for field, value in substituted_sites(plan):
        text = value.replace("\\", "/")
        if field.startswith("slices[") and any(p.search(text) for p in patterns):
            return field
    return None


def project_build_root_path(plan: BuildPlan, field: str) -> str:
    """The `<buildRoot>/...` path, relative to the project, that `field` of a
    tokened plan names (`field` from `literal_build_root_field`).

    A path in quotes ends at the closing quote, so it may hold spaces. Without
    quotes it ends at a list separator, and in a file's `contents` also at a
    space."""
    rel = _relative_build_root(plan.build_root)
    text = next(v for f, v in substituted_sites(plan) if f == field).replace("\\", "/")
    stop = r";:,\"'>\n\r" + (r"\s" if field.endswith(".contents") else "")
    path = re.escape(f"{TOKEN_PROJECT_ROOT}/")
    name = re.escape(rel) + r"(?=[/;:,\"'>\s]|$)"
    found = re.search(rf"(?P<q>[\"']){path}(?P<quoted>{name}[^\n]*?)(?P=q)", text)
    if found is not None:
        return found["quoted"]
    found = re.search(rf"{path}(?P<bare>{name}[^{stop}]*)", text)
    return found["bare"].rstrip() if found is not None else rel
