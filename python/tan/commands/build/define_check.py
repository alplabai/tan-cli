# SPDX-License-Identifier: Apache-2.0
"""Warn when a user `-D CONFIG_*` did not survive Kconfig (tan-cli#1649).

Reads the `.config` files a build just produced; the comparison is
`tan.core.define_check`. Advisory: nothing here can fail a build.
"""
from __future__ import annotations

import sys
import traceback
from collections.abc import Mapping, Sequence
from pathlib import Path

from tan.commands.build.manifest import build_dir_overridden
from tan.core.build_plan import BuildPlan, Slice
from tan.core.define_check import (
    dropped_define_message,
    dropped_defines,
    parse_domains,
    parse_dotconfig,
    requested_symbols,
    unsatisfied_dependencies,
)
from tan.envelope import Issue


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _images(build: Path) -> list[tuple[str | None, bool, Path]]:
    """`(image, is main app, build dir)`; one unnamed image without sysbuild.
    Empty for a `domains.yaml` that does not parse."""
    if not (build / "domains.yaml").exists():
        return [(None, True, build)]
    parsed = parse_domains(_read(build / "domains.yaml") or "")
    if parsed is None:
        return []
    main, images = parsed
    return [(name, name == main, Path(directory)) for name, directory in images.items()]


def _slice_issues(sl: Slice, outcome, defines: Sequence[str], build_root: Path) -> list[Issue]:
    issues: list[Issue] = []
    images = _images(build_root / (sl.command.cwd or "") / "build")
    # The output does not say which image a warning belongs to, so with several
    # images Kconfig's reason is left out rather than given to the wrong one.
    warnings = outcome.kconfig_warnings if len(images) == 1 else ()
    for image, main_app, directory in images:
        requested = requested_symbols(defines, image, main_app=main_app)
        text = _read(directory / "zephyr" / ".config") if requested else None
        if text is None:
            continue
        for drop in dropped_defines(requested, parse_dotconfig(text)):
            deps = unsatisfied_dependencies(drop, warnings)
            message = dropped_define_message(sl.core_id, image, drop, deps)
            issues.append(Issue("build.define-not-applied", "warning", message))
    return issues


def _all_issues(
    plan: BuildPlan, outcomes: Sequence, slice_defines: Mapping[str, Sequence[str]], build_root: Path
) -> list[Issue]:
    """One warning per dropped symbol, for the slices that built.

    Only a succeeded slice: `west build` with `-D` always re-runs CMake, so its
    `.config` is this run's. A failed one may still hold an earlier run's. A
    slice whose command redirects the build dir (`-d`) is not checked."""
    issues: list[Issue] = []
    for sl, outcome in zip(plan.slices, outcomes, strict=True):
        defines = slice_defines.get(sl.core_id)
        if (
            defines
            and sl.backend == "zephyr"
            and sl.command is not None
            and outcome.status == "succeeded"
            and not build_dir_overridden(sl.command.args)
        ):
            issues.extend(_slice_issues(sl, outcome, defines, build_root))
    return issues


def dropped_define_issues(
    plan: BuildPlan, outcomes: Sequence, slice_defines: Mapping[str, Sequence[str]], build_root: Path
) -> list[Issue]:
    """[`_all_issues`], or nothing when the check itself breaks: a bug here must
    not fail a good build. The traceback goes to stderr, which is never the
    envelope channel, so the bug stays visible."""
    try:
        return _all_issues(plan, outcomes, slice_defines, build_root)
    except Exception:  # noqa: BLE001 -- see the docstring
        print(
            "note: tan could not check whether Kconfig kept the -D CONFIG_* values "
            f"(a tan bug; the build is not affected):\n{traceback.format_exc()}",
            file=sys.stderr,
        )
        return []
