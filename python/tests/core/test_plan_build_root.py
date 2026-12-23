# SPDX-License-Identifier: Apache-2.0
"""`${BUILD_ROOT}`'s value and the mixed-plan scan (alp-sdk#3223, tan-cli#1665)."""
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
