# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1656: the selected alp-sdk is recorded in the CMake cache, so a plain
`cmake <build-dir>` does not fall back to the west workspace's alp-sdk."""
import pytest

from tan.core.zephyr_modules_pin import pin_extra_modules

ARGS = ["build", "-b", "board", "app", "--", "-DPython3_EXECUTABLE=/py"]
VAR = "EXTRA_ZEPHYR_MODULES"
OLD = "ZEPHYR_EXTRA_MODULES"


def _pin(args, value, windows=False):
    return pin_extra_modules(args, {VAR: value, "PATH": "/bin"}, windows=windows)


def test_the_environment_list_becomes_a_cache_define_after_the_separator():
    args, env = _pin(ARGS, "/mine;/sdk")
    assert args == [*ARGS[:5], f"-D{VAR}=/mine;/sdk", ARGS[5]]
    assert env == {VAR: "/mine;/sdk", "PATH": "/bin"}


def test_a_command_without_a_separator_gains_one():
    args, _ = _pin(["build", "-b", "board", "app"], "/sdk")
    assert args == ["build", "-b", "board", "app", "--", f"-D{VAR}=/sdk"]


@pytest.mark.parametrize(
    "defines",
    [
        [f"-D{VAR}=/m1;/m2"],
        [f"-D{OLD}=/m1;/m2"],
        [f"-D{VAR}:STRING=/dropped", f"-D{VAR}:STRING=/m1", f"-D{OLD}=/m2"],
    ],
)
def test_user_module_defines_are_folded_in_and_the_sdk_stays_last(defines):
    """Zephyr keeps the LAST module of a name, so the SDK must close the list."""
    args, _ = _pin([*ARGS, *defines], "/sdk")
    assert [a for a in args if VAR in a or OLD in a] == [f"-D{VAR}=/m1;/m2;/sdk"]


def test_a_module_given_twice_is_listed_once_and_keeps_the_environment_order():
    args, _ = _pin([*ARGS, f"-D{VAR}=/sdk;/m1"], "/old-sdk;/sdk")
    assert f"-D{VAR}=/m1;/old-sdk;/sdk" in args


def test_an_image_scoped_define_is_left_alone():
    scoped = f"-Dmcuboot_{VAR}=/m1"
    args, _ = _pin([*ARGS, scoped], "/sdk")
    assert scoped in args and f"-D{VAR}=/sdk" in args


def test_windows_paths_with_spaces_use_forward_slashes_in_define_and_environment():
    args, env = _pin([*ARGS, f"-D{VAR}=D:\\my mods\\m1"], "C:\\alp sdk\\one", windows=True)
    assert f"-D{VAR}=D:/my mods/m1;C:/alp sdk/one" in args
    assert env[VAR] == "C:/alp sdk/one"


def test_a_posix_backslash_is_part_of_the_name():
    args, env = _pin(ARGS, "/odd\\name")
    assert f"-D{VAR}=/odd\\name" in args and env[VAR] == "/odd\\name"


@pytest.mark.parametrize(
    ("args", "env"),
    [(ARGS, {}), (ARGS, {VAR: ""}), (["update"], {VAR: "/sdk"}), ([], {VAR: "/sdk"})],
)
def test_nothing_changes_without_a_module_or_a_west_build(args, env):
    assert pin_extra_modules(args, env) == (args, env)
