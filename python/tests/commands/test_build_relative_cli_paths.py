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

from tests.commands.test_build_command import envelope_of, run_tan

#: Prints the slice's resolved app arg so the test can see what the engine
#: substituted, and fails the slice if that path is not a real directory.
_PROBE = "import os, sys; p = sys.argv[1]; print('APPDIR', p); sys.exit(0 if os.path.isdir(p) else 3)"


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
                "command": {"tool": sys.executable, "args": ["-c", _PROBE, app_dir], "cwd": None},
                "env": {},
                "envAppendPath": {},
            }
        ],
    }


@pytest.mark.parametrize(
    ("project_rel", "app_in_sdk"),
    [
        # tan-cli#1660: an example whose slice builds the SDK's stock shim.
        ("examples/peripheral-io/hello-world", "firmware/alp-stock-shim"),
        # tan-cli#1651: a fixture whose `cores.<id>.app` points into the SDK's examples.
        ("tests/fixtures/compiler-llvm", "examples/aen/aen-mcuboot-smoke"),
    ],
)
def test_relative_sdk_root_and_project_resolve_against_cwd(tmp_path, project_rel, app_in_sdk):
    sdk = tmp_path / "alp-sdk-o2"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("# marker\n", encoding="utf-8")
    (sdk / app_in_sdk).mkdir(parents=True)
    project = sdk / project_rel
    project.mkdir(parents=True)
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(_tokened_plan(f"${{SDK_ROOT}}/{app_in_sdk}")), encoding="utf-8")

    proc = run_tan(
        "build",
        "--sdk-root", "alp-sdk-o2",
        "--project", f"alp-sdk-o2/{project_rel}",
        "--plan-from", str(plan),
        "--execute",
        "--format", "json",
        cwd=tmp_path,
    )

    env = envelope_of(proc)
    codes = [i["code"] for i in env["issues"]]
    assert "build.app-dir-missing" not in codes, env
    assert env["data"]["slices"][0]["status"] == "ok", (env, proc.stderr)
    expected = (sdk / app_in_sdk).as_posix()
    printed = next(
        line.split("APPDIR ", 1)[1].strip()
        for line in (proc.stdout + proc.stderr).splitlines()
        if "APPDIR " in line
    )
    assert Path(printed).is_absolute(), printed
    assert Path(printed).as_posix() == expected
    # The envelope still echoes the flag as typed.
    assert env["sdk"] == {"root": "alp-sdk-o2", "sourceTier": "sdkRootFlag"}
