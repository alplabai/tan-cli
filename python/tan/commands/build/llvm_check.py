# SPDX-License-Identifier: Apache-2.0
"""Refuse a `build.compiler: llvm` build before west runs when the Zephyr SDK
a Clang slice would build with has no LLVM toolchain (alp-sdk#3200 step 4,
tan-cli#1634), and tell the executor which slices must get tan's own store.

Which SDK that is, per slice, is `tan.commands.build.llvm_sdk.resolve_llvm_sdk`.
Nothing here downloads anything; pure decisions are in
`tan.core.llvm_build_gate`.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from tan.commands.build.llvm_sdk import resolve_llvm_sdk
from tan.core.build_plan import BuildPlan
from tan.core.llvm_build_gate import llvm_refusal_message, llvm_slice_ids, needs_llvm_check


def llvm_toolchain_refusal(
    plan: BuildPlan,
    sdk_root: str | None,
    inherited: Callable[[str], str | None] = os.environ.get,
) -> str | None:
    """The `build.llvm-toolchain-missing` message, or `None` when the plan
    asks for no LLVM check or every Clang slice's SDK holds LLVM. Slices that
    fail the same way are named together, and every such group is reported."""
    cores = set(needs_llvm_check(plan))
    if not cores:
        return None
    failures: dict[tuple[str, str, str], list[str]] = {}
    for sl in plan.slices:
        if sl.core_id not in cores:
            continue
        sdk = resolve_llvm_sdk(sdk_root, sl.env, inherited)
        if not sdk.ok:
            failures.setdefault((sdk.where, sdk.reason or "", sdk.fix or ""), []).append(sl.core_id)
    if not failures:
        return None
    return " ".join(
        llvm_refusal_message(failed, where, reason, fix)
        for (where, reason, fix), failed in failures.items()
    )


def llvm_store_overrides(
    plan: BuildPlan,
    sdk_root: str | None,
    inherited: Callable[[str], str | None],
) -> dict[str, Path]:
    """Core id -> tan's store, for every Clang slice whose SDK resolves to
    tan's own store: the executor passes it as that slice's
    `ZEPHYR_SDK_INSTALL_DIR` even when a host SDK without LLVM exists."""
    ids = set(llvm_slice_ids(plan))
    out: dict[str, Path] = {}
    for sl in plan.slices:
        if sl.core_id in ids:
            sdk = resolve_llvm_sdk(sdk_root, sl.env, inherited)
            if sdk.ok and sdk.store_override is not None:
                out[sl.core_id] = sdk.store_override
    return out
