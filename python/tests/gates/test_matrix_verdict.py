# SPDX-License-Identifier: Apache-2.0
"""`scripts/ci/matrix_verdict.py` waives a macOS runner shortage on a PR, and
nothing else (tan-cli#1613).

Each case runs the workflow's REAL step (its `env:` and `run:`, with the
`${{ }}` expressions filled in) against a `gh` on PATH that serves a job list
recorded from GitHub. Both required aggregators are covered: parity.yml's
`python-tests` and clean-host.yml's `freeze-and-smoke-all`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
LISTINGS = REPO_ROOT / "python" / "tests" / "fixtures" / "ci_job_listings"
UBUNTU, WINDOWS, MACOS = "ubuntu-latest", "windows-latest", "macos-latest"
UNASSIGNED = {"conclusion": "cancelled", "runner_name": ""}

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or shutil.which("python3") is None,
    reason="runs the step as its ubuntu-latest job does: bash, python3 and a `gh` script on PATH",
)

#: Serves `$FAKE_GH_PAGES`, or fails like an API error when it is unset. Leaves
#: a trace, so a test can prove the API was not consulted.
_FAKE_GH = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_GH_CALLS"
if [ -z "${FAKE_GH_PAGES:-}" ]; then
  echo "gh: Server Error (HTTP 502)" >&2
  exit 1
fi
cat "$FAKE_GH_PAGES"
"""


def _recorded(name: str) -> list[dict]:
    return json.loads((LISTINGS / f"{name}.json").read_text(encoding="utf-8"))["jobs"]


def _shard(os_name: str, shard: str) -> str:
    return f"python -- pytest shard ({os_name} {shard})"


def _with(jobs: list[dict], name: str, **changes) -> list[dict]:
    """A copy of `jobs` with one named job changed."""
    jobs = copy.deepcopy(jobs)
    (job,) = [j for j in jobs if j["name"] == name]
    job.update(changes)
    return jobs


def _all_green(jobs: list[dict]) -> list[dict]:
    """The recorded parity run as if both unassigned shards had run."""
    for shard in ("2/4", "3/4"):
        jobs = _with(jobs, _shard(MACOS, shard), conclusion="success", runner_name="GitHub Actions 1")
    return jobs


def _run(tmp_path, workflow, job_id, *, jobs, result, event, matrix_os="", plan="success", pages=None):
    """Execute the aggregator's verdict step. `jobs=None` is an API error."""
    step = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"][job_id]["steps"][-1]
    values = {
        "github.token": "stub",
        "github.repository": "alplabai/tan-cli",
        "github.run_id": "1",
        "github.run_attempt": "2",
        "github.event_name": event,
        "matrix.os": matrix_os,
        "needs.python-tests-shard.result": result,
        "needs.freeze-and-smoke.result": result,
        "needs.matrix-plan.result": plan,
    }
    step_env = {
        key: re.sub(r"\$\{\{\s*(.+?)\s*\}\}", lambda m: values[m.group(1)], value)
        for key, value in step["env"].items()
    }
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    calls, summary = tmp_path / "calls", tmp_path / "summary"
    calls.touch()
    summary.touch()
    env = {
        **os.environ,
        **step_env,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_CALLS": str(calls),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    if jobs is not None and pages is None:
        pages = [{"total_count": len(jobs), "jobs": jobs}]
    if pages is not None:
        listing = tmp_path / "pages.json"
        listing.write_text(json.dumps(pages), encoding="utf-8")
        env["FAKE_GH_PAGES"] = str(listing)

    proc = subprocess.run(
        ["bash", "-c", step["run"]], cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False
    )
    return proc, calls.read_text(encoding="utf-8"), summary.read_text(encoding="utf-8")


def _parity(tmp_path, matrix_os, jobs, *, result="failure", event="pull_request", pages=None):
    return _run(
        tmp_path, "parity.yml", "python-tests",
        jobs=jobs, result=result, event=event, matrix_os=matrix_os, pages=pages,
    )


def _clean_host(tmp_path, jobs, *, result="failure", event="pull_request", plan="success"):
    return _run(
        tmp_path, "clean-host.yml", "freeze-and-smoke-all",
        jobs=jobs, result=result, event=event, plan=plan,
    )


# --- parity.yml ------------------------------------------------------------


@pytest.mark.parametrize("matrix_os", [UBUNTU, WINDOWS, MACOS])
def test_a_fully_green_matrix_passes_and_waives_nothing(tmp_path, matrix_os):
    proc, calls, summary = _parity(
        tmp_path, matrix_os, _all_green(_recorded("parity")), result="success"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls == summary == ""
    assert "NOT TESTED" not in proc.stdout


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_macos_shards_that_never_got_a_runner_are_waived_and_named(tmp_path, event, result):
    proc, calls, summary = _parity(tmp_path, MACOS, _recorded("parity"), event=event, result=result)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--paginate" in calls and "/actions/runs/1/attempts/2/jobs" in calls
    for text in (proc.stdout, summary):
        assert "NOT TESTED" in text
        assert _shard(MACOS, "2/4") in text and _shard(MACOS, "3/4") in text
    # Only the untested shards are named as such.
    assert _shard(MACOS, "0/4") not in summary


@pytest.mark.parametrize("matrix_os", [UBUNTU, WINDOWS])
def test_a_macos_shortage_does_not_touch_the_other_contexts(tmp_path, matrix_os):
    proc, _, summary = _parity(tmp_path, matrix_os, _recorded("parity"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert summary == ""


@pytest.mark.parametrize(
    ("matrix_os", "change"),
    [
        (MACOS, {"conclusion": "failure"}),
        # Cancelled while running: the runner is recorded.
        (MACOS, {"conclusion": "cancelled"}),
        (MACOS, {"conclusion": "timed_out"}),
        (MACOS, {"conclusion": "skipped", "runner_name": None}),
        (MACOS, {"conclusion": None, "status": "queued", "runner_name": ""}),
        (MACOS, {"conclusion": "a state GitHub adds later"}),
        (WINDOWS, UNASSIGNED),
        (WINDOWS, {"conclusion": "failure"}),
        (UBUNTU, UNASSIGNED),
        (UBUNTU, {"conclusion": "failure"}),
    ],
)
def test_every_other_non_success_fails_even_beside_a_waivable_shard(tmp_path, matrix_os, change):
    name = _shard(matrix_os, "0/4")
    proc, _, summary = _parity(tmp_path, matrix_os, _with(_recorded("parity"), name, **change))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"::error::did not pass: {name}" in proc.stdout
    assert summary == ""


def test_a_failure_on_one_os_leaves_the_other_contexts_green(tmp_path):
    jobs = _with(_all_green(_recorded("parity")), _shard(WINDOWS, "0/4"), conclusion="failure")
    proc, _, _ = _parity(tmp_path, UBUNTU, jobs)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _missing(jobs):
    return [j for j in jobs if j["name"] != _shard(MACOS, "0/4")]


def _duplicated(jobs):
    return jobs + [j for j in jobs if j["name"] == _shard(MACOS, "0/4")]


def _extra(jobs):
    (shard,) = [j for j in jobs if j["name"] == _shard(MACOS, "0/4")]
    return [*jobs, {**shard, "name": _shard(MACOS, "4/5")}]


def _no_runner_field(jobs):
    jobs = copy.deepcopy(jobs)
    for job in jobs:
        del job["runner_name"]
    return jobs


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_missing, "expected exactly the legs"),
        (_duplicated, "expected exactly the legs"),
        (_extra, "expected exactly the legs"),
        (lambda jobs: [], "expected exactly the legs"),
        (_no_runner_field, "unexpected shape"),
        # The rolled-up result says something failed; the listing must agree.
        (_all_green, "but every listed leg did"),
    ],
    ids=["missing", "duplicated", "extra", "empty", "no-runner-field", "contradiction"],
)
def test_a_listing_that_does_not_add_up_fails(tmp_path, edit, message):
    proc, _, _ = _parity(tmp_path, MACOS, edit(_recorded("parity")))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert message in proc.stdout


def test_an_api_error_fails(tmp_path):
    proc, calls, _ = _parity(tmp_path, MACOS, None)
    assert proc.returncode == 1 and calls
    assert "could not list this run's jobs: gh: Server Error (HTTP 502)" in proc.stdout


def test_every_page_is_read_and_a_short_listing_fails(tmp_path):
    jobs = _recorded("parity")
    total = len(jobs)
    first = {"total_count": total, "jobs": jobs[:10]}
    second = {"total_count": total, "jobs": jobs[10:]}
    (tmp_path / "whole").mkdir()
    (tmp_path / "short").mkdir()

    whole, _, _ = _parity(tmp_path / "whole", MACOS, jobs, pages=[first, second])
    short, _, _ = _parity(tmp_path / "short", MACOS, jobs, pages=[first])

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert short.returncode == 1 and "job list is incomplete" in short.stdout


@pytest.mark.parametrize("event", ["push", "repository_dispatch", "workflow_dispatch", "schedule"])
def test_other_events_get_no_waiver(tmp_path, event):
    # `push` is also what release.yml's `workflow_call` reports for a tag.
    proc, calls, summary = _parity(tmp_path, MACOS, _recorded("parity"), event=event)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "allow no waiver" in proc.stdout
    assert calls == summary == ""


@pytest.mark.parametrize("result", ["skipped", "", "unknown"])
def test_a_matrix_that_did_not_run_fails(tmp_path, result):
    proc, calls, _ = _parity(tmp_path, MACOS, _recorded("parity"), result=result)
    assert proc.returncode == 1 and calls == ""


# --- clean-host.yml --------------------------------------------------------

DARWIN = ["clean host (freeze): tan-aarch64-apple-darwin", "clean host (freeze): tan-x86_64-apple-darwin"]
LINUX_FREEZE = "clean host (freeze): tan-x86_64-unknown-linux-gnu"
WINDOWS_FREEZE = "clean host (freeze): tan-x86_64-pc-windows-msvc.exe"


@pytest.mark.parametrize("name", DARWIN)
def test_clean_host_waives_a_macos_freeze_with_no_runner(tmp_path, name):
    proc, _, summary = _clean_host(tmp_path, _with(_recorded("clean_host"), name, **UNASSIGNED))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NOT TESTED" in summary and name in summary


@pytest.mark.parametrize(
    ("name", "change"),
    [
        (DARWIN[0], {"conclusion": "failure"}),
        (DARWIN[0], {"conclusion": "cancelled"}),
        (LINUX_FREEZE, UNASSIGNED),
        (WINDOWS_FREEZE, UNASSIGNED),
    ],
)
def test_clean_host_fails_on_every_other_leg_result(tmp_path, name, change):
    proc, _, summary = _clean_host(tmp_path, _with(_recorded("clean_host"), name, **change))
    assert proc.returncode == 1 and summary == ""
    assert f"::error::did not pass: {name}" in proc.stdout


def test_clean_host_gets_no_waiver_on_a_push(tmp_path):
    jobs = _with(_recorded("clean_host"), DARWIN[0], **UNASSIGNED)
    proc, calls, _ = _clean_host(tmp_path, jobs, event="push")
    assert proc.returncode == 1 and calls == ""


@pytest.mark.parametrize("plan", ["failure", "cancelled", "skipped"])
def test_clean_host_fails_when_the_matrix_plan_did(tmp_path, plan):
    proc, calls, _ = _clean_host(tmp_path, _recorded("clean_host"), result="success", plan=plan)
    assert proc.returncode == 1 and calls == ""
