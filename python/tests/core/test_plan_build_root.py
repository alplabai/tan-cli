# SPDX-License-Identifier: Apache-2.0
"""`${BUILD_ROOT}`'s value and the mixed-plan scan (alp-sdk#3223, tan-cli#1665)."""
import dataclasses
import json

import pytest

from tan.core.build_plan import parse_build_plan
from tan.core.plan_build_root import InvalidBuildRoot, build_root_value, literal_build_root_field


@pytest.mark.parametrize(
    "base, build_root, want",
    [
        ("/out", "build", "/out/build"),
        ("/out/", "build/", "/out/build"),
        ("C:\\out", "build", "C:/out/build"),
        ("/out", "", "/out"),
        ("/out", ".", "/out"),
        ("/out", "./build", "/out/build"),
        ("/out", "a/../build", "/out/build"),
        ("/out", "build\\sub", "/out/build/sub"),
    ],
)
def test_build_root_value_joins_base_and_plan_build_root_once(base, build_root, want):
    assert build_root_value(base, build_root) == want


@pytest.mark.parametrize(
    "base, build_root",
    [
        ("/out", "/abs/build"),
        ("/out", "\\rooted"),
        ("/out", "C:\\build"),
        ("/out", "C:build"),
        ("/out", "//server/share"),
        ("/out", ".."),
        ("/out", "../build"),
        ("/out", "build/../../x"),
        ("", "build"),
        ("   ", "build"),
    ],
)
def test_build_root_value_refuses_an_unanchorable_value(base, build_root):
    with pytest.raises(InvalidBuildRoot):
        build_root_value(base, build_root)


def _plan(args, env=None, build_root="build"):
    return parse_build_plan(json.dumps({
        "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
        "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": build_root,
        "slices": [{
            "coreId": "c", "backend": "zephyr", "buildDir": "build/c", "appDir": None,
            "configArtefacts": [], "toolchain": None, "artifacts": {}, "debug": {},
            "command": {"tool": "west", "args": args, "cwd": "build/c"},
            "env": env or {}, "envAppendPath": {},
        }],
        "sharedArtefacts": [], "warnings": [],
    }))


def test_mixed_plan_names_the_project_root_build_path_field():
    plan = _plan(["-DA=${BUILD_ROOT}/a.conf"], env={"K": "${PROJECT_ROOT}/build/k"})
    assert literal_build_root_field(plan, "/p") == "slices[0].env.K"


@pytest.mark.parametrize(
    "arg",
    [
        "-DKEY=${PROJECT_ROOT}/keys/dev_rsa.pem",
        "-DX=${PROJECT_ROOT}/build-other/x",
        "-DX=${PROJECT_ROOT}/buildx",
        "${PROJECT_ROOT}/m33",
    ],
)
def test_a_non_build_root_project_path_is_not_mixed(arg):
    assert literal_build_root_field(_plan(["-DA=${BUILD_ROOT}/a.conf", arg]), "/p") is None


def test_the_bare_build_root_component_is_mixed():
    assert literal_build_root_field(_plan(["-DOUT=${PROJECT_ROOT}/build"]), "/p") == (
        "slices[0].command.args[0]"
    )


# --- tan-cli#1665 review: what counts as the plan's own build path -----------


def _legacy(arg, build_root="build"):
    """A plan without `planPathMode`: absolute paths instead of tokens."""
    return dataclasses.replace(_plan([arg], build_root=build_root), plan_path_mode=None)


def test_a_literal_project_path_in_a_tokened_plan_is_the_users_own():
    """A `-D` value or a `.conf` line: the planner writes tokens."""
    plan = _plan(["-DA=${BUILD_ROOT}/a.conf", "-DFOO=/p/build/deps"])
    plan.slices[0].config_artefacts.append(
        {"path": "build/c/alp.conf", "contents": 'CONFIG_K="/p/build/k.pem"\n'})
    assert literal_build_root_field(plan, "/p") is None


@pytest.mark.parametrize("arg", [
    "-DA=/p/build/a", "-I/p/build/inc", "/p/build", "-DL=/x;/p/build", "-DA='/p/build/a'",
])
def test_a_legacy_plan_path_is_found(arg):
    assert literal_build_root_field(_legacy(arg), "/p") == "slices[0].command.args[0]"


@pytest.mark.parametrize("arg", ["-DA=/x/p/build/a", "-DA=../p/build/a", "-DA=${X}/p/build"])
def test_a_legacy_plan_path_that_only_ends_like_the_project_is_not(arg):
    assert literal_build_root_field(_legacy(arg), "/p") is None


def test_a_legacy_windows_path_is_compared_without_case():
    assert literal_build_root_field(_legacy("-DA=c:\\W\\Proj\\build\\a"), "C:/w/proj")
    assert literal_build_root_field(_legacy("-DA=/W/build/a"), "/w") is None


@pytest.mark.parametrize("root", ["", ".", "/"])
def test_an_empty_or_top_level_root_does_not_match_every_build_dir(root):
    assert literal_build_root_field(_legacy("-DA=/sdk/build/a"), root) is None


def test_every_given_root_is_tried():
    assert literal_build_root_field(_legacy("-DA=/real/build/a"), "/link", "/real")


@pytest.mark.parametrize("build_root", [".", "", "build/.."])
def test_an_older_plan_built_into_the_project_itself_names_its_build_root(build_root):
    """Its build paths cannot be told from source paths."""
    old = _plan(["-DA=${PROJECT_ROOT}/m/alp.conf"], build_root=build_root)
    assert literal_build_root_field(old, "/p") == "buildRoot"
    new = _plan(["-DA=${BUILD_ROOT}/m/alp.conf"], build_root=build_root)
    assert literal_build_root_field(new, "/p") is None


@pytest.mark.parametrize("arg", [
    "-DA=C:/Users/My Name/proj/build/m/alp.conf", "-DA=/home/u/My Work/proj/build/a",
    "-DA=C:/w/a,b/proj/build/a", "-DA=C:\\w\\proj\\build", "/proj/build",
])
def test_any_absolute_build_path_counts_when_the_project_is_unknown(arg):
    assert literal_build_root_field(_legacy(arg)) == "slices[0].command.args[0]"


@pytest.mark.parametrize("arg", ["-DA=build/m/alp.conf", "-DA=../x/build/a", "-DA=/w/build-x/a"])
def test_a_relative_or_other_path_does_not_when_the_project_is_unknown(arg):
    assert literal_build_root_field(_legacy(arg)) is None
