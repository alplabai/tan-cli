# SPDX-License-Identifier: Apache-2.0
"""A plan run away from where it was planned: an older plan with literal build
paths and another `--build-root` (tan-cli#1665), and a `--plan-from` file with
a relative `boardYaml` (tan-cli#1647)."""

from __future__ import annotations

import json

import pytest

from tan.commands.build.token_substitution import (
    TokenSubstitutionError,
    apply_plan_token_substitution,
)
from tan.core.build_plan import parse_build_plan
from tan.core.plan_relocation import (
    PlanBoardYamlError,
    PlanBoardYamlMismatch,
    resolve_plan_board_yaml,
)

_SB = "-DSB_CONF_FILE=${SDK_ROOT}/zephyr/sysbuild/aen/sysbuild.conf;${PROJECT_ROOT}/build/alp_sysbuild.conf"
_GENERATED = (
    "--sysbuild", "--", _SB,
    "-Dproj_EXTRA_CONF_FILE=${PROJECT_ROOT}/build/m55_hp-zephyr/alp.conf",
)


def _plan(
    board_yaml: str = "${PROJECT_ROOT}/board.yaml", tokened: bool = True, args=(),
    generated: bool = True, root: str | None = None, build_root: str = "build",
):
    """An older alp-sdk's plan: no `${BUILD_ROOT}`. `generated=False` leaves out
    the build-root paths, `root` spells the project path out."""
    raw = {
        "schemaVersion": 1, "generatedBy": "g", "boardYaml": board_yaml, "sku": "S",
        "buildRoot": build_root, "sharedArtefacts": [], "warnings": [],
        "slices": [{
            "coreId": "m55_hp", "backend": "zephyr", "buildDir": "build/m55_hp-zephyr",
            "appDir": "${PROJECT_ROOT}", "configArtefacts": [], "toolchain": None,
            "artifacts": {}, "debug": {},
            "env": {"ALP_GEN": "${PROJECT_ROOT}/build/generated"} if generated else {},
            "envAppendPath": {"PYTHONPATH": ["${PROJECT_ROOT}/build-tools"]},
            "command": {"tool": "west", "cwd": "build/m55_hp-zephyr", "args": [
                "build", "-b", "brd", "${PROJECT_ROOT}", *(_GENERATED if generated else ()), *args,
            ]},
        }],
    }
    if tokened:
        raw["planPathMode"] = "tokened"
    text = json.dumps(raw)
    return parse_build_plan(text.replace("${PROJECT_ROOT}", root) if root else text)


def _substitute(base_dir: str | None, cli="/w/proj/board.yaml", default=None, **plan_kwargs):
    out, _ = apply_plan_token_substitution(
        _plan(**plan_kwargs), board_yaml_path=cli, sdk_root="/sdk",
        python="python3", toolchain_root=None, base_dir=base_dir, default_base_dir=default,
    )
    return out.slices[0]


# --- tan-cli#1665: a plan with literal build paths ---------------------------


def _refusal(base_dir: str | None, **plan_kwargs) -> TokenSubstitutionError:
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute(base_dir, **plan_kwargs)
    return e.value


def test_literal_build_paths_are_refused_for_another_build_root() -> None:
    err = _refusal("/tmp/out")
    assert err.code == "build.plan-literal-build-root"
    assert err.message == (
        "This build plan comes from an older alp-sdk that writes the generated files under "
        "`/w/proj/build` (plan field `slices[0].env.ALP_GEN`), but this build puts "
        "them under `/tmp/out/build`, so nothing was built. Create the plan again with a "
        "newer alp-sdk that writes `${BUILD_ROOT}`, or build in that project "
        "without `--build-root`."
    )


def test_an_untokened_plan_with_absolute_build_paths_is_refused_too() -> None:
    """Older still: no `planPathMode`, the project path spelled out."""
    err = _refusal("/tmp/out", tokened=False, root="/w/proj")
    assert err.code == "build.plan-literal-build-root"


def test_an_untokened_plan_is_checked_against_its_own_board_yaml_when_none_resolved() -> None:
    legacy = {"tokened": False, "root": "/w/proj", "cli": None}
    err = _refusal("/tmp/out", **legacy)
    assert err.code == "build.plan-literal-build-root"
    assert "`/w/proj/build`" in err.message.replace("\\", "/")
    _substitute("/w/proj", **legacy)


def test_an_untokened_plan_with_no_known_project_is_refused_when_the_root_moves() -> None:
    legacy = {"tokened": False, "root": "/w/proj", "board_yaml": "board.yaml", "cli": None}
    err = _refusal("/tmp/out", default="/work", **legacy)
    assert err.code == "build.plan-literal-build-root"
    assert err.message == (
        "This build plan comes from an older alp-sdk and tan found no project for this "
        "plan, so tan cannot tell whether the path in plan field `slices[0].env.ALP_GEN` fits the build root "
        "`/tmp/out`, and nothing was built. "
        "Build in the project: name it with `--project` or `--board-yaml`, and leave out "
        "`--build-root`."
    )
    _substitute("/work", default="/work", **legacy)
    _substitute("/tmp/out", default="/work", generated=False, **legacy)


def test_an_untokened_plan_of_a_linked_project_is_refused(tmp_path) -> None:
    """The plan names the real directory, the build a link to it."""
    real, link = tmp_path / "real", tmp_path / "link"
    real.mkdir()
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    for named, cli in ((real, link), (link, real)):
        err = _refusal(
            str(tmp_path / "out"), tokened=False, root=named.as_posix(),
            cli=str(cli / "board.yaml"),
        )
        assert err.code == "build.plan-literal-build-root"


@pytest.mark.parametrize("base_dir", [None, "/w/proj", "/w/proj/"])
def test_the_same_plan_with_its_own_build_root_keeps_working(base_dir) -> None:
    sl = _substitute(base_dir)
    assert sl.command.args[6] == (
        "-DSB_CONF_FILE=/sdk/zephyr/sysbuild/aen/sysbuild.conf;/w/proj/build/alp_sysbuild.conf"
    )
    assert sl.env == {"ALP_GEN": "/w/proj/build/generated"}


def test_a_plan_that_names_no_build_path_keeps_working_anywhere() -> None:
    """A path that only starts like the build root is not one."""
    sl = _substitute("/tmp/out", generated=False, args=(
        "-DA=${PROJECT_ROOT}/build-x", "-DB=${PROJECT_ROOT}/buildx", "-DC=${PROJECT_ROOT}/build.d",
    ))
    assert sl.command.args[-3:] == [
        "-DA=/w/proj/build-x", "-DB=/w/proj/buildx", "-DC=/w/proj/build.d",
    ]


@pytest.mark.parametrize("end", ["", "/", ":/x", ",/x", ">", " /x", "\t/x", "'", '"', ";x"])
def test_every_whole_build_root_component_is_found(end: str) -> None:
    err = _refusal("/tmp/out", generated=False, args=(f"-DA=${{PROJECT_ROOT}}/build{end}",))
    assert "`slices[0].command.args[4]`" in err.message


@pytest.mark.parametrize("bad", ["/abs", "../up"])
def test_an_unanchorable_build_root_is_plan_invalid_when_the_root_moves(bad: str) -> None:
    assert _refusal("/tmp/out", build_root=bad).code == "build.plan-invalid"
    _substitute(None, build_root=bad)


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
