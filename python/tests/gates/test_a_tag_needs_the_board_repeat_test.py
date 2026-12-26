# SPDX-License-Identifier: Apache-2.0
"""`release.yml` refuses a tag without a board repeat test before it builds anything (tan-cli#1693). The
rules are in `scripts/test_board_proof.py`; this is only how the workflow uses them."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
bash = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="runs a step of a Linux job")


def _needs(job):
    needs = JOBS[job].get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def _step():
    (step,) = [s for s in JOBS["verify-version"]["steps"] if "board_proof.py" in s.get("run", "")]
    return step


def test_nothing_is_built_or_published_before_the_check():
    step = _step()
    assert "if" not in step and "continue-on-error" not in step
    assert "if" not in JOBS["verify-version"] and "continue-on-error" not in JOBS["verify-version"]
    for job in ("build", "release", "propose-dev-version-bump"):
        assert "verify-version" in _needs(job) and "if" not in JOBS[job], job
    assert "release" in _needs("publish_pypi")


def test_only_this_job_reads_statuses_and_none_writes_them():
    assert JOBS["verify-version"]["permissions"] == {"contents": "read", "statuses": "read"}
    assert [name for name, job in JOBS.items() if "statuses" in job.get("permissions", {})] == [
        "verify-version"]


def test_the_step_has_the_token_of_the_job():
    assert _step()["env"] == {"GH_TOKEN": "${{ github.token }}"}


def test_no_expression_is_expanded_in_a_script():
    (page,) = [s for s in JOBS["release"]["steps"] if "build_release_notes.py" in s.get("run", "")]
    (gate,) = JOBS["release_gate"]["steps"]
    assert not [s for s in (_step(), page, gate) if "${{" in s["run"]]
    assert page["env"]["BOARD_TEST"] == "${{ needs.verify-version.outputs.board_test }}"
    assert JOBS["verify-version"]["outputs"]["board_test"] == f"${{{{ steps.{_step()['id']}.outputs.line }}}}"


@bash
@pytest.mark.parametrize("rows,code", [
    (json.dumps([{"id": n, "context": f"board-repeat-test/{name}", "state": "success",
                  "description": "300/50/20 runs, J-Link V10.16, tan 9.9.9"}
                 for n, name in enumerate(("linux", "windows"))]), 0), ("[]", 1)])
def test_the_step_itself(tmp_path, rows, code):
    """With a stand-in for `gh`. It asks for the commit that is checked out."""
    (tmp_path / "bin").mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.write_text(f"#!/bin/sh\necho \"$*\" >> '{tmp_path}/calls'\necho '{rows}'\n", encoding="utf-8")
    git = tmp_path / "bin" / "git"
    git.write_text(f"#!/bin/sh\necho {'c' * 40}\n", encoding="utf-8")
    python = tmp_path / "bin" / "python"
    python.write_text(f"#!/bin/sh\nexec '{shutil.which('python3')}' \"$@\"\n", encoding="utf-8")
    for program in (gh, git, python):
        program.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
           "GITHUB_REF_NAME": "v9.9.9", "GITHUB_OUTPUT": str(tmp_path / "output"), "GH_TOKEN": "x"}
    done = subprocess.run(["bash", "-eo", "pipefail", "-c", _step()["run"]], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == code, done.stderr
    assert (tmp_path / "calls").read_text(encoding="utf-8") == (
        f"api repos/alplabai/tan-cli/commits/{'c' * 40}/statuses?per_page=100&page=1\n")
    if code == 0:
        assert (tmp_path / "output").read_text(encoding="utf-8") == (
            "line=Board repeat test on this commit. Linux: passed (300 connections, 50 RAM runs and 20 "
            "flashes with J-Link V10.16). Windows: passed (300 connections, 50 RAM runs and 20 flashes with "
            "J-Link V10.16).\n")
    else:
        assert "::error::The board repeat test has no result on Linux" in done.stderr


NOTHING = "this attempt built and published nothing for v9.9.9"
SPENT = "the tag is now spent"
STAYS = "the tag stays where it is"


@bash
@pytest.mark.parametrize("tag", ["v9.9.9", "v9.9.9-rc1"])
@pytest.mark.parametrize("verify,release,code,said,never", [
    ("failure", "skipped", 1, STAYS, SPENT), ("cancelled", "skipped", 1, STAYS, SPENT),
    ("success", "skipped", 1, SPENT, STAYS), ("success", "failure", 1, SPENT, STAYS),
    ("success", "success", 0, "", SPENT)])
def test_the_last_job_calls_a_tag_spent_only_after_the_check(
        tmp_path, tag, verify, release, code, said, never):
    (step,) = JOBS["release_gate"]["steps"]
    assert _needs("release_gate") == {"verify-version", "release", "publish_pypi"}
    env = {**os.environ, "GITHUB_REF_NAME": tag, "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
           "VERIFY_RESULT": verify, "RELEASE_RESULT": release, "PYPI_DECLARED": "false",
           "PYPI_RESULT": release if "-" not in tag else "skipped", "PYPI_PUBLISHED": "false"}
    done = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == code and said in done.stdout and never not in done.stdout
    if said == STAYS:
        assert done.stdout.count("::error::") == 1 and NOTHING in done.stdout


def test_the_docs_have_the_exact_line():
    text = (ROOT / "docs/release-contract.md").read_text(encoding="utf-8")
    script = (ROOT / "python/scripts/board_proof.py").read_text(encoding="utf-8")
    line = "Board repeat test: not run on Windows for this pre-release."
    assert f"```\n{line}\n```" in text and f'NOT_ON_WINDOWS = "{line}"' in script
