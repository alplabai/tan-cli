# SPDX-License-Identifier: Apache-2.0
"""Warn when a user `-D CONFIG_*` did not survive Kconfig (tan-cli#1649).

Reads the `.config` files a build just produced; the comparison is
`tan.core.define_check`. Advisory: nothing here can fail a build.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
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
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _images(build: Path) -> Iterator[tuple[str | None, bool, Path]]:
    """`(image, is main app, build dir)`; one unnamed image without sysbuild.
    Yields nothing for a `domains.yaml` that does not parse."""
    if not (build / "domains.yaml").exists():
        yield None, True, build
        return
    parsed = parse_domains(_read(build / "domains.yaml") or "")
    if parsed is not None:
        main, images = parsed
        for name, directory in images.items():
            yield name, name == main, Path(directory)


def _slice_issues(sl: Slice, outcome, defines: Sequence[str], build_root: Path) -> list[Issue]:
    issues: list[Issue] = []
    for image, main_app, directory in _images(build_root / (sl.command.cwd or "") / "build"):
        requested = requested_symbols(defines, image, main_app=main_app)
        text = _read(directory / "zephyr" / ".config") if requested else None
        if text is None:
            continue
        for drop in dropped_defines(requested, parse_dotconfig(text)):
            deps = unsatisfied_dependencies(drop, outcome.kconfig_drops)
            message = dropped_define_message(sl.core_id, image, drop, deps)
            issues.append(Issue("build.define-not-applied", "warning", message))
    return issues


def dropped_define_issues(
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
