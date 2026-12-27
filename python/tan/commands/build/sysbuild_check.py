# SPDX-License-Identifier: Apache-2.0
"""Warn when `tan build --board` left out a project's sysbuild images (tan-cli#1758).

The plain route runs `west build` without `--sysbuild`. A project that uses
sysbuild to build more images (a boot loader, say) gets the application alone,
and west reports success. Advisory: nothing here can fail a build.
"""
from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path

from tan.core.build_plan import BuildPlan, Slice
from tan.core.plain_zephyr_plan import plain_route_target
from tan.core.plan_exec import assemble_slice_env
from tan.core.venv import west_workspace_dir
from tan.core.zephyr_modules_pin import pin_extra_modules
from tan.envelope import Issue

#: What PowerShell passes on unchanged without quotes.
_POWERSHELL_PLAIN = re.compile(r"[A-Za-z0-9_./:=@-]+")
#: PowerShell reads the typographic single quotes as `'` too.
_POWERSHELL_QUOTE = re.compile("(['\u2018\u2019\u201a\u201b])")


def _powershell_safe(arg: str) -> bool:
    """Whether every PowerShell version hands `arg` to a program unchanged.
    Before 7.3 an inner `"` is not escaped, and a final `\\` in an argument
    with a space escapes the closing quote PowerShell adds."""
    return '"' not in arg and not (arg.endswith("\\") and any(c.isspace() for c in arg))


def _powershell_quote(arg: str) -> str:
    # A `-D` is always quoted: unquoted, PowerShell can split it at a `.`.
    if _POWERSHELL_PLAIN.fullmatch(arg) and not arg.startswith("-D"):
        return arg
    return "'" + _POWERSHELL_QUOTE.sub(r"\1\1", arg) + "'"


def _sysbuild_files(app: Path) -> list[str]:
    """How the message names what the project has; empty when it has neither."""
    found = []
    if (app / "sysbuild.conf").is_file():
        found.append("`sysbuild.conf`")
    if (app / "sysbuild").is_dir():
        found.append("a `sysbuild/` folder")
    return found


def _defines(sl: Slice, sdk_root: str | None) -> list[str]:
    """The `-D` args of tan's own `west build`, without the interpreter it pins:
    the user's, and the module list merged exactly as for the build tan ran."""
    env = assemble_slice_env(sl.env, sl.env_append_path, os.environ.get, [])
    args, _ = pin_extra_modules(
        list(sl.command.args), {**os.environ, **dict(env)},
        Path(sdk_root) if sdk_root is not None else None,
    )
    return [
        a for a in args[args.index("--") + 1 :]
        if a.startswith("-D") and not a.startswith("-DPython3_EXECUTABLE=")
    ]


def _how_to_build(sl: Slice, board: str, build_root: Path, sdk_root: str | None) -> str:
    """The sentences that carry the `west build --sysbuild` command."""
    workspace = west_workspace_dir(str(build_root), Path(sdk_root) if sdk_root else None)
    # A build folder of its own: never tan's, never west's default `build/`.
    folder = f"build-sysbuild-{Path(sl.app_dir).name}"
    if workspace is not None:
        folder = (workspace / folder).as_posix()
    # `auto` empties that folder when it holds another board's or project's build.
    command = [
        "west", "build", "-p", "auto", "--sysbuild", "-d", folder, "-b", board, sl.app_dir
    ]
    defines = _defines(sl, sdk_root)
    powershell = sys.platform == "win32"
    left_out = [d for d in defines if powershell and not _powershell_safe(d)]
    defines = [d for d in defines if d not in left_out]
    if defines:
        command += ["--", *defines]
    text = " ".join(map(_powershell_quote, command)) if powershell else shlex.join(command)
    place = f"`{workspace}`" if workspace is not None else "your west workspace"
    if powershell:
        place = f"PowerShell in {place}"
    how = f"To build all images, run this in {place}: `{text}`."
    if left_out:
        how += (
            " The command leaves out "
            + " and ".join(f"`{d}`" for d in left_out)
            + ", because PowerShell versions differ in how they pass it on. Add "
            f"{'it' if len(left_out) == 1 else 'them'} to the command before you run it, "
            "quoted for your version."
        )
    return how


def sysbuild_not_run_issues(
    plan: BuildPlan, outcomes: Sequence, build_root: Path, sdk_root: str | None
) -> list[Issue]:
    """One warning for a `--board` build that succeeded without sysbuild although
    the project has sysbuild files. A west workspace with `build.sysbuild` set
    runs sysbuild anyway and writes `domains.yaml`, so it gets no warning."""
    target = plain_route_target(plan)
    if target is None or outcomes[0].status != "succeeded":
        return []
    (sl,) = plan.slices
    try:
        files = _sysbuild_files(Path(sl.app_dir))
        if not files or (build_root / sl.command.cwd / "build" / "domains.yaml").exists():
            return []
        how = _how_to_build(sl, target[0], build_root, sdk_root)
    except OSError:
        return []
    verb = "is" if len(files) == 1 else "are"
    return [
        Issue(
            "build.sysbuild-not-run",
            "warning",
            f"Only the application was built. This project has {' and '.join(files)}, which "
            f"{verb} for building more images, such as a boot loader, and `tan build --board` "
            f"does not build them. Do not flash this build. {how}",
        )
    ]
