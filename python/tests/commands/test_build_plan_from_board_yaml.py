# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1647: `tan build --plan-from FILE --execute` with a relative
`boardYaml` (alp-sdk emits it as given to `--input`, e.g.
`tests/fixtures/compiler-llvm/board.yaml`). The post-build manifest used to
resolve it against the cwd, fail, and leave `system-manifest.yaml` stale under
`ok: true`. It now resolves under the SDK root or the build root before
anything runs, and a path that names no file is refused."""

from __future__ import annotations

from pathlib import Path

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


def _build(plan: Path, sdk: Path, proj: Path, cwd: Path):
    return run_tan(
        "build", "--plan-from", str(plan), "--execute", "--sdk-root", str(sdk),
        "--project", str(proj), "--format", "json", cwd=cwd,
    )


def test_relative_board_yaml_naming_no_file_is_refused_before_anything_runs(tmp_path):
    sdk, proj, elsewhere = _layout(tmp_path)
    doc = plan_doc()
    doc["boardYaml"] = _REL
    plan = write_plan(elsewhere, doc)
    proc = _build(plan, sdk, proj, elsewhere)
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False
    assert codes(env) == ["build.plan-board-yaml-unresolved"], env["issues"]
    assert _REL in env["issues"][0]["message"]
    assert written_tree(proj) == []


def test_relative_board_yaml_resolves_under_the_sdk_root_not_the_cwd(tmp_path):
    sdk, proj, elsewhere = _layout(tmp_path)
    fixture = sdk / _REL
    fixture.parent.mkdir(parents=True)
    fixture.write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    doc = plan_doc()
    doc["boardYaml"] = _REL
    plan = write_plan(elsewhere, doc)
    proc = _build(plan, sdk, proj, elsewhere)
    env = envelope_of(proc)
    assert "build.plan-board-yaml-unresolved" not in codes(env), env["issues"]
    # Reached dispatch (empty PATH: the slice is skipped as a missing tool).
    assert "build.missing-tool" in codes(env), env["issues"]
    for issue in env["issues"]:
        assert "file not found: tests" not in issue["message"], issue
