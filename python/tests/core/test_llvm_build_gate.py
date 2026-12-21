# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3200 step 4: which plans ask for an LLVM check, and the
`executionPolicy.missingToolchainComponent` parse. Pure, hermetic."""
from __future__ import annotations

import json

import pytest

from tan.core.build_plan import PlanParseError, parse_build_plan
from tan.core.llvm_build_gate import llvm_refusal_message, llvm_slice_ids, needs_llvm_check
from tan.core.plan_exec import PolicyAction

_LLVM_TOOLCHAIN = {
    "targetTriple": "arm-zephyr-eabi", "compiler": "clang", "sysroot": None,
    "id": "arm-zephyr-eabi", "variant": "zephyr/llvm",
    "components": ["minimal-sdk", "arm-zephyr-eabi-toolchain", "llvm-toolchain"],
}
_GNU_TOOLCHAIN = {
    "targetTriple": "arm-zephyr-eabi", "compiler": "arm-zephyr-eabi-gcc", "sysroot": None,
    "id": "arm-zephyr-eabi",
}


def _slice(core_id: str, toolchain: dict) -> dict:
    return {
        "coreId": core_id, "backend": "zephyr", "buildDir": f"build/{core_id}", "appDir": None,
        "configArtefacts": [], "toolchain": toolchain,
        "artifacts": {"elf": None, "map": None, "bin": None, "sizeReport": None,
                      "symbols": None, "compileCommands": None},
        "debug": {"console": "uart", "probe": None},
        "command": {"tool": "west", "args": ["build"], "cwd": f"build/{core_id}"},
        "env": {}, "envAppendPath": {},
    }


def _plan(slices: list[dict], component_policy: str | None = "fail") -> str:
    policy = {"unknownBackend": "fail", "missingTool": "skip", "nullCommand": "skip"}
    if component_policy is not None:
        policy["missingToolchainComponent"] = component_policy
    return json.dumps({
        "schemaVersion": 1, "generatedBy": "test", "boardYaml": "board.yaml", "sku": "E1M-TEST",
        "buildRoot": "build", "executionPolicy": policy, "slices": slices,
        "sharedArtefacts": [], "warnings": [],
    })


def test_the_policy_key_parses() -> None:
    plan = parse_build_plan(_plan([_slice("m55_he", _LLVM_TOOLCHAIN)]))
    assert plan.execution_policy.missing_toolchain_component is PolicyAction.FAIL


def test_a_plan_without_the_key_parses_to_none() -> None:
    plan = parse_build_plan(_plan([_slice("m55_he", _GNU_TOOLCHAIN)], None))
    assert plan.execution_policy.missing_toolchain_component is None


def test_an_unknown_policy_value_is_a_coded_parse_error() -> None:
    with pytest.raises(PlanParseError) as err:
        parse_build_plan(_plan([_slice("m55_he", _LLVM_TOOLCHAIN)], "ignore"))
    assert err.value.code == "build.plan-invalid"
    assert "executionPolicy.missingToolchainComponent" in err.value.message


def test_only_slices_listing_llvm_toolchain_are_named() -> None:
    plan = parse_build_plan(_plan([
        _slice("m55_hp", _LLVM_TOOLCHAIN), _slice("m55_he", _GNU_TOOLCHAIN),
        _slice("a32", {"id": None, "components": ["minimal-sdk"]}),
    ]))
    assert llvm_slice_ids(plan) == ["m55_hp"]
    assert needs_llvm_check(plan) == ["m55_hp"]


def test_a_gnu_plan_needs_no_check() -> None:
    assert needs_llvm_check(parse_build_plan(_plan([_slice("m55_he", _GNU_TOOLCHAIN)], None))) == []


@pytest.mark.parametrize("policy", [None, "skip"])
def test_only_a_fail_policy_is_enforced(policy) -> None:
    plan = parse_build_plan(_plan([_slice("m55_he", _LLVM_TOOLCHAIN)], policy))
    assert needs_llvm_check(plan) == []


def test_the_message_names_cores_place_reason_and_fix() -> None:
    msg = llvm_refusal_message(["m55_hp", "m55_he"], "tan's toolchain store (/s)", "LLVM is not installed",
                               "run `tan bootstrap --toolchain llvm`")
    assert msg == (
        "board.yaml `build.compiler: llvm` builds core(s) `m55_hp`, `m55_he` with Clang, but "
        "tan's toolchain store (/s) has no usable LLVM toolchain: LLVM is not installed. "
        "`tan build` does not download toolchains -- run `tan bootstrap --toolchain llvm`, "
        "then build again (or set `build.compiler: gnu`)."
    )
