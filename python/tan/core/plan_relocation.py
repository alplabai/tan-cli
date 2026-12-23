# SPDX-License-Identifier: Apache-2.0
"""Which board.yaml a build plan run away from where it was planned names.

A `--plan-from` file can carry a relative `boardYaml` (an alp-sdk before
alp-sdk#3277 emits it as given to `--input`). The post-build system-manifest is
projected from that path, so `resolve_plan_board_yaml` (tan-cli#1647) makes it
one file, the same board.yaml `${PROJECT_ROOT}` was taken from, before anything
is built. Since tan-cli#1664 a manifest that still cannot be written fails the
build (`build.manifest-write-failed`).

The plan's build-root paths are `tan.core.plan_build_root`'s.
"""

from __future__ import annotations

import os
import posixpath
from collections.abc import Callable
from dataclasses import replace
from pathlib import PurePosixPath, PureWindowsPath

from tan.core.build_plan import BuildPlan

__all__ = ["PlanBoardYamlError", "PlanBoardYamlMismatch", "resolve_plan_board_yaml"]


def _posix(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


class PlanBoardYamlError(Exception):
    """The plan's `boardYaml` names no file, or names two different ones."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class PlanBoardYamlMismatch(PlanBoardYamlError):
    """The plan's `boardYaml` is a different file from the board.yaml the
    build itself resolved (the one `${PROJECT_ROOT}` comes from)."""


def _is_absolute(path: str) -> bool:
    return PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()


def _distinct(paths: list[str], same_file: Callable[[str, str], bool]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if not any(same_file(p, q) for q in out):
            out.append(p)
    return out


def resolve_plan_board_yaml(
    plan: BuildPlan,
    *,
    sdk_root: str | None,
    base_dir: str,
    cwd: str | None,
    cli_board_yaml: str | None,
    is_file: Callable[[str], bool] = os.path.isfile,
    same_file: Callable[[str, str], bool] = os.path.samefile,
) -> BuildPlan:
    """`plan` with `boardYaml` made absolute.

    A relative path is tried under the SDK root (alp-sdk emits repo-relative
    paths), the build root and `cwd` (where it resolved before tan-cli#1647).
    `cli_board_yaml` is the board.yaml this build resolved from `--board-yaml`,
    `--project` or the cwd -- the one `${PROJECT_ROOT}` is substituted from:

    - candidates that are different files resolve to the one that is
      `cli_board_yaml`; when none (or no `cli_board_yaml`) picks one out,
      `PlanBoardYamlError`;
    - one candidate that is a different file from an existing `cli_board_yaml`
      raises `PlanBoardYamlMismatch` (the slices would build one project while
      the manifest `tan flash` reads describes another);
    - no candidate falls back to an existing `cli_board_yaml`, else raises
      `PlanBoardYamlError`.

    A plan without `boardYaml` is returned unchanged."""
    raw = plan.board_yaml
    if not raw:
        return plan
    path = raw.replace("\\", "/")
    if _is_absolute(path):
        candidates = [path]
    else:
        roots = [r for r in (sdk_root, base_dir, cwd) if r]
        candidates = list(
            dict.fromkeys(posixpath.normpath(posixpath.join(_posix(r), path)) for r in roots)
        )
    hits = _distinct([c for c in candidates if is_file(c)], same_file)
    cli = cli_board_yaml.replace("\\", "/") if cli_board_yaml and is_file(cli_board_yaml) else None
    if len(hits) > 1:
        # The build's own board.yaml breaks the tie when it is exactly one of them.
        picked = [h for h in hits if cli is not None and same_file(h, cli)]
        if len(picked) != 1:
            named = ", ".join(f"`{h}`" for h in hits)
            raise PlanBoardYamlError(
                f"the plan's boardYaml `{raw}` names different files ({named}), and none "
                "is the board.yaml this build uses. Nothing was built. Re-emit the plan "
                "with an absolute board.yaml path, or point `--project`/`--board-yaml` "
                "at one of them."
            )
        hits = picked
    if not hits:
        if cli is None:
            looked = ", ".join(f"`{c}`" for c in candidates)
            raise PlanBoardYamlError(
                f"the plan's boardYaml `{raw}` is not a file (looked at {looked}) and this "
                "build resolved no board.yaml of its own, so `system-manifest.yaml`, which "
                "`tan flash` reads, could not be written. Nothing was built. Re-emit the "
                "plan with an absolute board.yaml path, or pass `--board-yaml`/`--project`."
            )
        resolved = cli
    else:
        resolved = hits[0]
        if cli is not None and not same_file(resolved, cli):
            raise PlanBoardYamlMismatch(
                f"the plan's boardYaml `{raw}` resolves to `{resolved}`, but this build "
                f"uses `{cli}` (from `--board-yaml`/`--project`/the current directory): "
                "the slices would build one project while `system-manifest.yaml`, which "
                "`tan flash` reads, describes the other. Nothing was built. Point "
                "`--project`/`--board-yaml` at the plan's board.yaml, or re-emit the plan."
            )
    if resolved == raw:
        return plan
    return replace(plan, board_yaml=resolved)
