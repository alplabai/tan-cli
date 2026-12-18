# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1606: `tan build` compares the SDK's `west.yml` Zephyr pin with the
resolved workspace's `zephyr/VERSION` before it builds.

Bench report: alp-sdk `origin/dev` (Zephyr v4.5.0) built in a workspace on
v4.4.1 failed both slices on `undefined node label 'lptimer0'` and the envelope
said only `slice m55_he terminated with exit code: 1`.

Driven as a real subprocess with a `--plan-from` plan and an EMPTY `PATH`
(`test_build_root_and_materialise_policy`'s harness), so nothing is compiled.
The workspace is the SDK's parent (`<ws>/.west`, `<ws>/zephyr/VERSION`,
`<ws>/alp-sdk`), the layout `tan bootstrap` creates.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.commands.build.zephyr_version import zephyr_version_issues
from tests.commands.test_build_root_and_materialise_policy import (
    _slice,
    codes,
    envelope_of,
    plan_doc,
    run_tan,
    write_plan,
    written_tree,
)

_ZEPHYR_CODES = (
    "build.zephyr-version-mismatch",
    "build.zephyr-version-unchecked",
)


def _workspace(tmp_path: Path, pin: str, have: tuple[int, int, int] | None) -> tuple[Path, Path]:
    ws = tmp_path / "ws"
    (ws / ".west").mkdir(parents=True)
    sdk = ws / "alp-sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    (sdk / "west.yml").write_text(
        f"manifest:\n  projects:\n    - name: zephyr\n      revision: {pin}\n", encoding="utf-8"
    )
    (ws / "zephyr").mkdir()
    if have is not None:
        (ws / "zephyr" / "VERSION").write_text(
            "VERSION_MAJOR = {}\nVERSION_MINOR = {}\nPATCHLEVEL = {}\n".format(*have),
            encoding="utf-8",
        )
    project = tmp_path / "proj"
    project.mkdir()
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    return project, sdk


def _build(tmp_path, pin, have, backend="zephyr"):
    project, sdk = _workspace(tmp_path, pin, have)
    plan = write_plan(project, plan_doc(slices=[_slice("m55_he", backend=backend)]))
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--sdk-root", str(sdk),
                   "--format", "json", cwd=project, env_overrides={"ZEPHYR_BASE": None})
    return proc, envelope_of(proc), project


def test_a_minor_mismatch_refuses_the_build_before_anything_is_written(tmp_path):
    proc, env, project = _build(tmp_path, "v4.5.0", (4, 4, 1))
    assert proc.returncode == 1 and env["exitCode"] == 1 and env["data"] is None
    assert codes(env) == ["build.zephyr-version-mismatch"], env["issues"]
    message = env["issues"][0]["message"]
    assert "v4.5.0" in message and "v4.4.1" in message
    assert written_tree(project) == []


def test_a_patch_only_mismatch_refuses_too(tmp_path):
    """Same full-version comparison as `doctor.zephyr-version` (tan-cli#159)."""
    proc, env, project = _build(tmp_path, "v4.4.1", (4, 4, 0))
    assert proc.returncode == 1 and env["data"] is None
    assert codes(env) == ["build.zephyr-version-mismatch"], env["issues"]
    assert "v4.4.1" in env["issues"][0]["message"] and "v4.4.0" in env["issues"][0]["message"]
    assert written_tree(project) == []


def test_a_match_says_nothing(tmp_path):
    _proc, env, _project = _build(tmp_path, "v4.5.0", (4, 5, 0))
    assert not set(codes(env)) & set(_ZEPHYR_CODES), env["issues"]


def test_a_missing_version_file_is_an_info_not_a_refusal(tmp_path):
    _proc, env, _project = _build(tmp_path, "v4.5.0", None)
    assert "build.zephyr-version-mismatch" not in codes(env)
    [note] = [i for i in env["issues"] if i["code"] == "build.zephyr-version-unchecked"]
    assert note["severity"] == "info" and "zephyr/VERSION" in note["message"]
    assert env["data"] is not None


def test_a_plan_with_no_zephyr_slice_is_not_checked(tmp_path):
    _proc, env, _project = _build(tmp_path, "v4.5.0", (4, 4, 1), backend="baremetal")
    assert not set(codes(env)) & set(_ZEPHYR_CODES), env["issues"]


@pytest.mark.parametrize("mode", ["--plan", "--materialise"])
def test_only_the_dispatching_build_is_checked(tmp_path, mode):
    project, sdk = _workspace(tmp_path, "v4.5.0", (4, 4, 1))
    plan = write_plan(project, plan_doc(slices=[_slice("m55_he", backend="zephyr")]))
    proc = run_tan("build", "--plan-from", str(plan), mode, "--sdk-root", str(sdk),
                   "--format", "json", cwd=project, env_overrides={"ZEPHYR_BASE": None})
    assert not set(codes(envelope_of(proc))) & set(_ZEPHYR_CODES)


def test_no_sdk_root_or_no_workspace_is_silent(tmp_path, monkeypatch):
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)
    project, sdk = _workspace(tmp_path, "v4.5.0", (4, 4, 1))
    assert zephyr_version_issues(project, None, has_zephyr_slice=True) == []
    lone = tmp_path / "lone-sdk"
    lone.mkdir()
    assert zephyr_version_issues(project, str(lone), has_zephyr_slice=True) == []
    assert zephyr_version_issues(project, str(sdk), has_zephyr_slice=False) == []
