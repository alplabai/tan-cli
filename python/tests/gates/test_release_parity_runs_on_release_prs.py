# SPDX-License-Identifier: Apache-2.0
"""The comparison with the published alp-sdk runs on a release PR, not only
after the tag is pushed (tan-cli#1688), and picks the alp-sdk release the tag
would pick. The step that picks it is executed here, with a stand-in `gh`."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PARITY = REPO_ROOT / ".github" / "workflows" / "parity.yml"

#: As in test_release_notes_step_executes.py: `bash` on Windows can be the WSL
#: launcher, and the step runs only on ubuntu-latest.
needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None or sys.platform == "win32",
    reason="the step only runs on ubuntu-latest",
)


def _job() -> dict:
    return yaml.safe_load(PARITY.read_text(encoding="utf-8"))["jobs"]["release-sdk-parity"]


def _resolve_step() -> dict:
    return next(s for s in _job()["steps"] if s.get("id") == "alp_sdk_release")


def test_the_job_runs_for_a_tag_and_for_a_release_pr():
    job = _job()
    assert job["if"] == "${{ inputs.python_only || startsWith(github.head_ref, 'release/v') }}"
    assert not job.get("continue-on-error")
    # Every step runs in both cases, so the PR cannot pass a weaker check.
    assert [s.get("name") for s in job["steps"] if "if" in s or s.get("continue-on-error")] == []


def test_a_pull_request_passes_no_tag_name():
    # `github.ref_name` is `<number>/merge` there, never a tan tag.
    assert _resolve_step()["env"]["TAN_TAG"] == (
        "${{ github.event_name != 'pull_request' && github.ref_name || '' }}")


@needs_bash
@pytest.mark.parametrize(
    ("tan_tag", "tan_version", "expected"),
    [
        ("v0.9.0-rc3", "unused", "newest-with-pre-releases"),
        ("v0.9.0", "unused", "latest-stable"),
        ("", "0.9.0-rc3", "newest-with-pre-releases"),
        ("", "0.9.0", "latest-stable"),
    ],
)
def test_a_release_pr_picks_the_release_its_tag_would_pick(tmp_path, tan_tag, tan_version, expected):
    version_py = tmp_path / "python" / "tan" / "version.py"
    version_py.parent.mkdir(parents=True)
    version_py.write_text(f'# TAN_VERSION = "1.0.0"\nTAN_VERSION = "{tan_version}"\n', encoding="utf-8")
    result, output = _run_resolve(tmp_path, tan_tag)
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"tag={expected}\n"


@needs_bash
def test_a_release_pr_without_a_version_fails(tmp_path):
    version_py = tmp_path / "python" / "tan" / "version.py"
    version_py.parent.mkdir(parents=True)
    version_py.write_text("", encoding="utf-8")
    result, output = _run_resolve(tmp_path, "")
    assert result.returncode == 1
    assert "no TAN_VERSION" in result.stdout
    assert output == ""


def _run_resolve(cwd: Path, tan_tag: str) -> tuple[subprocess.CompletedProcess, str]:
    gh = cwd / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        "  */releases/latest) echo latest-stable ;;\n"
        "  *) echo newest-with-pre-releases ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    output = cwd / "output"
    output.touch()
    env = {
        **os.environ,
        "PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "TAN_TAG": tan_tag,
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _resolve_step()["run"]],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
    )
    return result, output.read_text(encoding="utf-8")
