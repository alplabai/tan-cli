# SPDX-License-Identifier: Apache-2.0
"""`tan bootstrap`'s `west zephyr-export` phase (tan-cli#1616).

Registers the workspace's Zephyr as a CMake package, so that plain CMake can
find it without `ZEPHYR_BASE`. It runs AFTER the pip phase: since Zephyr v4.5.0
the command imports `jsonschema`, which that phase installs into the same venv
`west` runs from. Older Zephyr versions do not care about the order.
"""
from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # bootstrap_cmd imports THIS module, so no runtime import back
    from tan.commands.bootstrap_cmd import Log, Runner, VenvBin, Workspace

#: Issue-code suffix (`bootstrap.<suffix>`). Deliberately NOT a
#: `WORKSPACE_BLOCKING` member: `tan build` sets `ZEPHYR_BASE` itself, so the
#: workspace still does what it was bootstrapped for. Both alp-sdk bootstrap
#: scripts tolerate the failure for the same reason.
FAILED = "zephyr-export"


def _retry_command(argv: list[str], *, is_windows: bool) -> str:
    """`argv` as a line to paste: PowerShell on Windows (a quoted program path
    needs the `&` call operator there), a POSIX shell elsewhere."""
    if not is_windows:
        return shlex.join(argv)
    program, *args = argv
    head = f'& "{program}"' if " " in program else program
    return " ".join([head, *args])


def export_phase(ws: Workspace, venv: VenvBin, log: Log, runner: Runner) -> None:
    """Run the export; a failure is a recorded warning, never an abort. The
    caller skips this for `--no-west` and for a reused workspace, which tan
    leaves untouched."""
    # Late import: `bootstrap_cmd` imports this module, so a top-level import
    # would be circular.
    from tan.commands.bootstrap_cmd import _native, _west_argv

    args = list(ws.facts.west_export_args)
    log.line(f"Registering the Zephyr CMake package (west {' '.join(args)})")
    detail = runner.run(_west_argv(venv, args), cwd=ws.workspace_dir)
    if detail is None:
        return
    retry = _retry_command([_native(venv.west), *args], is_windows=ws.is_windows)
    tail = f" Captured output: {detail}" if detail else ""
    log.warn(
        FAILED,
        f"`west {' '.join(args)}` failed, so the Zephyr CMake package is not registered. "
        "`tan build` works without it; plain CMake, or `west build` without ZEPHYR_BASE "
        f"set, may not find Zephyr. To retry, run `{retry}` from "
        f"{_native(ws.workspace_dir)}. If the error is a missing Python module, the "
        "workspace's Python packages are not installed: run `tan bootstrap` without "
        f"`--no-pip` instead, which also retries this step.{tail}",
    )
