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
    PlanBoardYamlMismatch,
    relocate_build_root,
    resolve_plan_board_yaml,
)

_SB = "-DSB_CONF_FILE=${SDK_ROOT}/zephyr/sysbuild/aen/sysbuild.conf;${PROJECT_ROOT}/build/alp_sysbuild.conf"


def _plan(board_yaml: str = "${PROJECT_ROOT}/board.yaml", tokened: bool = True, args=()):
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
                *args,
            ]},
        }],
    }
    if tokened:
        raw["planPathMode"] = "tokened"
    return parse_build_plan(json.dumps(raw))


def _substitute(base_dir: str | None, args=()):
    out, _ = apply_plan_token_substitution(
        _plan(args=args), board_yaml_path="/w/proj/board.yaml", sdk_root="/sdk",
        python="python3", toolchain_root=None, base_dir=base_dir,
    )
    return out.slices[0]


# --- tan-cli#1653: relocate_build_root ---------------------------------------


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


@pytest.mark.parametrize(
    "arg,expected",
    [
        ("-DA=${PROJECT_ROOT}/build", "-DA=/tmp/out/build"),
        ("-DA=${PROJECT_ROOT}/build:/x", "-DA=/tmp/out/build:/x"),
        ("-DA=${PROJECT_ROOT}/build,/x", "-DA=/tmp/out/build,/x"),
        ("-DA=<${PROJECT_ROOT}/build>", "-DA=</tmp/out/build>"),
        ("-DA=${PROJECT_ROOT}/build /x", "-DA=/tmp/out/build /x"),
        ("-DA=${PROJECT_ROOT}/build\t/x", "-DA=/tmp/out/build\t/x"),
        ("-DA='${PROJECT_ROOT}/build'", "-DA='/tmp/out/build'"),
        ("-DA=${PROJECT_ROOT}/build-x", "-DA=/w/proj/build-x"),
        ("-DA=${PROJECT_ROOT}/buildx", "-DA=/w/proj/buildx"),
        ("-DA=${PROJECT_ROOT}/build.d", "-DA=/w/proj/build.d"),
    ],
)
def test_only_whole_build_root_components_move(arg: str, expected: str) -> None:
    assert _substitute("/tmp/out", args=(arg,)).command.args[-1] == expected


def test_default_build_root_is_unchanged() -> None:
    assert _substitute("/w/proj/") == _substitute(None)
    assert "/w/proj/build/alp_sysbuild.conf" in _substitute("/w/proj").command.args[6]


def test_relocation_is_a_no_op_for_identical_roots() -> None:
    plan = _plan()
    assert relocate_build_root(plan, project_root="C:\\w\\p", base_dir="C:/w/p/") is plan


# --- tan-cli#1647: resolve_plan_board_yaml -----------------------------------


def _resolve(board_yaml, *, files, cli=None, sdk="/sdk", base="/w/proj", cwd="/work"):
    return resolve_plan_board_yaml(
        _plan(board_yaml, tokened=False), sdk_root=sdk, base_dir=base, cwd=cwd,
        cli_board_yaml=cli, is_file=lambda p: p in files, same_file=lambda a, b: a == b,
    )


def test_relative_board_yaml_resolves_under_the_sdk_root() -> None:
    f = "/sdk/tests/fixtures/x/board.yaml"
    assert _resolve("tests/fixtures/x/board.yaml", files={f}, cli=f).board_yaml == f


def test_relative_board_yaml_resolves_under_the_build_root() -> None:
    f = "/w/proj/board.yaml"
    assert _resolve("board.yaml", files={f}).board_yaml == f


def test_relative_board_yaml_still_resolves_under_the_cwd() -> None:
    """What worked before tan-cli#1647: `--project myproj` run from `work/`
    with `boardYaml: myproj/board.yaml`."""
    f = "/work/myproj/board.yaml"
    out = _resolve("myproj/board.yaml", files={f}, cli=f, base="/work/myproj")
    assert out.board_yaml == f


def test_unresolvable_board_yaml_without_a_cli_board_yaml_is_refused() -> None:
    with pytest.raises(PlanBoardYamlError) as e:
        _resolve("tests/fixtures/x/board.yaml", files=set())
    assert not isinstance(e.value, PlanBoardYamlMismatch)
    for looked in ("/sdk/", "/w/proj/", "/work/"):
        assert f"`{looked}tests/fixtures/x/board.yaml`" in e.value.message


def test_unresolvable_board_yaml_falls_back_to_the_cli_board_yaml() -> None:
    f = "/w/proj/board.yaml"
    assert _resolve("/gone/board.yaml", files={f}, cli=f).board_yaml == f
    assert _resolve("gone/board.yaml", files={f}, cli=f).board_yaml == f


def test_candidates_that_are_different_files_are_refused() -> None:
    files = {"/sdk/board.yaml", "/work/board.yaml"}
    with pytest.raises(PlanBoardYamlError, match="names different files"):
        _resolve("board.yaml", files=files, base="/sdk")


def test_the_builds_own_board_yaml_breaks_a_tie_between_candidates() -> None:
    """Before tan-cli#1647 the cwd candidate won; it still does when it is the
    board.yaml the build uses, so the slices and the manifest agree."""
    files = {"/sdk/board.yaml", "/work/board.yaml"}
    out = _resolve("board.yaml", files=files, base="/sdk", cli="/work/board.yaml")
    assert out.board_yaml == "/work/board.yaml"
    out = _resolve("board.yaml", files=files, base="/sdk", cli="/sdk/board.yaml")
    assert out.board_yaml == "/sdk/board.yaml"


def test_a_tie_the_builds_own_board_yaml_does_not_pick_is_refused() -> None:
    files = {"/sdk/board.yaml", "/work/board.yaml", "/w/proj/other.yaml"}
    with pytest.raises(PlanBoardYamlError, match="none is the board.yaml") as e:
        _resolve("board.yaml", files=files, base="/sdk", cli="/w/proj/other.yaml")
    assert not isinstance(e.value, PlanBoardYamlMismatch)


def test_a_board_yaml_other_than_the_builds_own_is_refused() -> None:
    files = {"/sdk/tests/fixtures/x/board.yaml", "/w/proj/board.yaml"}
    with pytest.raises(PlanBoardYamlMismatch) as e:
        _resolve("tests/fixtures/x/board.yaml", files=files, cli="/w/proj/board.yaml")
    assert "/sdk/tests/fixtures/x/board.yaml" in e.value.message
    assert "/w/proj/board.yaml" in e.value.message


def test_existing_absolute_board_yaml_is_returned_unchanged() -> None:
    f = "/w/proj/board.yaml"
    plan = _plan(f, tokened=False)
    assert resolve_plan_board_yaml(
        plan, sdk_root="/sdk", base_dir="/w", cwd="/w", cli_board_yaml=f,
        is_file=lambda _p: True, same_file=lambda a, b: a == b,
    ) is plan
