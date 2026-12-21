# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1664: a dispatching `tan build` that cannot write
`system-manifest.yaml` fails (`ok: false`, exit 1, `build.manifest-write-failed`
as an error), and leaves no previous run's manifest behind for `tan flash`.

Driven through the real CLI for each cause the issue names: no SDK root
resolves, the plan has no `boardYaml`, and the planner's emit fails.
"""
import pytest

from tests.commands.test_build_command import (
    ALL_ARTEFACTS,
    assert_built_but_no_manifest,
    envelope_of,
    project,  # noqa: F401 -- pytest fixture, imported for its side effect
    run_tan,
    two_slice_plan,
    write_plan,
)


def _marker_only_sdk(project):
    """Passes the `scripts/alp_project.py` SDK-root check, has no metadata, so
    the planner cannot emit a system-manifest from it."""
    sdk = project.parent / "marker-only-sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8", newline="")
    return sdk


@pytest.mark.parametrize("case", ["no-sdk-root", "no-board-yaml", "emit-error"])
def test_a_manifest_that_cannot_be_written_fails_the_build(project, monkeypatch, case):
    monkeypatch.delenv("ALP_SDK_ROOT", raising=False)
    doc = two_slice_plan(ALL_ARTEFACTS)
    extra = []
    if case == "no-board-yaml":
        doc["boardYaml"] = ""
        extra = ["--sdk-root", str(_marker_only_sdk(project))]
    elif case == "emit-error":
        (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
        extra = ["--sdk-root", str(_marker_only_sdk(project)), "--board-yaml", "board.yaml"]
    stale = project / "build" / "system-manifest.yaml"
    stale.parent.mkdir(parents=True)
    stale.write_text("slices: []  # previous run\n", encoding="utf-8")

    plan = write_plan(project, doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", *extra, "--format", "json",
        cwd=project,
    )

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    assert env["issues"][0]["code"] == "build.manifest-write-failed"
    message = env["issues"][0]["message"]
    if case == "no-sdk-root":
        assert "no alp-sdk checkout resolved" in message, message
    elif case == "no-board-yaml":
        assert "the plan has no board.yaml to project it from" in message, message
    else:
        assert "no alp-sdk checkout resolved" not in message, message
        assert "no board.yaml" not in message, message
    # The slices themselves built; only the manifest is missing.
    assert {s["coreId"]: s["status"] for s in env["data"]["slices"]} == {
        "aaa_probe": "ok", "zzz_nocmd": "skipped",
    }
    # The previous run's manifest is gone, so `tan flash` cannot program from it;
    # the rest of the build tree stays.
    assert not stale.exists()
    for artefact in ALL_ARTEFACTS:
        assert (project / artefact).is_file(), artefact


def test_text_mode_fails_too(project, monkeypatch):
    monkeypatch.delenv("ALP_SDK_ROOT", raising=False)
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan("build", "--plan-from", str(plan), "--execute", cwd=project)
    assert proc.returncode == 1, proc.stderr
    assert "error: system-manifest.yaml was not written" in proc.stderr, proc.stderr


def test_plan_and_materialise_promise_no_manifest(project, monkeypatch):
    """`--plan-from` alone and `--materialise` dispatch nothing and write no
    manifest, so they neither fail on it nor touch an existing one."""
    monkeypatch.delenv("ALP_SDK_ROOT", raising=False)
    existing = project / "build" / "system-manifest.yaml"
    existing.parent.mkdir(parents=True)
    existing.write_text("slices: []\n", encoding="utf-8")
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    for mode in ([], ["--materialise"]):
        proc = run_tan(
            "build", "--plan-from", str(plan), *mode, "--format", "json", cwd=project
        )
        env = envelope_of(proc)
        assert proc.returncode == 0 and env["ok"] is True, env
        assert "build.manifest-write-failed" not in [i["code"] for i in env["issues"]]
    assert existing.is_file()
