# SPDX-License-Identifier: Apache-2.0
"""Pure decisions for refusing a Clang build with no LLVM toolchain
(alp-sdk#3200 step 4, tan-cli#1634).

A `build.compiler: llvm` plan lists `llvm-toolchain` in an llvm slice's
`toolchain.components` and carries `executionPolicy.missingToolchainComponent:
fail`. `tan build` checks the LLVM toolchain the west child will see before
it runs west, and refuses with `tan bootstrap --toolchain llvm` as the fix.
It never downloads anything itself.

No IO here; `tan.commands.build.llvm_check` does the reads.
"""
from __future__ import annotations

from tan.core.build_plan import BuildPlan
from tan.core.plan_exec import PolicyAction
from tan.core.toolchain_llvm import LLVM_COMPONENT

#: The command every refusal names as the fix.
LLVM_INSTALL_COMMAND = "tan bootstrap --toolchain llvm"


def llvm_slice_ids(plan: BuildPlan) -> list[str]:
    """Core ids of the slices whose `toolchain.components` list
    `llvm-toolchain`, in plan order."""
    out = []
    for sl in plan.slices:
        toolchain = getattr(sl, "toolchain", None)
        components = toolchain.get("components") if isinstance(toolchain, dict) else None
        if isinstance(components, list) and LLVM_COMPONENT in components:
            out.append(sl.core_id)
    return out


def needs_llvm_check(plan: BuildPlan) -> list[str]:
    """The llvm slices to check, or `[]` when nothing needs checking.

    Limits, on purpose (alp-sdk emits nothing else today):
      * only `missingToolchainComponent: fail` is enforced. alp-sdk emits the
        key only with `fail`; `skip`, or no key (a GNU-only plan, or an SDK
        before alp-sdk#3200), asks for no check, and no slice is skipped;
      * only `llvm-toolchain` is checked. `minimal-sdk` and
        `arm-zephyr-eabi-toolchain` are the GNU SDK every Zephyr slice
        already needs, which the GNU toolchain checks cover."""
    policy = plan.execution_policy
    if policy is None or policy.missing_toolchain_component is not PolicyAction.FAIL:
        return []
    return llvm_slice_ids(plan)


def llvm_refusal_message(cores: list[str], where: str, reason: str, fix: str) -> str:
    """The `build.llvm-toolchain-missing` message: which cores asked for Clang,
    where tan looked, why that is not usable, and the fix."""
    names = ", ".join(f"`{c}`" for c in cores)
    return (
        f"board.yaml `build.compiler: llvm` builds core(s) {names} with Clang, but "
        f"{where} has no usable LLVM toolchain: {reason}. `tan build` does not download "
        f"toolchains -- {fix}, then build again (or set `build.compiler: gnu`)."
    )
