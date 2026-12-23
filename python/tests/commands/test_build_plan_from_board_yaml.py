# SPDX-License-Identifier: Apache-2.0
"""`tan build` running a plan away from where it was planned.

tan-cli#1647: `tan build --plan-from FILE --execute` with a relative
`boardYaml` (alp-sdk emits it as given to `--input`, e.g.
`tests/fixtures/compiler-llvm/board.yaml`). The post-build manifest used to
resolve it against the cwd, fail, and leave `system-manifest.yaml` stale under
`ok: true`. It now resolves before anything runs, to the board.yaml the build
itself uses.

tan-cli#1653: `--build-root` outside the project. The args naming generated
files must name the files materialise actually wrote."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

import tan.commands.build.execute as execute_module
from tan.commands import build_cmd
from tan.commands.build.manifest import PostBuildManifest
from tests.commands.test_build_root_and_materialise_policy import (
    codes,
    envelope_of,
    plan_doc,
    run_tan,
    write_plan,
    written_tree,
)

_REL = "tests/fixtures/x/board.yaml"


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    sdk = tmp_path / "sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    return sdk, proj, elsewhere


def _fixture(sdk: Path) -> Path:
    fixture = sdk / _REL
    fixture.parent.mkdir(parents=True)
    fixture.write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    return fixture


def _rel_plan(directory: Path) -> Path:
    doc = plan_doc()
    doc["boardYaml"] = _REL
    return write_plan(directory, doc)


def _build(plan: Path, sdk: Path, proj: Path, cwd: Path):
    return run_tan(
        "build", "--plan-from", str(plan), "--execute", "--sdk-root", str(sdk),
        "--project", str(proj), "--format", "json", cwd=cwd,
    )


def _invoke(argv: list[str]):
    app = typer.Typer()
    app.command("build")(build_cmd.build)
    # A one-command Typer app IS that command: argv starts at its options.
    result = CliRunner().invoke(app, argv[1:])
    assert result.stdout.strip(), result.output
    return json.loads(result.stdout)


def test_board_yaml_naming_no_file_with_no_project_board_yaml_is_refused(tmp_path):
    sdk, _proj, elsewhere = _layout(tmp_path)
    proc = _build(_rel_plan(elsewhere), sdk, elsewhere, elsewhere)
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False
    assert codes(env) == ["build.plan-board-yaml-unresolved"], env["issues"]
    assert _REL in env["issues"][0]["message"]
    assert written_tree(elsewhere) == []


def test_board_yaml_other_than_the_projects_own_is_refused(tmp_path):
    """The slices would build `proj` while the manifest `tan flash` reads is
    projected from the SDK fixture."""
    sdk, proj, elsewhere = _layout(tmp_path)
    fixture = _fixture(sdk)
    proc = _build(_rel_plan(elsewhere), sdk, proj, elsewhere)
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert codes(env) == ["build.plan-board-yaml-mismatch"], env["issues"]
    message = env["issues"][0]["message"].replace("\\", "/")
    assert fixture.as_posix() in message
    assert (proj / "board.yaml").as_posix() in message
    assert written_tree(proj) == []


def test_relative_board_yaml_reaches_the_manifest_step_absolute(tmp_path, monkeypatch):
    """The issue's own shape: `--project` is the SDK fixture, cwd elsewhere."""
    sdk, _proj, elsewhere = _layout(tmp_path)
    fixture = _fixture(sdk)
    seen: list[str | None] = []

    def _capture(**kwargs):
        seen.append(kwargs["board_yaml"])
        return PostBuildManifest(write_failed_reason=None, native_sim_target=None)

    monkeypatch.setattr(execute_module, "write_post_build_manifest", _capture)
    monkeypatch.setenv("PATH", "")
    monkeypatch.chdir(elsewhere)
    env = _invoke([
        "build", "--plan-from", str(_rel_plan(elsewhere)), "--execute", "--sdk-root",
        str(sdk), "--project", str(fixture.parent), "--format", "json",
    ])
    assert "build.plan-board-yaml-unresolved" not in codes(env), env["issues"]
    assert "build.plan-board-yaml-mismatch" not in codes(env), env["issues"]
    assert "build.missing-tool" in codes(env), env["issues"]
    assert seen == [fixture.as_posix()]


def _generated_files_plan(prefix: str) -> dict:
    """A tokened sysbuild plan whose args name its generated files under
    `prefix` (`${BUILD_ROOT}`, or an older alp-sdk's `${PROJECT_ROOT}/build`)."""
    doc = plan_doc(tokened=True)
    doc["boardYaml"] = "${PROJECT_ROOT}/board.yaml"
    doc["sharedArtefacts"] = [{"path": "build/alp_sysbuild.conf", "contents": "SB_CONFIG_X=y\n"}]
    sl = doc["slices"][0]
    sl.update(backend="zephyr", buildDir="build/m55_hp-zephyr", appDir="${PROJECT_ROOT}")
    sl["configArtefacts"] = [{"path": "build/m55_hp-zephyr/alp.conf", "contents": "CONFIG_A=y\n"}]
    sl["command"] = {"tool": "west", "cwd": "build/m55_hp-zephyr", "args": [
        "build", "-b", "brd", "${PROJECT_ROOT}", "--sysbuild", "--",
        f"-DSB_CONF_FILE={prefix}/alp_sysbuild.conf",
        f"-Dproj_EXTRA_CONF_FILE={prefix}/m55_hp-zephyr/alp.conf",
    ]}
    return doc


def _materialise(tmp_path, monkeypatch, prefix: str, build_root: str | None):
    """`(envelope, the file paths the args name)`."""
    sdk, proj, elsewhere = _layout(tmp_path)
    plans: list = []
    real = build_cmd.materialise_plan
    monkeypatch.setattr(
        build_cmd, "materialise_plan", lambda plan, root: (plans.append(plan), real(plan, root))[1]
    )
    env = _invoke([
        "build", "--plan-from", str(write_plan(elsewhere, _generated_files_plan(prefix))),
        "--materialise", *(["--build-root", str(tmp_path / build_root)] if build_root else []),
        "--sdk-root", str(sdk), "--project", str(proj), "--format", "json",
    ])
    named = {
        m.group(1)
        for plan in plans
        for arg in plan.slices[0].command.args
        if (m := re.match(r"^-D(?:SB_CONF_FILE|\w+_EXTRA_CONF_FILE)=(.*)$", arg))
    }
    return env, named, proj


@pytest.mark.parametrize("prefix,build_root", [
    ("${BUILD_ROOT}", "outside"), ("${BUILD_ROOT}", None), ("${PROJECT_ROOT}/build", None),
])
def test_args_name_the_written_files(tmp_path, monkeypatch, prefix, build_root):
    """tan-cli#1653 through the CLI: every generated file a `-DSB_CONF_FILE` /
    `-D<image>_EXTRA_CONF_FILE` arg names is one `--materialise` wrote."""
    env, named, proj = _materialise(tmp_path, monkeypatch, prefix, build_root)
    assert env["ok"] is True, env
    base = tmp_path / build_root if build_root else proj
    assert named == {(base / p).as_posix() for p in env["data"]["written"]}
    assert all(Path(p).is_file() for p in named)
    assert (proj / "build").exists() is (build_root is None)


def test_an_older_plan_with_another_build_root_writes_nothing(tmp_path, monkeypatch):
    """tan-cli#1665: refused before materialise, not guessed at."""
    env, named, proj = _materialise(tmp_path, monkeypatch, "${PROJECT_ROOT}/build", "outside")
    assert codes(env) == ["build.plan-literal-build-root"], env["issues"]
    assert env["exitCode"] == 1
    assert named == set()
    assert not (tmp_path / "outside" / "build").exists()
    assert not (proj / "build").exists()


def test_a_user_define_under_the_project_build_dir_is_not_the_plans_path(tmp_path, monkeypatch):
    """`-D FOO=<project>/build/deps` with another `--build-root` is the user's
    own file, not a mixed plan."""
    sdk, proj, elsewhere = _layout(tmp_path)
    env = _invoke([
        "build", "--plan-from", str(write_plan(elsewhere, _generated_files_plan("${BUILD_ROOT}"))),
        "--materialise", "--build-root", str(tmp_path / "out"), "--sdk-root", str(sdk),
        "--project", str(proj), "-D", f"FOO={(proj / 'build' / 'deps').as_posix()}",
        "--format", "json",
    ])
    assert env["ok"] is True, env


def test_an_untokened_plan_without_a_project_is_refused_only_with_a_moved_root(tmp_path):
    sdk, _proj, elsewhere = _layout(tmp_path)
    doc = plan_doc()
    doc["slices"][0]["env"] = {"GEN": (tmp_path / "gone" / "build" / "gen").as_posix()}
    argv = ["build", "--plan-from", str(write_plan(elsewhere, doc)), "--materialise",
            "--sdk-root", str(sdk), "--project", str(elsewhere), "--format", "json"]
    env = _invoke([*argv, "--build-root", str(tmp_path / "out")])
    assert codes(env) == ["build.plan-literal-build-root"], env["issues"]
    assert "tan found no project for this plan" in env["issues"][0]["message"]
    assert not (tmp_path / "out" / "build").exists()
    assert _invoke(argv)["ok"] is True
