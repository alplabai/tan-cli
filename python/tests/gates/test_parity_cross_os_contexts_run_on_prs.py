# SPDX-License-Identifier: Apache-2.0
"""`parity.yml`'s Windows and macOS contexts cannot pass on a PR that did not
run their shards (tan-cli#1613).

`python -- pytest across python/ (windows-latest|macos-latest)` are required
on `dev`. tan-cli#1390 built only the Linux shards on a `pull_request` and
stub-passed those two, leaving the real run to the merge queue. The queue was
then switched off, and PRs merged with neither suite having run.

A context is honest only if every link holds, so each is pinned here:

1. the workflow runs on every PR, with no path or branch filter;
2. the shard matrix is a LITERAL list of all three hosts and all five legs, so
   no event can narrow it;
3. nothing in a shard can skip the suite or hide its failure;
4. the aggregator reads the shards' real result on every leg and event, and
   passes on `success` alone -- its step body is executed, not grepped.

Nothing is skipped by path today. If that changes, the skip has to be proven
here: an undecided or failed decision must still run the shards.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PARITY = REPO_ROOT / ".github" / "workflows" / "parity.yml"
SHARDS = "python-tests-shard"
AGGREGATOR = "python-tests"
HOSTS = ["ubuntu-latest", "windows-latest", "macos-latest"]
SUITE_STEP = "pytest (python/tests, excluding tests/gates -- see seam1 above)"
LEDGER_STEP = "run the ledger-immutability gate cross-OS (tan-cli#1152)"


def _workflow() -> dict:
    return yaml.safe_load(PARITY.read_text(encoding="utf-8"))


def _job(job_id: str) -> dict:
    return _workflow()["jobs"][job_id]


def test_the_workflow_runs_on_every_pull_request():
    workflow = _workflow()
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    # `None` is the bare `pull_request:`. A filter would leave the required
    # contexts unreported on the PRs it excludes.
    assert triggers["pull_request"] is None
    # Kept so the merge queue can be re-enabled.
    assert "merge_group" in triggers


def test_every_host_is_sharded_on_every_event():
    job = _job(SHARDS)
    # Whole-dict equality: an `${{ }}` expression loads as a `str`, and an
    # `exclude:` would be an extra key.
    assert job["strategy"]["matrix"] == {"os": HOSTS, "shard": [0, 1, 2, 3, "parity"]}
    assert job["runs-on"] == "${{ matrix.os }}"
    assert "if" not in job
    assert "needs" not in job


def test_no_shard_step_can_skip_the_suite_or_hide_its_failure():
    job = _job(SHARDS)
    assert job.get("continue-on-error") in (None, False)
    soft = [s.get("name") for s in job["steps"] if s.get("continue-on-error") not in (None, False)]
    assert soft == []
    # The one conditional step is an extra gate, not the suite.
    assert [s.get("name") for s in job["steps"] if "if" in s] == [LEDGER_STEP]
    assert [s.get("name") for s in job["steps"]].count(SUITE_STEP) == 1


def test_the_aggregator_is_one_unconditional_check_per_required_context():
    job = _job(AGGREGATOR)
    assert job["name"] == "python -- pytest across python/ (${{ matrix.os }})"
    assert job["strategy"]["matrix"] == {"os": HOSTS}
    assert job["needs"] == SHARDS
    # always(): a failed shard would otherwise SKIP this job, and a skipped
    # required context does not block a merge.
    assert job["if"] == "always()"
    assert job.get("continue-on-error") in (None, False)

    # Exactly one step, so there is no room for a stub beside the real check.
    (step,) = job["steps"]
    assert "if" not in step
    assert step.get("continue-on-error") in (None, False)
    assert step["env"] == {"SHARD_RESULT": "${{ needs.python-tests-shard.result }}"}


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash to execute the step body")
@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", ""])
def test_the_aggregator_passes_only_when_the_shards_succeeded(result):
    (step,) = _job(AGGREGATOR)["steps"]

    proc = subprocess.run(
        ["bash", "-c", step["run"]],
        env={**os.environ, "SHARD_RESULT": result},
        capture_output=True,
        text=True,
        check=False,
    )

    assert (proc.returncode == 0) is (result == "success"), proc.stdout + proc.stderr
