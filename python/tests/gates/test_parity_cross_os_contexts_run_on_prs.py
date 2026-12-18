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
4. the aggregator hands the shards' real result, and the full list of shards it
   stands for, to `scripts/ci/matrix_verdict.py` on every leg and event. What
   that script passes and fails is executed in `test_matrix_verdict.py`;
5. release.yml grants every permission parity.yml's jobs ask for, or a tag dies
   in `startup_failure` with zero jobs.

Nothing is skipped by path today. If that changes, the skip has to be proven
here: an undecided or failed decision must still run the shards.
"""

from __future__ import annotations

from pathlib import Path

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

    # A checkout and the check, so there is no room for a stub beside it.
    checkout, step = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert [s for s in (checkout, step) if "if" in s or s.get("continue-on-error")] == []
    assert step["run"] == "python3 scripts/ci/matrix_verdict.py"
    assert step["env"]["MATRIX_RESULT"] == "${{ needs.python-tests-shard.result }}"
    assert step["env"]["EVENT_NAME"] == "${{ github.event_name }}"


def test_the_aggregator_expects_exactly_the_shards_the_matrix_builds():
    shards = _job(SHARDS)
    # The shard job's `name:` template, evaluated by hand for each leg.
    assert shards["name"] == (
        "python -- pytest shard (${{ matrix.os }} "
        "${{ matrix.shard == 'parity' && 'parity, whole' || format('{0}/4', matrix.shard) }})"
    )
    labels = ["parity, whole" if s == "parity" else f"{s}/4" for s in shards["strategy"]["matrix"]["shard"]]
    env = _job(AGGREGATOR)["steps"][-1]["env"]
    assert env["EXPECTED_LEGS"].splitlines() == [
        f"python -- pytest shard (${{{{ matrix.os }}}} {label})" for label in labels
    ]
    assert env["LEG_PREFIX"] == "python -- pytest shard (${{ matrix.os }} "
    assert env["MATRIX_PREFIX"] == "python -- pytest shard ("


def test_release_grants_every_permission_parity_asks_for():
    # GitHub checks this before any job runs, whatever the job's `if:` says.
    release = yaml.safe_load((PARITY.parent / "release.yml").read_text(encoding="utf-8"))
    granted = release["jobs"]["python-gates"]["permissions"]
    levels = {"none": 0, "read": 1, "write": 2}
    workflow = _workflow()
    blocks = [workflow["permissions"], *(j["permissions"] for j in workflow["jobs"].values() if "permissions" in j)]
    assert len(blocks) >= 3
    missing = [
        f"{scope}: {level}"
        for block in blocks
        for scope, level in block.items()
        if levels[granted.get(scope, "none")] < levels[level]
    ]
    assert missing == []
