# SPDX-License-Identifier: Apache-2.0
"""Record the selected alp-sdk in the CMake cache (tan-cli#1656).

tan hands the `--sdk-root` checkout to Zephyr in the `EXTRA_ZEPHYR_MODULES`
environment variable. Zephyr reads that variable with `zephyr_get(... MERGE)`
(`cmake/modules/zephyr_module.cmake`), and a MERGE read never copies the
environment into the CMake cache. A later `cmake <build-dir>` from a plain shell
therefore saw no extra module, and `zephyr_module.py` fell back to the west
workspace's own alp-sdk, which has the same module name.

[`pin_extra_modules`] passes the same list as `-DEXTRA_ZEPHYR_MODULES=...`, the
CMake variable Zephyr documents for this. Under sysbuild a global cache variable
reaches every image. Order is load-bearing: of two modules with one name
`zephyr_module.py` keeps the LAST, and Zephyr merges cache before environment,
keeping the first of two equal entries. So the cached list ends with the
environment's list, in the environment's order, and the SDK stays last.
"""
from __future__ import annotations

import os
import re

_VAR = "EXTRA_ZEPHYR_MODULES"
#: Zephyr's older spelling, merged after `_VAR` within one scope.
_OLD_VAR = "ZEPHYR_EXTRA_MODULES"
_DEFINE = re.compile(rf"-D({_VAR}|{_OLD_VAR})(?::[A-Za-z]+)?=(.*)", re.DOTALL)


def _segments(value: str, windows: bool) -> list[str]:
    # `/` on Windows: sysbuild rewrites cache values through CMake lists, where
    # a backslash is an escape character.
    return [s.replace("\\", "/") if windows else s for s in value.split(";") if s]


def pin_extra_modules(
    args: list[str], env: dict[str, str], *, windows: bool = os.name == "nt"
) -> tuple[list[str], dict[str, str]]:
    """`(args, env)` for one `west build` spawn, with `env`'s module list also
    given as a single `-DEXTRA_ZEPHYR_MODULES=`. Unchanged when `args` is not a
    `west build` or `env` names no module.

    A module list already in `args` (a user `-D`, either spelling) is folded into
    that one define, ahead of the environment's entries, as Zephyr would merge
    it. `env` keeps the variable, spelled like the define so Zephyr de-duplicates
    the two."""
    modules = _segments(env.get(_VAR, ""), windows)
    if not modules or args[:1] != ["build"]:
        return args, env
    split = args.index("--") + 1 if "--" in args else len(args)
    # CMake keeps the last `-D` of a name.
    given: dict[str, str] = {}
    rest: list[str] = []
    for arg in args[split:]:
        m = _DEFINE.fullmatch(arg)
        if m is None:
            rest.append(arg)
        else:
            given[m.group(1)] = m.group(2)
    user = _segments(f"{given.get(_VAR, '')};{given.get(_OLD_VAR, '')}", windows)
    merged = [*dict.fromkeys(s for s in user if s not in modules), *modules]
    head = args[:split] if "--" in args else [*args, "--"]
    return (
        [*head, f"-D{_VAR}={';'.join(merged)}", *rest],
        {**env, _VAR: ";".join(modules)},
    )
