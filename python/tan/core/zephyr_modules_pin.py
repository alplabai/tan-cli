# SPDX-License-Identifier: Apache-2.0
"""Record the selected alp-sdk in the CMake cache (tan-cli#1656).

tan hands the `--sdk-root` checkout to Zephyr in the `EXTRA_ZEPHYR_MODULES`
environment variable. Zephyr reads that variable with `zephyr_get(... MERGE)`
(`cmake/modules/zephyr_module.cmake`), and a MERGE read never copies the
environment into the CMake cache. A later `cmake <build-dir>` from a plain shell
therefore saw no extra module, and `zephyr_module.py` fell back to the west
workspace's own alp-sdk, which has the same module name.

[`pin_extra_modules`] passes one list as `-DEXTRA_ZEPHYR_MODULES=...`, the CMake
variable Zephyr documents for this. Under sysbuild a global cache variable
reaches every image.

The rule: the SDK selected for this build is always last, and so wins. Of two
modules with one name `zephyr_module.py` keeps the LAST. Zephyr joins the cached
`EXTRA_ZEPHYR_MODULES`, the cached `ZEPHYR_EXTRA_MODULES` (its older spelling),
then the same two from the environment, and keeps the first of equal entries.
Anything in the older spelling would land after the SDK, so tan folds it into the
one list and clears it from the cache and from the child's environment.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_VAR = "EXTRA_ZEPHYR_MODULES"
_OLD_VAR = "ZEPHYR_EXTRA_MODULES"
_DEFINE = re.compile(rf"({_VAR}|{_OLD_VAR})(?::[A-Za-z]+)?=(.*)", re.DOTALL)


def _segments(value: str, windows: bool) -> list[str]:
    # `/` on Windows: sysbuild rewrites cache values through CMake lists, where
    # a backslash is an escape character.
    return [s.replace("\\", "/") if windows else s for s in value.split(";") if s]


def _split_defines(args: list[str]) -> tuple[dict[str, str], list[str]]:
    """`({variable: value}, other args)`: the module lists taken out of a CMake
    argv, in the `-DNAME=v` and the `-D NAME=v` form. CMake keeps the last."""
    given: dict[str, str] = {}
    rest: list[str] = []
    i = 0
    while i < len(args):
        two = args[i] == "-D" and i + 1 < len(args)
        text = args[i + 1] if two else args[i][2:] if args[i].startswith("-D") else ""
        width = 2 if two else 1
        if m := _DEFINE.fullmatch(text):
            given[m.group(1)] = m.group(2)
        else:
            rest.extend(args[i : i + width])
        i += width
    return given, rest


def pin_extra_modules(
    args: list[str],
    env: dict[str, str],
    sdk_root: Path | str | None = None,
    *,
    windows: bool = os.name == "nt",
) -> tuple[list[str], dict[str, str]]:
    """`(args, env)` for one `west build` spawn, with every module list folded into
    a single `-DEXTRA_ZEPHYR_MODULES=`: the user's `-D` lists, then the
    environment's, each entry once, and `sdk_root` moved to the end. Unchanged
    when `args` is not a `west build` or `env` names no module.

    `sdk_root` is moved, never added: a plan that pins a list without it keeps
    its own list ("plan wins"). `env` gets the same list as the define."""
    modules = [s for v in (_VAR, _OLD_VAR) for s in _segments(env.get(v, ""), windows)]
    if not modules or args[:1] != ["build"]:
        return args, env
    split = args.index("--") if "--" in args else len(args)
    given, rest = _split_defines(args[split + 1 :])
    user = [s for v in (_VAR, _OLD_VAR) for s in _segments(given.get(v, ""), windows)]
    merged = list(dict.fromkeys([*user, *modules]))
    if sdk_root is not None:
        sdk = _key(str(sdk_root), windows)
        merged.sort(key=lambda s: _key(s, windows) == sdk)  # stable: only the SDK moves
    value = ";".join(merged)
    child_env = {k: v for k, v in env.items() if k != _OLD_VAR}
    return (
        [*args[:split], "--", f"-U{_OLD_VAR}", f"-D{_VAR}={value}", *rest],
        {**child_env, _VAR: value},
    )


def _key(path: str, windows: bool) -> str:
    """One spelling per directory, for comparing only."""
    path = path.replace("\\", "/").casefold() if windows else path
    return path.rstrip("/")
