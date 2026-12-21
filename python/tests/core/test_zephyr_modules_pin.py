# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1656: the selected alp-sdk is recorded in the CMake cache, so a plain
`cmake <build-dir>` does not fall back to the west workspace's alp-sdk."""
import pytest

from tan.core.zephyr_modules_pin import pin_extra_modules

ARGS = ["build", "-b", "board", "app", "--", "-DPython3_EXECUTABLE=/py"]
VAR = "EXTRA_ZEPHYR_MODULES"
OLD = "ZEPHYR_EXTRA_MODULES"


def _pin(args, value, windows=False, sdk="/sdk", **env):
    return pin_extra_modules(args, {VAR: value, "PATH": "/bin", **env}, sdk, windows=windows)


def _zephyr_modules(args, env, cache):
    """The list Zephyr v4.5.0 builds: `cache` updated by `args` in argv order,
    then cache before environment, new spelling before old, first of equals."""
    cache = dict(cache)
    for arg in args:
        if arg.startswith("-U"):
            cache.pop(arg[2:], None)
        elif arg.startswith("-D"):
            name, _, value = arg[2:].partition("=")
            cache[name] = value
    scopes = [cache.get(VAR), cache.get(OLD), env.get(VAR), env.get(OLD)]
    return list(dict.fromkeys(m for s in scopes if s for m in s.split(";")))


def test_the_environment_list_becomes_a_cache_define_after_the_separator():
    args, env = _pin(ARGS, "/mine;/sdk")
    assert args == [*ARGS[:5], f"-U{OLD}", f"-D{VAR}=/mine;/sdk", ARGS[5]]
    assert env == {VAR: "/mine;/sdk", "PATH": "/bin"}


def test_a_command_without_a_separator_gains_one():
    args, _ = _pin(["build", "-b", "board", "app"], "/sdk")
    assert args == ["build", "-b", "board", "app", "--", f"-U{OLD}", f"-D{VAR}=/sdk"]


@pytest.mark.parametrize(
    "defines",
    [
        [f"-D{VAR}=/m1;/m2"],
        [f"-D{OLD}=/m1;/m2"],
        [f"-D{VAR}:STRING=/dropped", f"-D{VAR}:STRING=/m1", f"-D{OLD}=/m2"],
        ["-D", f"{VAR}=/m1", "-D", f"{OLD}:STRING=/m2"],
    ],
)
def test_user_module_defines_are_folded_in_and_the_sdk_stays_last(defines):
    args, _ = _pin([*ARGS, *defines, "-D", "OTHER=1"], "/sdk")
    assert args[5:] == [f"-U{OLD}", f"-D{VAR}=/m1;/m2;/sdk", ARGS[5], "-D", "OTHER=1"]


@pytest.mark.parametrize("spelling", [VAR, OLD])
def test_a_hand_set_cached_module_list_never_beats_the_selected_sdk(spelling):
    args, env = _pin(ARGS, "/sdk")
    assert _zephyr_modules(args, env, {spelling: "/other-sdk"}) == ["/sdk"]


def test_the_older_environment_spelling_is_recorded_ahead_of_the_sdk():
    args, env = _pin(ARGS, "/m1;/sdk", **{OLD: "/m2;/other-sdk"})
    want = ["/m1", "/m2", "/other-sdk", "/sdk"]
    assert _zephyr_modules(args, env, {}) == want
    # A plain re-configure, without tan's environment, resolves the same list.
    assert _zephyr_modules(args, {}, {}) == want
    assert OLD not in env


@pytest.mark.parametrize("source", ["define", "environment"])
def test_the_selected_sdk_is_last_wherever_the_user_listed_it(source):
    listed = "/sdk;/fork"
    args, env = (
        _pin([*ARGS, f"-D{VAR}={listed}"], "/sdk") if source == "define" else _pin(ARGS, listed)
    )
    assert _zephyr_modules(args, env, {}) == ["/fork", "/sdk"]


def test_a_pinned_list_without_the_sdk_is_kept_as_the_plan_wrote_it():
    args, env = _pin(ARGS, "/plan/b;/plan/a")
    assert _zephyr_modules(args, env, {}) == ["/plan/b", "/plan/a"]


def test_an_image_scoped_define_is_left_alone():
    scoped = f"-Dmcuboot_{VAR}=/m1"
    args, _ = _pin([*ARGS, scoped], "/sdk")
    assert scoped in args and f"-D{VAR}=/sdk" in args


def test_windows_paths_with_spaces_use_forward_slashes_in_define_and_environment():
    args, env = _pin(
        [*ARGS, f"-D{VAR}=D:\\my mods\\m1"], "c:\\alp sdk\\one;E:\\m2", True, "C:\\alp sdk\\one"
    )
    want = "D:/my mods/m1;E:/m2;c:/alp sdk/one"
    assert f"-D{VAR}={want}" in args and env[VAR] == want


def test_a_posix_backslash_is_part_of_the_name():
    args, env = _pin(ARGS, "/odd\\name")
    assert f"-D{VAR}=/odd\\name" in args and env[VAR] == "/odd\\name"


@pytest.mark.parametrize(
    ("args", "env"),
    [(ARGS, {}), (ARGS, {VAR: ""}), (["update"], {VAR: "/sdk"}), ([], {VAR: "/sdk"})],
)
def test_nothing_changes_without_a_module_or_a_west_build(args, env):
    assert pin_extra_modules(args, env, "/sdk") == (args, env)
