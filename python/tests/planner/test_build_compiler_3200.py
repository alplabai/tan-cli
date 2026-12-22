# SPDX-License-Identifier: Apache-2.0
"""Project-wide `build.compiler: gnu | llvm` (alp-sdk#3200, alp-sdk#3216 at
`0d2018149`; tan-cli#1634), ported into `tan/planner/`.

The unit tests run with no alp-sdk checkout (`bound_sdk_root` binds a stub).
The parity tests at the bottom emit alp-sdk's own `tests/fixtures/
compiler-llvm{,-dual}` boards and compare the compiler-bearing fields with
alp-sdk's `emit-snapshots`; they skip unless `ALP_SDK_ROOT` names an alp-sdk
at or after alp-sdk#3216.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.planner._baremetal_support import SDK, bound_sdk_root, slice_of  # noqa: F401

_COMPONENTS = ["minimal-sdk", "arm-zephyr-eabi-toolchain", "llvm-toolchain"]


@pytest.fixture
def compiler(bound_sdk_root, monkeypatch):  # noqa: F811 -- binds the planner root first
    from tan.planner import compiler as mod

    monkeypatch.setattr(mod, "_pinned_components", lambda: frozenset(_COMPONENTS))
    return mod


# --- resolution --------------------------------------------------------------

@pytest.mark.parametrize("project_wide,want", [(None, "gnu"), ("gnu", "gnu"), ("llvm", "llvm")])
def test_zephyr_slice_gets_the_project_value(compiler, project_wide, want) -> None:
    assert compiler.resolve_compiler(slice_of("zephyr"), project_wide) == want


@pytest.mark.parametrize("os_", ["yocto", "baremetal", "off"])
def test_a_non_zephyr_slice_gets_gnu_never_an_error(compiler, os_) -> None:
    assert compiler.resolve_compiler(slice_of(os_), "llvm") == "gnu"


def test_is_llvm_needs_a_zephyr_slice(compiler) -> None:
    assert compiler.is_llvm(slice_of("zephyr", compiler="llvm"))
    assert not compiler.is_llvm(slice_of("zephyr"))
    assert not compiler.is_llvm(slice_of("baremetal", compiler="llvm"))


# --- validation --------------------------------------------------------------

@pytest.mark.parametrize("value", ["llvm", "LLVM", "Clang", " clang ", "zephyr/llvm", "Zephyr/LLVM"])
def test_a_compiler_spelled_as_toolchain_is_refused(bound_sdk_root, value) -> None:  # noqa: F811
    from tan.planner.models import OrchestratorError
    from tan.planner.validate import _enforce_compiler_choice

    with pytest.raises(OrchestratorError) as err:
        _enforce_compiler_choice(slice_of("zephyr", toolchain=value))
    assert str(err.value) == (
        f"core 'm55_he': `toolchain: {value}` names a compiler, but `toolchain` is the "
        f"target identity (e.g. arm-zephyr-eabi) and never selected Clang -- the build "
        f"ran GCC.  Set the project-wide `build.compiler: llvm` and drop the "
        f"`toolchain:` override."
    )


def test_an_unknown_compiler_is_refused(bound_sdk_root) -> None:  # noqa: F811
    from tan.planner.models import OrchestratorError
    from tan.planner.validate import _enforce_compiler_choice

    with pytest.raises(OrchestratorError, match="compiler 'msvc' is not gnu or llvm"):
        _enforce_compiler_choice(slice_of("zephyr", compiler="msvc"))


def test_an_off_core_is_not_checked(bound_sdk_root) -> None:  # noqa: F811
    from tan.planner.validate import _enforce_compiler_choice

    _enforce_compiler_choice(slice_of("off", toolchain="llvm", compiler="msvc"))
    _enforce_compiler_choice(slice_of("zephyr", toolchain="arm-zephyr-eabi", compiler="llvm"))


# --- west args ---------------------------------------------------------------

def test_a_gnu_zephyr_slice_carries_only_the_request(compiler) -> None:
    assert compiler.zephyr_compiler_defines(slice_of("zephyr"), None) == [
        "-DALP_REQUESTED_COMPILER=gnu"]
    assert compiler.zephyr_compiler_defines(slice_of("zephyr"), "app") == [
        "-DALP_REQUESTED_COMPILER=gnu"]


def test_llvm_under_sysbuild_scopes_the_variant_to_the_app_image(compiler) -> None:
    assert compiler.zephyr_compiler_defines(slice_of("zephyr", compiler="llvm"), "blinky") == [
        "-Dblinky_ZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-DALP_REQUESTED_COMPILER=llvm",
    ]


def test_llvm_without_sysbuild_uses_the_bare_variant(compiler) -> None:
    assert compiler.zephyr_compiler_defines(slice_of("zephyr", compiler="llvm"), None) == [
        "-DZEPHYR_TOOLCHAIN_VARIANT=zephyr/llvm",
        "-DALP_REQUESTED_COMPILER=llvm",
    ]


def test_a_non_zephyr_slice_gets_no_compiler_args(compiler) -> None:
    assert compiler.zephyr_compiler_defines(slice_of("baremetal", compiler="llvm"), None) == []


# --- plan keys ---------------------------------------------------------------

def test_a_gnu_slice_keeps_exactly_four_toolchain_keys(compiler) -> None:
    from tan.planner.buildplan import _slice_toolchain

    assert _slice_toolchain(slice_of("zephyr", toolchain="arm-zephyr-eabi")) == {
        "targetTriple": "arm-zephyr-eabi",
        "compiler": "arm-zephyr-eabi-gcc",
        "sysroot": None,
        "id": "arm-zephyr-eabi",
    }


def test_an_llvm_slice_names_clang_variant_and_components(compiler) -> None:
    from tan.planner.buildplan import _slice_toolchain

    got = _slice_toolchain(slice_of("zephyr", toolchain="arm-zephyr-eabi", compiler="llvm"))
    assert got == {
        "targetTriple": "arm-zephyr-eabi",
        "compiler": "clang",
        "sysroot": None,
        "id": "arm-zephyr-eabi",
        "variant": "zephyr/llvm",
        "components": _COMPONENTS,
    }


def test_an_llvm_slice_with_no_toolchain_is_refused(compiler) -> None:
    from tan.planner.models import OrchestratorError

    with pytest.raises(OrchestratorError, match="build.compiler is llvm but the core has no"):
        compiler.toolchain_components(slice_of("zephyr", compiler="llvm"))


def test_an_unpinned_component_is_refused(compiler) -> None:
    from tan.planner.models import OrchestratorError

    with pytest.raises(OrchestratorError, match=r"pins no \['riscv64-zephyr-elf-toolchain'\]"):
        compiler.toolchain_components(
            slice_of("zephyr", toolchain="riscv64-zephyr-elf", compiler="llvm"))


def test_missing_toolchain_component_is_emitted_only_for_components(compiler) -> None:
    from tan.planner.buildplan import _EXECUTION_POLICY, _execution_policy

    gnu = {"toolchain": {"id": "arm-zephyr-eabi"}}
    llvm = {"toolchain": {"id": "arm-zephyr-eabi", "components": _COMPONENTS}}
    assert _execution_policy([gnu]) == _EXECUTION_POLICY
    assert "missingToolchainComponent" not in _execution_policy([gnu])
    assert _execution_policy([gnu, llvm]) == {
        **_EXECUTION_POLICY, "missingToolchainComponent": "fail"}


# --- parity with alp-sdk's emit (needs ALP_SDK_ROOT at or after alp-sdk#3216) --

_FIXTURES = ("compiler-llvm", "compiler-llvm-dual")


def _has_fixture(name: str) -> bool:
    return SDK is not None and (SDK / "tests" / "fixtures" / name / "board.yaml").is_file()


def _emit(name: str) -> dict:
    from tan.planner.buildplan import emit_build_plan
    from tan.planner.loader import load_board_yaml

    board = SDK / "tests" / "fixtures" / name / "board.yaml"
    project = load_board_yaml(board)
    return json.loads(emit_build_plan(project, board_yaml=board, build_root=Path("build")))


def _compiler_fields(plan: dict) -> dict:
    return {
        "executionPolicy": plan["executionPolicy"],
        "slices": {
            s["coreId"]: {"toolchain": s["toolchain"], "args": s["command"]["args"]}
            for s in plan["slices"]
        },
    }


@pytest.mark.parametrize("name", _FIXTURES)
def test_the_emit_matches_alp_sdk_snapshot(bound_sdk_root, name) -> None:  # noqa: F811
    if not _has_fixture(name):
        pytest.skip(f"ALP_SDK_ROOT has no tests/fixtures/{name} (alp-sdk before #3216)")
    snap = SDK / "tests" / "fixtures" / "emit-snapshots" / f"{name}.build-plan.snap"
    want = json.loads(snap.read_text(encoding="utf-8"))
    got = _emit(name)
    assert _compiler_fields(got) == _compiler_fields(want)


def test_a_default_project_requests_gnu(bound_sdk_root) -> None:  # noqa: F811
    """No camera shield in this example, so the request and the PSA key-slot
    count (alp-sdk#3217) are the last args."""
    board = SDK / "examples" / "multicore" / "mproc-mailbox" / "board.yaml" if SDK else None
    if board is None or not board.is_file():
        pytest.skip("ALP_SDK_ROOT has no examples/multicore/mproc-mailbox")
    from tan.planner.buildplan import emit_build_plan
    from tan.planner.loader import load_board_yaml

    plan = json.loads(emit_build_plan(load_board_yaml(board), board_yaml=board,
                                      build_root=Path("build")))
    zephyr = [s for s in plan["slices"] if s["backend"] == "zephyr"]
    assert zephyr
    for s in zephyr:
        assert s["command"]["args"][-2:] == [
            "-DALP_REQUESTED_COMPILER=gnu", "-DALP_PSA_KEY_SLOTS="]
        assert set(s["toolchain"]) == {"targetTriple", "compiler", "sysroot", "id"}
        assert not any("ZEPHYR_TOOLCHAIN_VARIANT" in a for a in s["command"]["args"])
    assert "missingToolchainComponent" not in plan["executionPolicy"]


def test_the_loader_refuses_toolchain_llvm(bound_sdk_root, tmp_path) -> None:  # noqa: F811
    if not _has_fixture("compiler-llvm"):
        pytest.skip("ALP_SDK_ROOT has no tests/fixtures/compiler-llvm (alp-sdk before #3216)")
    from tan.planner.loader import load_board_yaml
    from tan.planner.models import OrchestratorError

    app = (SDK / "examples" / "multicore" / "mproc-mailbox" / "peer").as_posix()
    board = tmp_path / "board.yaml"
    board.write_text(
        "som:\n  sku: E1M-AEN801\n  hw_rev: r2\npreset: e1m-evk\n"
        "cores:\n  a32_cluster:\n    os: \"off\"\n  m55_hp:\n    os: \"off\"\n"
        f"  m55_he:\n    app: {app}\n    toolchain: Clang\n",
        encoding="utf-8",
    )
    with pytest.raises(OrchestratorError, match="`toolchain: Clang` names a compiler"):
        load_board_yaml(board)
