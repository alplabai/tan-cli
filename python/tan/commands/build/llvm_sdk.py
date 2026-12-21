# SPDX-License-Identifier: Apache-2.0
"""Which Zephyr SDK a Clang slice builds with, and does it hold LLVM
(alp-sdk#3200 step 4, tan-cli#1634).

The build-plan schema says the executor picks an SDK that has every listed
`toolchain.components`. For an llvm slice, in the order the west child gets
`ZEPHYR_SDK_INSTALL_DIR` (`tan.core.zephyr_env.zephyr_env_overrides`):

  1. the slice's own plan `env` pin: used as is, so it must hold LLVM;
  2. an inherited `ZEPHYR_SDK_INSTALL_DIR` that exists: used as is, same rule;
  3. host `zephyr-sdk*` installs CMake's own scan finds: fine when every one
     of them holds LLVM, since CMake may pick any of them;
  4. tan's verified store with a verified LLVM install: tan pins it for this
     slice, so a host SDK without LLVM (or several, not all with LLVM) does
     not decide the compiler;
  5. otherwise refused.

A host install was not installed by tan and has no stamp, so its
`llvm/bin/clang`, `llvm/bin/ld.lld` and `llvm/lib/clang-runtimes` are checked
directly. Tan's store must carry an LLVM stamp matching the pin as well
(`tan.core.toolchain_llvm.store_llvm_state`). Nothing here downloads.

Only `llvm-toolchain` is checked: `minimal-sdk` and `arm-zephyr-eabi-toolchain`
are the GNU SDK every Zephyr build already needs.
"""
from __future__ import annotations

import os
import platform
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from tan.commands.build.toolchain import (
    _read_manifest,
    _toolchain_store_dir,
    usable_host_toolchains,
    verified_store_dir,
)
from tan.core import toolchain_llvm as _llvm
from tan.core import toolchain_provision as _tp
from tan.core.llvm_build_gate import LLVM_INSTALL_COMMAND

_KEY = "ZEPHYR_SDK_INSTALL_DIR"
_HOST_TREE_REASON = "no llvm/bin/clang, llvm/bin/ld.lld and llvm/lib/clang-runtimes there"


@dataclass(frozen=True)
class LlvmSdk:
    """`ok` with `store_override` set means: pass tan's store as
    `ZEPHYR_SDK_INSTALL_DIR` for this slice. Not `ok` carries the refusal's
    `where` / `reason` / `fix`."""

    ok: bool
    where: str
    path: Path | None = None
    store_override: Path | None = None
    reason: str | None = None
    fix: str | None = None


def _exists(value: str | None) -> bool:
    if not value:
        return False
    try:
        return Path(value).exists()
    except OSError:
        return False


def _bootstrap_fix() -> str:
    if (os.environ.get("ALP_TOOLCHAIN_ROOT") or "").strip():
        return (
            f"ALP_TOOLCHAIN_ROOT is adopted, so install LLVM into that store yourself, "
            f"or unset ALP_TOOLCHAIN_ROOT and run `{LLVM_INSTALL_COMMAND}`"
        )
    return f"run `{LLVM_INSTALL_COMMAND}`"


def _pinned(path: Path, where: str, fix: str, is_windows: bool) -> LlvmSdk:
    if _llvm.llvm_tree_complete(path, is_windows=is_windows):
        return LlvmSdk(True, where, path)
    return LlvmSdk(False, where, path, reason=_HOST_TREE_REASON, fix=fix)


def _store(sdk_root: str | None, is_windows: bool) -> tuple[LlvmSdk, Path | None]:
    """tan's store verdict, and the store dir when it holds verified LLVM."""
    manifest = _read_manifest(sdk_root)
    store = verified_store_dir(sdk_root)
    if manifest is None or store is None:
        where = "tan's toolchain store"
        if manifest is not None:
            where = f"tan's toolchain store ({_toolchain_store_dir(manifest)})"
        reason = "the GNU Zephyr SDK it extends is not installed and verified for this alp-sdk pin"
        return LlvmSdk(False, where, reason=reason, fix=_bootstrap_fix()), None
    host = _tp.running_host_key(sys.platform, platform.machine())
    state = _llvm.store_llvm_state(store, manifest, host, is_windows=is_windows)
    where = f"tan's toolchain store ({store})"
    if state.installed:
        return LlvmSdk(True, where, store, store_override=store), store
    return LlvmSdk(False, where, store, reason=state.reason, fix=_bootstrap_fix()), None


def resolve_llvm_sdk(
    sdk_root: str | None,
    slice_env: Mapping[str, str],
    inherited: Callable[[str], str | None],
    *,
    is_windows: bool | None = None,
) -> LlvmSdk:
    """The SDK an llvm slice builds with, per the module docstring's order."""
    win = os.name == "nt" if is_windows is None else is_windows
    pin = slice_env.get(_KEY)
    if pin:
        return _pinned(
            Path(pin), f"the plan's {_KEY} pin ({pin})",
            "add the Zephyr SDK LLVM toolchain (`llvm/`) to that Zephyr SDK", win,
        )
    # A blank plan pin still pins: `zephyr_env_overrides` never fills the key
    # then, so the child gets "" and CMake scans the host, not the inherited dir.
    env_dir = inherited(_KEY) if _KEY not in slice_env else None
    if _exists(env_dir):
        return _pinned(
            Path(env_dir), f"{_KEY} ({env_dir})",
            f"add the Zephyr SDK LLVM toolchain (`llvm/`) to that Zephyr SDK, or unset {_KEY} "
            f"so tan's own store is used and {_bootstrap_fix()}", win,
        )
    hosts = usable_host_toolchains(sdk_root)
    with_llvm = [h for h in hosts if _llvm.llvm_tree_complete(h, is_windows=win)]
    if hosts and len(with_llvm) == len(hosts):
        return LlvmSdk(True, "the host Zephyr SDK", hosts[0] if len(hosts) == 1 else None)
    store, store_dir = _store(sdk_root, win)
    if store_dir is not None and _KEY in slice_env:
        # A blank plan pin: `zephyr_env_overrides` never fills a key the plan pins.
        store = LlvmSdk(
            False, store.where, store_dir,
            reason=f"the plan pins an empty {_KEY}, so tan cannot hand its store over",
            fix=f"drop the {_KEY} pin from the slice's env",
        )
        store_dir = None
    if store_dir is not None:
        return store
    if not hosts:
        return store
    names = ", ".join(h.as_posix() for h in hosts)
    if with_llvm:
        return LlvmSdk(
            False, f"the host Zephyr SDKs ({names})",
            reason="only some of them have llvm/, and CMake picks one by its own rules",
            fix=f"set {_KEY} to one that has llvm/, or {_bootstrap_fix()} so tan pins its own store "
                f"for the Clang cores",
        )
    return LlvmSdk(
        False, f"the host Zephyr SDK ({names})", hosts[0] if len(hosts) == 1 else None,
        reason=_HOST_TREE_REASON,
        fix=f"add the Zephyr SDK LLVM toolchain (`llvm/`) to that Zephyr SDK, or {_bootstrap_fix()} "
            f"so tan pins its own store for the Clang cores",
    )
