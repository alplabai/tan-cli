# SPDX-License-Identifier: Apache-2.0
"""`scripts/ci/matrix_verdict.py` waives a macOS leg that no runner ever took on
a PR, and nothing else (tan-cli#1613).

Each case runs the workflow's REAL step (its `env:` and `run:`, with the
`${{ }}` expressions filled in) against a `gh` on PATH that serves a job list
recorded from GitHub. Both required aggregators are covered: parity.yml's
`python-tests` and clean-host.yml's `freeze-and-smoke-all`.

The matrix result is recorded too, not guessed: a leg no runner takes is listed
as `cancelled`, but the matrix rolls up to `abandoned`. An earlier version of
this file paired the real listing with an invented `failure`, and passed while
the waiver could never fire.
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
#: How the jobs API lists a leg no runner ever took.
UNASSIGNED = {"conclusion": "cancelled", "runner_name": ""}
#: What the matrix then rolls up to, real failures beside it or not.
ABANDONED = "abandoned"
ATTEMPTS = 3

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None or shutil.which("python3") is None,
    reason="runs the step as its ubuntu-latest job does: bash, python3 and a `gh` script on PATH",
)

#: Call N serves `$FAKE_GH_DIR/N`, and past the last file, the last one again.
#: An empty file is an API error. Every call leaves a line in `calls`.
_FAKE_GH = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_GH_DIR/calls"
n=$(($(wc -l < "$FAKE_GH_DIR/calls")))
while [ ! -e "$FAKE_GH_DIR/$n" ] && [ "$n" -gt 1 ]; do n=$((n - 1)); done
if [ ! -s "$FAKE_GH_DIR/$n" ]; then
  echo "gh: Server Error (HTTP 502)" >&2
  exit 1
fi
cat "$FAKE_GH_DIR/$n"
"""


def _recording(name: str) -> dict:
    return json.loads((LISTINGS / f"{name}.json").read_text(encoding="utf-8"))


def _recorded(name: str) -> list[dict]:
    return _recording(name)["jobs"]


def _shard(os_name: str, shard: str) -> str:
    return f"python -- pytest shard ({os_name} {shard})"


def _with(jobs: list[dict], job_name: str, **changes) -> list[dict]:
    """A copy of `jobs` with one named job changed."""
    jobs = copy.deepcopy(jobs)
    (job,) = [j for j in jobs if j["name"] == job_name]
    job.update(changes)
    return jobs


def _all_green(jobs: list[dict]) -> list[dict]:
    """The recorded parity run as if both untaken shards had run."""
    for shard in ("2/4", "3/4"):
        jobs = _with(jobs, _shard(MACOS, shard), conclusion="success", runner_name="GitHub Actions 1")
    return jobs


def _page(jobs: list[dict]) -> list[dict]:
    return [{"total_count": len(jobs), "jobs": jobs}]


def _run(tmp_path, workflow, job_id, *, jobs, result, event, matrix_os="", plan="success", replies=None):
    """Execute the aggregator's verdict step.

    `replies` is what successive `gh` calls return, each a list of pages or
    `None` for an API error. By default every call returns `jobs`.
    """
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
    bindir, served, summary = tmp_path / "bin", tmp_path / "served", tmp_path / "summary"
    bindir.mkdir()
    served.mkdir()
    summary.touch()
    (served / "calls").touch()
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    for number, pages in enumerate([_page(jobs)] if replies is None else replies, start=1):
        (served / str(number)).write_text("" if pages is None else json.dumps(pages), encoding="utf-8")
    env = {
        **os.environ,
        **step_env,
        "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_DIR": str(served),
        "GITHUB_STEP_SUMMARY": str(summary),
        "MATRIX_VERDICT_RETRY_SECONDS": "0",
    }

    proc = subprocess.run(
        ["bash", "-c", step["run"]], cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False
    )
    calls = (served / "calls").read_text(encoding="utf-8").splitlines()
    return proc, calls, summary.read_text(encoding="utf-8")


def _parity(tmp_path, matrix_os, jobs, *, result=ABANDONED, event="pull_request", replies=None):
    return _run(
        tmp_path, "parity.yml", "python-tests",
        jobs=jobs, result=result, event=event, matrix_os=matrix_os, replies=replies,
    )


def _clean_host(tmp_path, jobs, *, result=ABANDONED, event="pull_request", plan="success"):
    return _run(
        tmp_path, "clean-host.yml", "freeze-and-smoke-all",
        jobs=jobs, result=result, event=event, plan=plan,
    )


# --- parity.yml ------------------------------------------------------------


def test_the_recorded_shortage_rolled_up_to_abandoned():
    recording = _recording("parity")
    assert recording["matrix_result"] == ABANDONED
    untaken = [j["name"] for j in recording["jobs"] if j["conclusion"] == "cancelled"]
    assert sorted(untaken) == [_shard(MACOS, "2/4"), _shard(MACOS, "3/4")]


@pytest.mark.parametrize("matrix_os", [UBUNTU, WINDOWS, MACOS])
def test_a_fully_green_matrix_passes_and_waives_nothing(tmp_path, matrix_os):
    proc, calls, summary = _parity(
        tmp_path, matrix_os, _all_green(_recorded("parity")), result="success"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls == [] and summary == ""
    assert "NOT TESTED" not in proc.stdout


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize("result", [ABANDONED, "cancelled", "failure"])
def test_macos_shards_no_runner_ever_took_are_waived_and_named(tmp_path, event, result):
    proc, calls, summary = _parity(tmp_path, MACOS, _recorded("parity"), event=event, result=result)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(calls) == 1
    assert "--paginate" in calls[0] and "/actions/runs/1/attempts/2/jobs" in calls[0]
    for text in (proc.stdout, summary):
        assert "NOT TESTED" in text and "no runner ever took them" in text
        assert _shard(MACOS, "2/4") in text and _shard(MACOS, "3/4") in text
    # Only the untested shards are named as such.
    assert _shard(MACOS, "0/4") not in summary


@pytest.mark.parametrize("matrix_os", [UBUNTU, WINDOWS])
def test_an_untaken_macos_shard_does_not_touch_the_other_contexts(tmp_path, matrix_os):
    proc, _, summary = _parity(tmp_path, matrix_os, _recorded("parity"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert summary == ""


@pytest.mark.parametrize(
    ("matrix_os", "change"),
    [
        (MACOS, {"conclusion": "failure"}),
        # No runner recorded, but not cancelled either: only the pair is waived.
        (MACOS, {"conclusion": "failure", "runner_name": ""}),
        # Cancelled while running: the runner is recorded.
        (MACOS, {"conclusion": "cancelled"}),
        (MACOS, {"conclusion": "timed_out"}),
        (MACOS, {"conclusion": "skipped", "runner_name": None}),
        (MACOS, {"conclusion": "a state GitHub adds later"}),
        (WINDOWS, UNASSIGNED),
        (WINDOWS, {"conclusion": "failure"}),
        (UBUNTU, UNASSIGNED),
        (UBUNTU, {"conclusion": "failure"}),
    ],
)
def test_a_real_failure_beside_an_untaken_shard_still_fails(tmp_path, matrix_os, change):
    # `abandoned` hides it in the roll-up: run 50254201420 had 14 failed shards
    # and 1 untaken. A definite failure is not retried.
    name = _shard(matrix_os, "0/4")
    proc, calls, summary = _parity(tmp_path, matrix_os, _with(_recorded("parity"), name, **change))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"::error::did not pass: {name}" in proc.stdout
    assert len(calls) == 1 and summary == ""


def test_a_failure_on_one_os_leaves_the_other_contexts_green(tmp_path):
    jobs = _with(_all_green(_recorded("parity")), _shard(WINDOWS, "0/4"), conclusion="failure")
    proc, _, _ = _parity(tmp_path, UBUNTU, jobs, result="failure")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def _missing(jobs):
    return [j for j in jobs if j["name"] != _shard(MACOS, "0/4")]


def _unfinished(jobs):
    return _with(jobs, _shard(MACOS, "0/4"), status="queued", conclusion=None, runner_name="")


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
    ("edit", "message", "listings"),
    [
        (_missing, "expected exactly the legs", ATTEMPTS),
        (lambda jobs: [], "expected exactly the legs", ATTEMPTS),
        (_unfinished, "did not finish", ATTEMPTS),
        (_duplicated, "expected exactly the legs", 1),
        (_extra, "expected exactly the legs", 1),
        (_no_runner_field, "unexpected shape", 1),
        # The rolled-up result says something failed; the listing must agree.
        (_all_green, "but every listed leg did", 1),
    ],
    ids=["missing", "empty", "unfinished", "duplicated", "extra", "no-runner-field", "contradiction"],
)
def test_a_listing_that_does_not_add_up_fails(tmp_path, edit, message, listings):
    proc, calls, summary = _parity(tmp_path, MACOS, edit(_recorded("parity")))
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "::error::" in proc.stdout and message in proc.stdout
    assert len(calls) == listings and summary == ""


def test_a_lasting_api_error_fails_after_a_bounded_number_of_tries(tmp_path):
    proc, calls, _ = _parity(tmp_path, MACOS, None, replies=[None])
    assert proc.returncode == 1 and len(calls) == ATTEMPTS
    assert "::error::could not list this run's jobs: gh: Server Error (HTTP 502)" in proc.stdout


def _short_page(jobs):
    return [{"total_count": len(jobs), "jobs": jobs[:10]}]


@pytest.mark.parametrize(
    "first_reply",
    [
        lambda jobs: None,
        _short_page,
        lambda jobs: _page(_missing(jobs)),
        lambda jobs: _page(_unfinished(jobs)),
    ],
    ids=["api-error", "short-listing", "missing-shard", "unfinished-shard"],
)
def test_a_passing_blip_is_retried_and_then_judged(tmp_path, first_reply):
    jobs = _recorded("parity")
    proc, calls, summary = _parity(tmp_path, MACOS, None, replies=[first_reply(jobs), _page(jobs)])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(calls) == 2 and "NOT TESTED" in summary


def test_a_retry_still_sees_a_real_failure(tmp_path):
    failed = _with(_recorded("parity"), _shard(MACOS, "0/4"), conclusion="failure")
    proc, calls, _ = _parity(tmp_path, MACOS, None, replies=[None, _page(failed)])
    assert proc.returncode == 1 and len(calls) == 2
    assert "::error::did not pass" in proc.stdout


def test_every_page_is_read_and_a_short_listing_fails(tmp_path):
    jobs = _recorded("parity")
    first = _short_page(jobs)
    second = [{"total_count": len(jobs), "jobs": jobs[10:]}]
    (tmp_path / "whole").mkdir()
    (tmp_path / "short").mkdir()

    whole, _, _ = _parity(tmp_path / "whole", MACOS, None, replies=[first + second])
    short, calls, _ = _parity(tmp_path / "short", MACOS, None, replies=[first])

    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert short.returncode == 1 and "job list is incomplete" in short.stdout
    assert len(calls) == ATTEMPTS


@pytest.mark.parametrize("event", ["push", "repository_dispatch", "workflow_dispatch", "schedule"])
@pytest.mark.parametrize("result", [ABANDONED, "cancelled", "failure"])
def test_other_events_get_no_waiver(tmp_path, event, result):
    # `push` is also what release.yml's `workflow_call` reports for a tag.
    proc, calls, summary = _parity(tmp_path, MACOS, _recorded("parity"), event=event, result=result)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "allow no waiver" in proc.stdout
    assert calls == [] and summary == ""


@pytest.mark.parametrize("result", ["skipped", "", "unknown"])
def test_a_matrix_that_did_not_run_fails(tmp_path, result):
    proc, calls, _ = _parity(tmp_path, MACOS, _recorded("parity"), result=result)
    assert proc.returncode == 1 and calls == []


# --- clean-host.yml --------------------------------------------------------

DARWIN = ["clean host (freeze): tan-aarch64-apple-darwin", "clean host (freeze): tan-x86_64-apple-darwin"]
LINUX_FREEZE = "clean host (freeze): tan-x86_64-unknown-linux-gnu"
WINDOWS_FREEZE = "clean host (freeze): tan-x86_64-pc-windows-msvc.exe"


@pytest.mark.parametrize("name", DARWIN)
def test_clean_host_waives_a_macos_freeze_no_runner_ever_took(tmp_path, name):
    proc, _, summary = _clean_host(tmp_path, _with(_recorded("clean_host"), name, **UNASSIGNED))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "NOT TESTED" in summary and name in summary


@pytest.mark.parametrize(
    ("name", "change"),
    [
        (DARWIN[0], {"conclusion": "failure"}),
        (DARWIN[0], {"conclusion": "failure", "runner_name": ""}),
        (DARWIN[0], {"conclusion": "cancelled"}),
        (LINUX_FREEZE, UNASSIGNED),
        (LINUX_FREEZE, {"conclusion": "failure"}),
        (WINDOWS_FREEZE, UNASSIGNED),
    ],
)
def test_clean_host_fails_on_a_real_failure_beside_an_untaken_leg(tmp_path, name, change):
    untaken = _with(_recorded("clean_host"), DARWIN[1], **UNASSIGNED)
    proc, _, summary = _clean_host(tmp_path, _with(untaken, name, **change))
    assert proc.returncode == 1 and summary == ""
    assert f"::error::did not pass: {name}" in proc.stdout


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_clean_host_gets_no_waiver_on_other_events(tmp_path, event):
    jobs = _with(_recorded("clean_host"), DARWIN[0], **UNASSIGNED)
    proc, calls, _ = _clean_host(tmp_path, jobs, event=event)
    assert proc.returncode == 1 and calls == []


@pytest.mark.parametrize("plan", ["failure", "cancelled", "skipped", ABANDONED])
def test_clean_host_fails_when_the_matrix_plan_did(tmp_path, plan):
    proc, calls, _ = _clean_host(tmp_path, _recorded("clean_host"), result="success", plan=plan)
    assert proc.returncode == 1 and calls == []
