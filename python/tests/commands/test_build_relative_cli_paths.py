# SPDX-License-Identifier: Apache-2.0
"""A relative `--sdk-root` / `--project` resolve against the cwd (tan-cli#1651, #1660).

Both repros put the project INSIDE the SDK checkout and pass both flags
relative to the directory tan runs in. The plan's `appDir` is tokened
`${SDK_ROOT}/...`; before the fix the raw relative `--sdk-root` was
substituted and then joined onto the project, so the app dir became
`<project>/<sdk-root>/...` and the build refused with `build.app-dir-missing`.
"""

import json
import sys
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from tan.commands import run_cmd
from tan.core.plan_exec import normalize_path
from tan.exit_codes import ExitCode
from tests.commands.test_build_command import envelope_of, run_tan

#: Prints the slice's resolved app arg so the test can see what the engine
#: substituted, and fails the slice if that path is not a real directory.
_PROBE = "import os, sys; p = sys.argv[1]; print('APPDIR', p); sys.exit(0 if os.path.isdir(p) else 3)"

_SHIM = "firmware/alp-stock-shim"


def _tokened_plan(app_dir: str) -> dict:
    return {
        "schemaVersion": 1,
        "generatedBy": "tests/commands/test_build_relative_cli_paths.py",
        "planPathMode": "tokened",
        "boardYaml": "${PROJECT_ROOT}/board.yaml",
        "sku": "E1M-TEST",
        "buildRoot": "build",
        "executionPolicy": {"unknownBackend": "fail", "missingTool": "skip", "nullCommand": "skip"},
        "sharedArtefacts": [],
        "warnings": [],
        "slices": [
            {
                "coreId": "m55_he",
                "backend": "baremetal",
                "buildDir": "build/m55_he",
                "appDir": app_dir,
                "configArtefacts": [],
                "toolchain": {"id": "baremetal"},
                "artifacts": {"elf": None},
                "debug": {"console": "rtt"},
                "command": {
                    "tool": sys.executable,
                    "args": ["-c", _PROBE, app_dir],
                    "cwd": "build/m55_he",
                },
                "env": {},
                "envAppendPath": {},
            }
        ],
    }


def _sdk_with_project(root: Path, project_rel: str, app_in_sdk: str) -> tuple[Path, Path]:
    sdk = root / "alp-sdk-o2"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("# marker\n", encoding="utf-8")
    (sdk / app_in_sdk).mkdir(parents=True)
    project = root / project_rel
    project.mkdir(parents=True)
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    return sdk, project


def _build(tmp_path: Path, app_in_sdk: str, *flags: str, cwd: Path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(_tokened_plan(f"${{SDK_ROOT}}/{app_in_sdk}")), encoding="utf-8")
    proc = run_tan(
        "build", *flags, "--plan-from", str(plan), "--execute", "--format", "json", cwd=cwd
    )
    return proc, envelope_of(proc)


def _codes(env) -> list[str]:
    return [i["code"] for i in env["issues"]]


@pytest.mark.parametrize(
    ("project_rel", "app_in_sdk"),
    [
        # tan-cli#1660: an example whose slice builds the SDK's stock shim.
        ("examples/peripheral-io/hello-world", _SHIM),
        # tan-cli#1651: a fixture whose `cores.<id>.app` points into the SDK's examples.
        ("tests/fixtures/compiler-llvm", "examples/aen/aen-mcuboot-smoke"),
    ],
)
def test_relative_sdk_root_and_project_resolve_against_cwd(tmp_path, project_rel, app_in_sdk):
    sdk, _ = _sdk_with_project(tmp_path, f"alp-sdk-o2/{project_rel}", app_in_sdk)

    proc, env = _build(
        tmp_path,
        app_in_sdk,
        "--sdk-root", "alp-sdk-o2",
        "--project", f"alp-sdk-o2/{project_rel}",
        cwd=tmp_path,
    )

    assert "build.app-dir-missing" not in _codes(env), env
    assert env["data"]["slices"][0]["status"] == "ok", (env, proc.stderr)
    printed = next(
        line.split("APPDIR ", 1)[1].strip()
        for line in (proc.stdout + proc.stderr).splitlines()
        if "APPDIR " in line
    )
    assert Path(printed).is_absolute(), printed
    assert Path(printed).as_posix() == (sdk / app_in_sdk).as_posix()
    # The envelope still echoes the flag as typed.
    assert env["sdk"] == {"root": "alp-sdk-o2", "sourceTier": "sdkRootFlag"}


def _configure(project: Path, stamp: str) -> Path:
    """What an earlier `tan build` left: a configured slice dir stamped with
    the SDK identity it was configured against."""
    nested = project / "build" / "m55_he" / "build"
    nested.mkdir(parents=True)
    (nested / "CMakeCache.txt").write_text("# fake cmake cache\n", encoding="utf-8")
    (nested / ".tan-sdk-root").write_text(stamp, encoding="utf-8")
    return nested


def test_a_project_away_from_the_cwd_restamps_once(tmp_path):
    """The pre-fix stamp anchored the flag on `--project`; the first build
    after the fix sees a different key and runs pristine once, then never."""
    _, project = _sdk_with_project(tmp_path, "alp-sdk-o2/examples/x", _SHIM)
    _configure(project, str(normalize_path(project / "alp-sdk-o2")))
    flags = ("--sdk-root", "alp-sdk-o2", "--project", "alp-sdk-o2/examples/x")

    _, first = _build(tmp_path, _SHIM, *flags, cwd=tmp_path)
    assert _codes(first).count("build.sdk-switch-pristine") == 1, first
    _, second = _build(tmp_path, _SHIM, *flags, cwd=tmp_path)
    assert "build.sdk-switch-pristine" not in _codes(second), second


def test_a_project_that_is_the_cwd_keeps_its_stamp(tmp_path):
    """Without `--project` the cwd IS the project: the stamp key is unchanged,
    so an existing build dir is not wiped."""
    _, project = _sdk_with_project(tmp_path, "proj", _SHIM)
    nested = _configure(project, str(normalize_path(project / "../alp-sdk-o2")))

    _, env = _build(tmp_path, _SHIM, "--sdk-root", "../alp-sdk-o2", cwd=project)

    assert env["data"]["slices"][0]["status"] == "ok", env
    assert "build.sdk-switch-pristine" not in _codes(env), env
    assert (nested / "CMakeCache.txt").is_file()


def test_tan_run_hands_the_engine_a_cwd_anchored_sdk_root(tmp_path, monkeypatch):
    """`tan run` resolves the SDK root on its own before calling `_build`."""
    sdk, _ = _sdk_with_project(tmp_path, "alp-sdk-o2/examples/x", _SHIM)
    calls: list[dict] = []

    def fake_internal_run(**kwargs):
        calls.append(kwargs)
        return (ExitCode.SUCCESS, None, [], ["run: ok."])

    monkeypatch.setattr(run_cmd, "_run", fake_internal_run)
    monkeypatch.chdir(tmp_path)
    app = typer.Typer(add_completion=False)
    app.command("run")(run_cmd.run)
    app.command("_unused")(lambda: None)

    CliRunner().invoke(
        app, ["run", "--sdk-root", "alp-sdk-o2", "--project", "alp-sdk-o2/examples/x"]
    )

    assert calls, "the run callback never reached _run"
    assert calls[-1]["sdk_root"] == str(tmp_path / "alp-sdk-o2")
    assert calls[-1]["sdk_root_for_stamp"] == str(sdk)
