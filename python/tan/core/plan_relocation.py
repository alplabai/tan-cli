# SPDX-License-Identifier: Apache-2.0
"""Run a build plan somewhere other than where it was planned.

Two cases, both functions of the substituted plan:

- `relocate_build_root` (tan-cli#1653): with `--build-root` away from the
  board.yaml's directory, tan materialises the plan's generated files under
  `<build root>/<plan buildRoot>/`, but the planner anchors the command args
  that name them (`-DSB_CONF_FILE=...`, `-D<image>_EXTRA_CONF_FILE=...`) on
  `${PROJECT_ROOT}/<plan buildRoot>/`. Those args are moved to the build root.
  A bare `${PROJECT_ROOT}` (the app source dir) stays where it is.
- `resolve_plan_board_yaml` (tan-cli#1647): a `--plan-from` file can carry a
  relative `boardYaml` (alp-sdk emits it as given to `--input`). The post-build
  system-manifest is projected from that path, so it must resolve to one file,
  and to the same board.yaml `${PROJECT_ROOT}` was taken from, before anything
  is built.

Both are heuristics over a plan that does not say where its build root or its
`boardYaml` is anchored. Follow-ups: alp-sdk#3223 (emit a `${BUILD_ROOT}` token
and define `boardYaml`'s anchor), tan-cli#1665 (retire this heuristic once it
lands). Since tan-cli#1664 a manifest that still cannot be written fails the
build (`build.manifest-write-failed`).
"""

from __future__ import annotations

import os
import posixpath
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import PurePosixPath, PureWindowsPath

from tan.core.build_plan import BuildPlan, Slice, SliceCommand

__all__ = [
    "PlanBoardYamlError",
    "PlanBoardYamlMismatch",
    "relocate_build_root",
    "resolve_plan_board_yaml",
]


def _posix(path: str) -> str:
    return path.replace("\\", "/").rstrip("/")


def _rewriter(old: str, new: str) -> Callable[[str], str]:
    # Whole path components only: `<old>` followed by `/`, a list or arg
    # separator (`;` `:` `,`), a quote, `>`, whitespace, or the end -- never
    # `<old>-other` or `<old>x`.
    pattern = re.compile(re.escape(old) + r"(?=[/;:,\"'>\s]|$)")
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
    when the two roots are the same.

    `configArtefacts` and `sharedArtefacts` are not touched: their `path` is
    already relative to the build root (materialise writes it under
    `base_dir`), and their `contents` are file bodies the planner owns. No
    alp-sdk plan names `${PROJECT_ROOT}/<buildRoot>` inside one (every example
    `board.yaml` scanned: only command args do)."""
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
