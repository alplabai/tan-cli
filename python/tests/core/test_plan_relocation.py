# SPDX-License-Identifier: Apache-2.0
"""A plan run away from where it was planned: `--build-root` outside the
project (tan-cli#1653) and a `--plan-from` file with a relative `boardYaml`
(tan-cli#1647)."""

from __future__ import annotations

import json

import pytest

from tan.commands.build.token_substitution import apply_plan_token_substitution
from tan.core.build_plan import parse_build_plan
from tan.core.plan_relocation import (
    PlanBoardYamlError,
    relocate_build_root,
    resolve_plan_board_yaml,
)

_SB = "-DSB_CONF_FILE=${SDK_ROOT}/zephyr/sysbuild/aen/sysbuild.conf;${PROJECT_ROOT}/build/alp_sysbuild.conf"


def _plan(board_yaml: str = "${PROJECT_ROOT}/board.yaml", tokened: bool = True):
    raw = {
        "schemaVersion": 1, "generatedBy": "g", "boardYaml": board_yaml, "sku": "S",
        "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
        "slices": [{
            "coreId": "m55_hp", "backend": "zephyr", "buildDir": "build/m55_hp-zephyr",
            "appDir": "${PROJECT_ROOT}", "configArtefacts": [], "toolchain": None,
            "artifacts": {}, "debug": {},
            "env": {"ALP_GEN": "${PROJECT_ROOT}/build/generated"},
            "envAppendPath": {"PYTHONPATH": ["${PROJECT_ROOT}/build-tools"]},
            "command": {"tool": "west", "cwd": "build/m55_hp-zephyr", "args": [
                "build", "-b", "brd", "${PROJECT_ROOT}", "--sysbuild", "--", _SB,
                "-Dproj_EXTRA_CONF_FILE=${PROJECT_ROOT}/build/m55_hp-zephyr/alp.conf",
                "-DOTHER=${PROJECT_ROOT}/buildx/keep",
            ]},
        }],
    }
    if tokened:
        raw["planPathMode"] = "tokened"
    return parse_build_plan(json.dumps(raw))


def _substitute(base_dir: str | None):
    out, _ = apply_plan_token_substitution(
        _plan(), board_yaml_path="/w/proj/board.yaml", sdk_root="/sdk",
        python="python3", toolchain_root=None, base_dir=base_dir,
    )
    return out.slices[0]


def test_build_root_outside_the_project_moves_generated_file_args() -> None:
    sl = _substitute("/tmp/out")
    assert sl.command.args[3] == "/w/proj"
    assert sl.command.args[6] == (
        "-DSB_CONF_FILE=/sdk/zephyr/sysbuild/aen/sysbuild.conf;/tmp/out/build/alp_sysbuild.conf"
    )
    assert sl.command.args[7] == "-Dproj_EXTRA_CONF_FILE=/tmp/out/build/m55_hp-zephyr/alp.conf"
    assert sl.command.args[8] == "-DOTHER=/w/proj/buildx/keep"
    assert sl.command.cwd == "build/m55_hp-zephyr"
    assert sl.env == {"ALP_GEN": "/tmp/out/build/generated"}
    assert sl.env_append_path == {"PYTHONPATH": ["/w/proj/build-tools"]}


def test_default_build_root_is_unchanged() -> None:
    assert _substitute("/w/proj/") == _substitute(None)
    assert "/w/proj/build/alp_sysbuild.conf" in _substitute("/w/proj").command.args[6]


def test_relocation_is_a_no_op_for_identical_roots() -> None:
    plan = _plan()
    assert relocate_build_root(plan, project_root="C:\\w\\p", base_dir="C:/w/p/") is plan


def test_relative_board_yaml_resolves_under_the_sdk_root() -> None:
    plan = _plan("tests/fixtures/x/board.yaml", tokened=False)
    out = resolve_plan_board_yaml(
        plan, sdk_root="/sdk", base_dir="/sdk/tests/fixtures/x",
        is_file=lambda p: p == "/sdk/tests/fixtures/x/board.yaml",
    )
    assert out.board_yaml == "/sdk/tests/fixtures/x/board.yaml"


def test_relative_board_yaml_resolves_under_the_build_root() -> None:
    plan = _plan("board.yaml", tokened=False)
    out = resolve_plan_board_yaml(
        plan, sdk_root="/sdk", base_dir="/w/proj", is_file=lambda p: p == "/w/proj/board.yaml"
    )
    assert out.board_yaml == "/w/proj/board.yaml"


def test_unresolvable_board_yaml_is_refused_naming_where_it_looked() -> None:
    plan = _plan("tests/fixtures/x/board.yaml", tokened=False)
    with pytest.raises(PlanBoardYamlError) as e:
        resolve_plan_board_yaml(plan, sdk_root="/sdk", base_dir="/w", is_file=lambda _p: False)
    assert "`/sdk/tests/fixtures/x/board.yaml`" in e.value.message
    assert "`/w/tests/fixtures/x/board.yaml`" in e.value.message


def test_missing_absolute_board_yaml_is_refused() -> None:
    with pytest.raises(PlanBoardYamlError):
        resolve_plan_board_yaml(
            _plan("/gone/board.yaml", tokened=False), sdk_root="/sdk", base_dir="/w",
            is_file=lambda _p: False,
        )


def test_two_different_candidates_are_refused() -> None:
    with pytest.raises(PlanBoardYamlError, match="two different files"):
        resolve_plan_board_yaml(
            _plan("board.yaml", tokened=False), sdk_root="/sdk", base_dir="/w",
            is_file=lambda _p: True, same_file=lambda _a, _b: False,
        )


def test_existing_absolute_board_yaml_is_returned_unchanged() -> None:
    plan = _plan("/w/proj/board.yaml", tokened=False)
    assert resolve_plan_board_yaml(
        plan, sdk_root="/sdk", base_dir="/w", is_file=lambda _p: True
    ) is plan
