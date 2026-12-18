# SPDX-License-Identifier: Apache-2.0
"""`clean-host.yml` reports ONE context branch protection can require (tan-cli#1392).

No per-leg `freeze-and-smoke` context is required, so a red leg on its own
blocks nothing. `freeze-and-smoke-all` is the fix, same shape as parity.yml's
`python-tests`: one real check over the whole matrix, on every event.

What this pins, each easy to undo by accident:

1. The job always runs (`always()`), on a `pull_request` and on a
   `merge_group`, and depends on BOTH `matrix-plan` and
   `freeze-and-smoke` -- a `matrix-plan` failure skips the whole matrix, and a
   check that only read `freeze-and-smoke` would still see that (`skipped`),
   but naming both keeps the error message honest about which one broke.
2. There is no stub, and the matrix behind "all legs" holds all four hosts on
   a `pull_request` too. tan-cli#1390 cut it to Linux there, so with the merge
   queue off the context passed with three legs never run (tan-cli#1613).
3. The real check's shell body EXECUTES to the right exit code for every
   result GitHub can hand it -- run here through `bash`, not grepped, since
   `!= "success"` vs `= "failure"` reads alike and only the first one fails a
   skipped or cancelled matrix. Run as a `push`, which allows no waiver; the
   PR-only macOS runner waiver is executed in `test_matrix_verdict.py`.
4. No `freeze-and-smoke` step is `continue-on-error`, which would turn a red
   leg into a `success` rollup and the aggregator green with it.
5. No `run:` body in the file interpolates `${{ matrix.* }}` inline (the
   issue's zizmor future-proofing ask); values reach the shell through `env:`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "clean-host.yml"
AGGREGATOR = "freeze-and-smoke-all"
REQUIRED_NAME = "clean host (freeze): all legs"
AGGREGATOR_IF = "${{ always() && github.event_name != 'release' }}"
#: `abandoned` is what a matrix rolls up to when no runner ever took a leg.
GITHUB_JOB_RESULTS = ("success", "failure", "cancelled", "skipped", "abandoned")
ALL_HOSTS = ["macos-15", "macos-15-intel", "ubuntu-latest", "windows-latest"]


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    return workflow.get("on", workflow.get(True))


def _aggregator() -> dict:
    return _workflow()["jobs"][AGGREGATOR]


def _step(name_prefix: str) -> dict:
    matches = [s for s in _aggregator()["steps"] if s.get("name", "").startswith(name_prefix)]
    assert len(matches) == 1, f"expected one step named {name_prefix!r}, found {len(matches)}"
    return matches[0]


def test_the_aggregator_always_reports_under_its_required_name():
    workflow = _workflow()
    job = workflow["jobs"][AGGREGATOR]

    assert job["name"] == REQUIRED_NAME
    assert set(job["needs"]) == {"matrix-plan", "freeze-and-smoke"}
    # always(): without it a failed leg SKIPS the aggregator, and a skipped
    # required check never reports.
    assert job["if"] == AGGREGATOR_IF
    triggers = _triggers(workflow)
    assert "pull_request" in triggers and "merge_group" in triggers


def test_the_real_check_runs_on_every_event_including_pull_request():
    # tan-cli#1524: a PR-wide stub never read the legs that do run on a PR, so a
    # red Linux freeze showed the required context green.
    assert not [s for s in _aggregator()["steps"] if s.get("name", "").startswith("stub pass")]
    assert "if" not in _step("verify every freeze-and-smoke leg")


@pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("python3") is None,
    reason="needs bash and python3 to execute the plan step body",
)
@pytest.mark.parametrize("event", ["pull_request", "merge_group", "push", "workflow_dispatch"])
def test_the_plan_lists_every_host_on_every_event(event, tmp_path):
    # tan-cli#1613. EXECUTED, not grepped: the old narrowing lived in the body.
    jobs = _workflow()["jobs"]
    (plan,) = jobs["matrix-plan"]["steps"]
    output = tmp_path / "output"
    env = {
        **os.environ,
        "EVENT_NAME": event,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }

    proc = subprocess.run(
        ["bash", "-c", plan["run"]], env=env, capture_output=True, text=True, check=False
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    key, _, value = output.read_text(encoding="utf-8").strip().partition("=")
    assert key == "include"
    legs = json.loads(value)
    assert sorted(leg["os"] for leg in legs) == ALL_HOSTS
    # The aggregator must expect exactly these legs, by their evaluated names.
    assert jobs["freeze-and-smoke"]["name"] == "clean host (freeze): ${{ matrix.asset }}"
    expected = _step("verify every freeze-and-smoke leg")["env"]["EXPECTED_LEGS"].splitlines()
    assert expected == [f"clean host (freeze): {leg['asset']}" for leg in legs]
    # ...and the matrix consumes that list whole.
    assert jobs["freeze-and-smoke"]["strategy"]["matrix"] == {
        "include": "${{ fromJSON(needs.matrix-plan.outputs.include) }}"
    }


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to execute the step body")
@pytest.mark.parametrize("plan", GITHUB_JOB_RESULTS)
@pytest.mark.parametrize("freeze", GITHUB_JOB_RESULTS)
def test_the_real_check_passes_only_when_both_needs_succeeded(plan, freeze):
    body = _step("verify every freeze-and-smoke leg")["run"]
    env = {**os.environ, "EVENT_NAME": "push", "PLAN_RESULT": plan, "MATRIX_RESULT": freeze}

    proc = subprocess.run(
        ["bash", "-c", body], cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False
    )

    expected_ok = plan == "success" and freeze == "success"
    assert (proc.returncode == 0) is expected_ok, proc.stdout + proc.stderr
    if not expected_ok:
        assert f"concluded '{freeze if plan == 'success' else plan}'" in proc.stdout


def test_no_freeze_leg_step_can_mask_its_own_failure():
    job = _workflow()["jobs"]["freeze-and-smoke"]
    masked = [s.get("name", s.get("uses")) for s in job["steps"] if s.get("continue-on-error")]
    assert masked == []
    assert not job.get("continue-on-error")


def test_no_run_body_interpolates_a_matrix_value_inline():
    offenders = [
        f"{job_id}/{step.get('name', '?')}"
        for job_id, job in _workflow()["jobs"].items()
        for step in job.get("steps", [])
        if re.search(r"\$\{\{\s*matrix\.", step.get("run", ""))
    ]
    assert offenders == []
