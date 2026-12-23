# SPDX-License-Identifier: Apache-2.0
"""`tan bootstrap`'s `west zephyr-export` phase (tan-cli#1616).

Registers the workspace's Zephyr as a CMake package, so that plain CMake can
find it without `ZEPHYR_BASE`. It runs AFTER the pip phase: since Zephyr v4.5.0
the command imports `jsonschema`, which that phase installs into the same venv
`west` runs from. Older Zephyr versions do not care about the order.
"""
from __future__ import annotations

import re
import shlex
from typing import TYPE_CHECKING

from tan.commands.bootstrap_sdk_registry import package_location
from tan.core.bootstrap import parse_zephyr_version_file

if TYPE_CHECKING:  # bootstrap_cmd imports THIS module, so no runtime import back
    from tan.commands.bootstrap_cmd import Log, Runner, VenvBin, Workspace

#: Issue-code suffix (`bootstrap.<suffix>`). Deliberately NOT a
#: `WORKSPACE_BLOCKING` member: `tan build` sets `ZEPHYR_BASE` itself and never
#: reads the registration. Both alp-sdk bootstrap scripts tolerate the failure
#: for the same reason.
FAILED = "zephyr-export"

#: Enough of the child's output to hold every chained traceback: a failed import
#: prints 45 lines, and the cause is the FIRST exception, not the last.
_OUTPUT_LINES = 200

#: The line that ends a Python traceback, e.g. `ModuleNotFoundError: No module
#: named 'x'`. Source lines and frames are indented, so column 0 excludes them.
_EXCEPTION_LINE = re.compile(r"[A-Za-z_][\w.]*(?:Error|Exception)(?::.*)?")

#: PowerShell ends a single-quoted string at any of these; doubling escapes them.
_POWERSHELL_QUOTES = re.compile("(['\u2018\u2019\u201a\u201b])")


def _cause(detail: str) -> str:
    """The first exception in a `capture_tail` result, because west reports a
    failed import with two more tracebacks after it that say nothing about the
    cause. Output without a traceback keeps its last four lines."""
    lines = detail.split(" | ")
    return next((line for line in lines if _EXCEPTION_LINE.fullmatch(line)), " | ".join(lines[-4:]))


def _retry_command(program: str, args: list[str], *, is_windows: bool) -> str:
    """The command line to paste: PowerShell on Windows, a POSIX shell elsewhere."""
    if not is_windows:
        return shlex.join([program, *args])
    quoted = _POWERSHELL_QUOTES.sub(r"\1\1", program)
    return " ".join([f"& '{quoted}'", *args])


def _exported_packages(ws: Workspace, runner: Runner, pin: str) -> tuple[str, ...]:
    """The CMake packages `west zephyr-export` registers. Before v4.5.0 it also
    ran `zephyrunittest-package`'s script; v4.5.0 removed that package. The
    workspace's Zephyr decides, except in a dry run whose `west update` would
    first bring in another version (or the first one): then `pin` decides."""
    zephyr = ws.workspace_dir / "zephyr"
    if runner.dry_run:
        try:
            version = parse_zephyr_version_file((zephyr / "VERSION").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            version = None
        if version is None or (pin and version != pin):
            older = bool(pin) and tuple(int(n) for n in pin.split(".")[:2]) < (4, 5)
            return ("Zephyr", "ZephyrUnittest") if older else ("Zephyr",)
    script = zephyr / "share" / "zephyrunittest-package" / "cmake" / "zephyr_export.cmake"
    return ("Zephyr", "ZephyrUnittest") if script.is_file() else ("Zephyr",)


def export_phase(ws: Workspace, venv: VenvBin, log: Log, runner: Runner, *, pin: str) -> None:
    """Run the export; a failure is a recorded warning, never an abort. The
    caller skips this for `--no-west` and for a reused workspace, which tan
    leaves untouched. `pin` is the SDK's Zephyr pin, `MAJOR.MINOR.PATCH` or `""`."""
    # Late import: `bootstrap_cmd` imports this module, so a top-level import
    # would be circular.
    from tan.commands.bootstrap_cmd import _native, _west_argv

    args = list(ws.facts.west_export_args)
    for package in _exported_packages(ws, runner, pin):
        runner.outside.add(
            package_location(package), "gets an entry for this workspace's Zephyr (CMake package registry)"
        )
    log.line(f"Registering the Zephyr CMake package (west {' '.join(args)})")
    detail = runner.run(_west_argv(venv, args), cwd=ws.workspace_dir, tail_lines=_OUTPUT_LINES)
    if detail is None:
        return
    retry = _retry_command(_native(venv.west), args, is_windows=ws.is_windows)
    shell = " in PowerShell" if ws.is_windows else ""
    tail = f" Captured output: {_cause(detail)}" if detail else ""
    log.warn(
        FAILED,
        f"`west {' '.join(args)}` failed, so this workspace's Zephyr could not be registered "
        "as a CMake package (an earlier registration, if any, is unchanged). `tan build` does "
        "not use the registration, but plain CMake, or `west build` without ZEPHYR_BASE set, "
        "may not find this Zephyr. If a Python module is missing, `tan build` can fail too: "
        "re-run `tan bootstrap` (without `--no-pip`). Otherwise, retry from "
        f"{_native(ws.workspace_dir)}{shell}: `{retry}`.{tail}",
    )
