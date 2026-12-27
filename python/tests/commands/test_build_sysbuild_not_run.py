# SPDX-License-Identifier: Apache-2.0
"""`build.sysbuild-not-run`: `tan build --board` on a sysbuild project (tan-cli#1758)."""
import json
import os
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands.build import sysbuild_check
from tan.core.build_plan import parse_build_plan
from tan.core.plain_zephyr_plan import plain_zephyr_plan
from tests.commands.test_build_command import envelope_of
from tests.commands.test_build_plain_zephyr_example import BOARD, _run, posix_only, world  # noqa: F401

CODE = "build.sysbuild-not-run"


@pytest.fixture(autouse=True)
def _no_ambient_workspace(monkeypatch):
    for name in ("ZEPHYR_BASE", "EXTRA_ZEPHYR_MODULES", "ZEPHYR_EXTRA_MODULES"):
        monkeypatch.delenv(name, raising=False)


def _found(env):
    return [i for i in env["issues"] if i["code"] == CODE]


def _command(message):
    return message.split("run this in ", 1)[1].split(": `", 1)[1].split("`.", 1)[0]


def _check(root, *, status="succeeded", defines=(), generated_by=None, app=None, sdk=None):
    app = app or root / "app"
    plan = json.loads(plain_zephyr_plan(app.as_posix(), BOARD, list(defines)))
    # What token substitution leaves behind.
    sdk_path = sdk.as_posix() if sdk else "/sdk"
    plan = json.loads(json.dumps(plan).replace("${SDK_ROOT}", sdk_path))
    if generated_by is not None:
        plan["generatedBy"] = generated_by
    outcomes = [SimpleNamespace(status=status)]
    return sysbuild_check.sysbuild_not_run_issues(
        parse_build_plan(json.dumps(plan)), outcomes, root, sdk_path if sdk else None
    )


def _sysbuild_app(root, name="app"):
    app = root / name
    app.mkdir(parents=True)
    (app / "sysbuild.conf").write_text("SB_CONFIG_BOOTLOADER_MCUBOOT=y\n", encoding="utf-8")
    return app


def _windows(monkeypatch):
    monkeypatch.setattr(sysbuild_check, "sys", SimpleNamespace(platform="win32"))


@posix_only
@pytest.mark.parametrize("kind", ["sysbuild.conf", "sysbuild"])
def test_board_build_of_a_sysbuild_project_warns_and_still_succeeds(world, kind):
    if kind == "sysbuild":
        (world["app"] / kind).mkdir()
    else:
        (world["app"] / kind).write_text("", encoding="utf-8")
    proc = _run(world, "--board", BOARD, "-D", 'SB_CONFIG_KEY="/k/a b.pem"', "-D", "B=2")
    env = envelope_of(proc)
    assert (proc.returncode, env["ok"], env["exitCode"]) == (0, True, 0)
    (issue,) = _found(env)
    assert issue["severity"] == "warning"
    assert "Do not flash this build." in issue["message"]
    assert shlex.split(_command(issue["message"])) == [
        "west", "build", "-p", "auto", "--sysbuild", "-d", "build-sysbuild-demo", "-b", BOARD,
        world["app"].as_posix(), "--",
        f"-DEXTRA_ZEPHYR_MODULES={world['sdk'].as_posix()}",
        '-DSB_CONFIG_KEY="/k/a b.pem"', "-DB=2",
    ]


@posix_only
def test_text_output_prints_the_warning(world):
    (world["app"] / "sysbuild.conf").write_text("", encoding="utf-8")
    proc = _run(world, "--board", BOARD, "--format", "text")
    assert proc.returncode == 0
    assert "warning: Only the application was built." in proc.stderr


@posix_only
def test_a_project_without_sysbuild_files_has_no_warning(world):
    assert _found(envelope_of(_run(world, "--board", BOARD))) == []


@posix_only
def test_a_failed_build_has_no_warning(world):
    (world["app"] / "sysbuild.conf").write_text("", encoding="utf-8")
    env = envelope_of(_run(world, "--board", BOARD, env={"FAKE_WEST": "--fail"}))
    assert not env["ok"] and _found(env) == []


@pytest.mark.parametrize(
    "conf,folder,phrase",
    [
        (True, False, "has `sysbuild.conf`, which is for"),
        (False, True, "has a `sysbuild/` folder, which is for"),
        (True, True, "has `sysbuild.conf` and a `sysbuild/` folder, which are for"),
    ],
)
def test_the_message_names_what_the_project_has(tmp_path, conf, folder, phrase):
    app = tmp_path / "app"
    app.mkdir()
    if conf:
        (app / "sysbuild.conf").write_text("", encoding="utf-8")
    if folder:
        (app / "sysbuild").mkdir()
    (issue,) = _check(tmp_path)
    assert phrase in issue.message


def test_a_directory_named_sysbuild_conf_or_a_file_named_sysbuild_does_not_count(tmp_path):
    app = tmp_path / "app"
    (app / "sysbuild.conf").mkdir(parents=True)
    (app / "sysbuild").write_text("", encoding="utf-8")
    assert _check(tmp_path) == []


def test_an_unreadable_project_gives_no_warning_and_no_crash(tmp_path, monkeypatch):
    _sysbuild_app(tmp_path)

    def refuse(self):
        raise PermissionError(13, "denied", str(self))

    monkeypatch.setattr(Path, "is_file", refuse)
    assert _check(tmp_path) == []


def test_the_command_runs_in_the_workspace_tan_resolved(tmp_path):
    _sysbuild_app(tmp_path)
    (tmp_path / ".west").mkdir()
    (issue,) = _check(tmp_path)
    assert f"in `{tmp_path}`: `" in issue.message  # "in PowerShell in ..." on Windows
    argv = shlex.split(_command(issue.message))
    assert argv[argv.index("-d") + 1] == (tmp_path / "build-sysbuild-app").as_posix()


def test_the_module_list_is_merged_as_for_the_build(tmp_path, monkeypatch):
    """The user's modules first, then the environment's, the SDK last."""
    _sysbuild_app(tmp_path)
    monkeypatch.setenv("EXTRA_ZEPHYR_MODULES", "/from/env")
    (issue,) = _check(tmp_path, sdk=tmp_path / "sdk", defines=["-DEXTRA_ZEPHYR_MODULES=/mine"])
    modules = f"-DEXTRA_ZEPHYR_MODULES=/mine;/from/env;{(tmp_path / 'sdk').as_posix()}"
    argv = shlex.split(_command(issue.message))
    assert argv[argv.index("--") + 1 :] == [modules]


def test_modules_in_the_older_spelling_of_the_environment_are_carried(tmp_path, monkeypatch):
    _sysbuild_app(tmp_path)
    monkeypatch.setenv("ZEPHYR_EXTRA_MODULES", "/old/env")
    (issue,) = _check(tmp_path, sdk=tmp_path / "sdk")
    modules = f"-DEXTRA_ZEPHYR_MODULES=/old/env;{(tmp_path / 'sdk').as_posix()}"
    argv = shlex.split(_command(issue.message))
    assert argv[argv.index("--") + 1 :] == [modules]


def test_no_module_list_when_tan_passes_none(tmp_path):
    app = _sysbuild_app(tmp_path)
    plan = json.loads(plain_zephyr_plan(app.as_posix(), BOARD, []))
    plan["slices"][0]["env"] = plan["slices"][0]["envAppendPath"] = {}
    outcomes = [SimpleNamespace(status="succeeded")]
    (issue,) = sysbuild_check.sysbuild_not_run_issues(
        parse_build_plan(json.dumps(plan)), outcomes, tmp_path, None
    )
    assert "EXTRA_ZEPHYR_MODULES" not in issue.message
    assert " -- " not in _command(issue.message)


def test_windows_command_is_written_for_powershell(tmp_path, monkeypatch):
    app = _sysbuild_app(tmp_path, "it's & my;app")
    _windows(monkeypatch)
    (issue,) = _check(tmp_path, app=app, sdk=Path("/sdk"), defines=["-DA=x&y;z w", "-DB=1.5", "-DC=it\u2019s"])
    assert "run this in PowerShell in your west workspace: `west build -p auto --sysbuild" in issue.message
    command = _command(issue.message)
    assert " -d 'build-sysbuild-it''s & my;app' " in command
    assert f" '{app.as_posix().replace(chr(39), chr(39) * 2)}' -- " in command
    assert command.endswith(
        " -- '-DEXTRA_ZEPHYR_MODULES=/sdk' '-DA=x&y;z w' '-DB=1.5' '-DC=it\u2019\u2019s'"
    )
    assert "leaves out" not in issue.message


def test_windows_leaves_out_what_powershell_versions_pass_differently(tmp_path, monkeypatch):
    _sysbuild_app(tmp_path)
    _windows(monkeypatch)
    quoted, slash = '-DSB_CONFIG_KEY="/k.pem"', "-DP=a b\\"
    (issue,) = _check(tmp_path, sdk=Path("/sdk"), defines=[quoted, "-DOK=1", slash])
    assert _command(issue.message).endswith(" -- '-DEXTRA_ZEPHYR_MODULES=/sdk' '-DOK=1'")
    assert f"The command leaves out `{quoted}` and `{slash}`, because PowerShell" in issue.message
    assert "Add them to the command before you run it" in issue.message


def test_a_build_that_ran_sysbuild_has_no_warning(tmp_path):
    """`west config build.sysbuild true` makes a plain `west build` use sysbuild."""
    _sysbuild_app(tmp_path)
    build = tmp_path / "build" / "rtss_he-zephyr" / "build"
    build.mkdir(parents=True)
    (build / "domains.yaml").write_text("default: app\n", encoding="utf-8")
    assert _check(tmp_path) == []


@pytest.mark.parametrize("kwargs", [{"status": "skipped"}, {"generated_by": "tan planner"}])
def test_skipped_and_planned_builds_have_no_warning(tmp_path, kwargs):
    _sysbuild_app(tmp_path)
    assert _check(tmp_path, **kwargs) == []
