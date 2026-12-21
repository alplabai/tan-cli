# SPDX-License-Identifier: Apache-2.0
"""Run a build plan somewhere other than where it was planned.

Two cases, both pure functions of the substituted plan:

- `relocate_build_root` (tan-cli#1653): with `--build-root` away from the
  board.yaml's directory, tan materialises the plan's generated files under
  `<build root>/<plan buildRoot>/`, but the planner anchors the command args
  that name them (`-DSB_CONF_FILE=...`, `-D<image>_EXTRA_CONF_FILE=...`) on
  `${PROJECT_ROOT}/<plan buildRoot>/`. Those args are moved to the build root.
  A bare `${PROJECT_ROOT}` (the app source dir) stays where it is.
- `resolve_plan_board_yaml` (tan-cli#1647): a `--plan-from` file can carry a
  relative `boardYaml` (alp-sdk emits it as given to `--input`). The post-build
  system-manifest is projected from that path, so it must resolve to one file
  before anything is built, never against the process cwd.
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import PurePosixPath, PureWindowsPath

from tan.core.build_plan import BuildPlan, Slice, SliceCommand

__all__ = ["PlanBoardYamlError", "relocate_build_root", "resolve_plan_board_yaml"]


def _posix(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def _rewriter(old: str, new: str) -> Callable[[str], str]:
    # Whole path components only: `<old>/x`, `<old>;...`, `<old>"` or `<old>`
    # at the end, never `<old>-other`.
    pattern = re.compile(re.escape(old) + r"(?=[/;\"']|$)")
    return lambda value: pattern.sub(lambda _m: new, value)


def _move_command(cmd: SliceCommand, fix: Callable[[str], str]) -> SliceCommand:
    cwd = fix(cmd.cwd) if cmd.cwd is not None else None
    return replace(cmd, cwd=cwd, args=[fix(a) if isinstance(a, str) else a for a in cmd.args])


def _move_slice(sl: Slice, fix: Callable[[str], str]) -> Slice:
    return replace(
        sl,
        command=_move_command(sl.command, fix) if sl.command is not None else None,
        post_commands=tuple(_move_command(c, fix) for c in sl.post_commands),
        env={k: fix(v) for k, v in sl.env.items()},
        env_append_path={k: [fix(v) for v in vs] for k, vs in sl.env_append_path.items()},
    )


def relocate_build_root(plan: BuildPlan, *, project_root: str, base_dir: str) -> BuildPlan:
    """`plan` with every `<project_root>/<buildRoot>` path in a slice command,
    post-command, `env` or `envAppendPath` value moved to
    `<base_dir>/<buildRoot>`, where materialise writes the files. Unchanged
    when the two roots are the same."""
    project = _posix(project_root)
    base = _posix(base_dir)
    if project == base:
        return plan
    build_root = posixpath.normpath(_posix(plan.build_root))
    fix = _rewriter(f"{project}/{build_root}", f"{base}/{build_root}")
    return replace(plan, slices=[_move_slice(sl, fix) for sl in plan.slices])


class PlanBoardYamlError(Exception):
    """The plan's `boardYaml` names no file, or names two different ones."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _is_absolute(path: str) -> bool:
    return PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()


def resolve_plan_board_yaml(
    plan: BuildPlan,
    *,
    sdk_root: str | None,
    base_dir: str,
    is_file: Callable[[str], bool] = os.path.isfile,
    same_file: Callable[[str, str], bool] = os.path.samefile,
) -> BuildPlan:
    """`plan` with `boardYaml` made absolute. A relative path is tried under
    the SDK root (alp-sdk emits repo-relative paths) and under `base_dir` (the
    build root). Raises `PlanBoardYamlError` when no candidate is a file, or
    when two candidates are different files. A plan without `boardYaml` is
    returned unchanged."""
    raw = plan.board_yaml
    if not raw:
        return plan
    path = raw.replace("\\", "/")
    if _is_absolute(path):
        candidates = [path]
    else:
        roots = [r for r in (sdk_root, base_dir) if r]
        candidates = list(dict.fromkeys(posixpath.normpath(posixpath.join(_posix(r), path)) for r in roots))
    hits = [c for c in candidates if is_file(c)]
    if not hits:
        looked = ", ".join(f"`{c}`" for c in candidates)
        raise PlanBoardYamlError(
            f"the plan's boardYaml `{raw}` is not a file (looked at {looked}), so "
            "`system-manifest.yaml`, which `tan flash` reads, could not be written "
            "for this build. Nothing was built. Re-emit the plan with an absolute "
            "board.yaml path, or pass the `--sdk-root` it is relative to."
        )
    if len(hits) > 1 and not same_file(hits[0], hits[1]):
        raise PlanBoardYamlError(
            f"the plan's boardYaml `{raw}` names two different files (`{hits[0]}` "
            f"under the SDK root and `{hits[1]}` under the build root). Nothing was "
            "built. Re-emit the plan with an absolute board.yaml path."
        )
    if hits[0] == raw:
        return plan
    return replace(plan, board_yaml=hits[0])
