# SPDX-License-Identifier: Apache-2.0
"""Refuse a `build.compiler: llvm` build before west runs when the LLVM
toolchain is not there (alp-sdk#3200 step 4, tan-cli#1634).

The check follows the Zephyr SDK the west child will get, in the order
`execute_slices` hands it over (`tan.core.zephyr_env.zephyr_env_overrides`):

  1. an inherited `ZEPHYR_SDK_INSTALL_DIR` naming an existing directory,
  2. else a usable host `zephyr-sdk*` install CMake's own scan finds,
  3. else tan's own verified store, where `tan bootstrap --toolchain llvm`
     installs `llvm/` and writes `.alp-toolchain-stamp.llvm-toolchain.json`.

A host install (1, 2) was not installed by tan and has no stamp, so its
`llvm/bin/clang`, `llvm/bin/ld.lld` and `llvm/lib/clang-runtimes` are checked
directly. Tan's store needs a stamp matching the pin as well. Nothing here
downloads anything; pure decisions are in `tan.core.llvm_build_gate`.
"""
from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

from tan.commands.build.toolchain import (
    _read_manifest,
    _read_text_or_none,
    _toolchain_store_dir,
    usable_host_toolchains,
    verified_store_dir,
)
from tan.core import toolchain_llvm as _llvm
from tan.core import toolchain_provision as _tp
from tan.core.build_plan import BuildPlan
from tan.core.llvm_build_gate import LLVM_INSTALL_COMMAND, llvm_refusal_message, needs_llvm_check

_HOST_TREE_REASON = "no llvm/bin/clang, llvm/bin/ld.lld and llvm/lib/clang-runtimes there"


def _store_adopted() -> bool:
    return bool((os.environ.get("ALP_TOOLCHAIN_ROOT") or "").strip())


def _bootstrap_fix() -> str:
    if _store_adopted():
        return (
            f"ALP_TOOLCHAIN_ROOT is adopted, so install LLVM into that store yourself, "
            f"or unset ALP_TOOLCHAIN_ROOT and run `{LLVM_INSTALL_COMMAND}`"
        )
    return f"run `{LLVM_INSTALL_COMMAND}`"


def _host_fix(instead: str) -> str:
    return (
        f"add the Zephyr SDK LLVM toolchain (`llvm/`) to that Zephyr SDK, or {instead} so "
        f"tan's own store is used and run `{LLVM_INSTALL_COMMAND}`"
    )


def _store_refusal(cores: list[str], sdk_root: str | None, is_windows: bool) -> str | None:
    manifest = _read_manifest(sdk_root)
    store = verified_store_dir(sdk_root)
    if manifest is None or store is None:
        where = "tan's toolchain store"
        if manifest is not None:
            where = f"tan's toolchain store ({_toolchain_store_dir(manifest)})"
        return llvm_refusal_message(
            cores, where,
            "the GNU Zephyr SDK it extends is not installed and verified for this alp-sdk pin",
            _bootstrap_fix(),
        )
    host = _tp.running_host_key(sys.platform, platform.machine())
    text = _read_text_or_none(store / _llvm.LLVM_STAMP_FILENAME)
    stamp = _llvm.parse_llvm_stamp(text) if text is not None else None
    tree = store / _llvm.LLVM_DIR
    if stamp is None and not tree.exists():
        reason = "LLVM is not installed (it is opt-in)"
    else:
        verdict = _llvm.llvm_stamp_verdict(stamp, manifest, host)
        complete = _llvm.llvm_tree_complete(store, is_windows=is_windows)
        if verdict is _llvm.LlvmVerdict.MATCH and complete:
            return None
        reason = (
            "its clang, ld.lld or lib/clang-runtimes is gone"
            if verdict is _llvm.LlvmVerdict.MATCH
            else _llvm.llvm_mismatch_reason(verdict, stamp, manifest, host)
        )
    return llvm_refusal_message(cores, f"tan's toolchain store ({store})", reason, _bootstrap_fix())


def llvm_toolchain_refusal(plan: BuildPlan, sdk_root: str | None) -> str | None:
    """The `build.llvm-toolchain-missing` message, or `None` when the plan
    asks for no LLVM check or the LLVM toolchain is there."""
    cores = needs_llvm_check(plan)
    if not cores:
        return None
    is_windows = os.name == "nt"
    env_dir = os.environ.get("ZEPHYR_SDK_INSTALL_DIR")
    if env_dir and Path(env_dir).is_dir():
        if _llvm.llvm_tree_complete(Path(env_dir), is_windows=is_windows):
            return None
        return llvm_refusal_message(
            cores, f"ZEPHYR_SDK_INSTALL_DIR ({env_dir})", _HOST_TREE_REASON,
            _host_fix("unset ZEPHYR_SDK_INSTALL_DIR"),
        )
    hosts = usable_host_toolchains(sdk_root)
    if hosts:
        if any(_llvm.llvm_tree_complete(h, is_windows=is_windows) for h in hosts):
            return None
        names = ", ".join(h.as_posix() for h in hosts)
        return llvm_refusal_message(
            cores, f"the host Zephyr SDK ({names})", _HOST_TREE_REASON,
            _host_fix("move it out of the scanned directories"),
        )
    return _store_refusal(cores, sdk_root, is_windows)
