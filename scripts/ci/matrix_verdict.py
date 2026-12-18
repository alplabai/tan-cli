#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pass or fail a required context from the matrix legs behind it (tan-cli#1613).

GitHub gives a dependent job ONE result for a whole matrix. That is too coarse
when hosted macOS runners run short. A leg no runner takes is listed by the jobs
API as `cancelled` with an empty `runner_name`, and it makes the whole matrix
roll up to `abandoned` -- even when other legs really failed (run 50254201420:
14 failed, 1 never taken). So the roll-up alone can neither pass nor waive.

On a `pull_request` (into any branch) or `merge_group` whose matrix did not
succeed, this lists the run attempt's jobs and judges only the legs the context
stands for. ONE case is waived: a macOS leg that was cancelled and that no
runner ever took (same policy as alp-sdk#3158). That is normally a runner
shortage, but a run cancelled while the leg was still queued looks the same.
Waived legs are named as NOT TESTED.

Every other event is strict: only a fully successful matrix passes, and the API
is not consulted. A release never ships on a waiver.

Anything unexpected fails: a duplicate or extra leg, or a state this script does
not know. An API error or a listing that is not complete yet is retried a few
times first, then fails too.

Environment:
  EVENT_NAME     `github.event_name`
  MATRIX_RESULT  `needs.<matrix job>.result`
  MATRIX_PREFIX  how every leg of the whole matrix is named
  LEG_PREFIX     how the legs this context stands for are named
  EXPECTED_LEGS  those legs' exact names, one per line
  REPO, RUN_ID, RUN_ATTEMPT, GH_TOKEN  for `gh api`
  MATRIX_VERDICT_RETRY_SECONDS  optional wait between listings (tests set 0)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

WAIVER_EVENTS = ("pull_request", "merge_group")
#: Roll-ups the per-leg listing may overrule. Any other value fails outright.
LISTED_RESULTS = ("abandoned", "cancelled", "failure")
#: Worst case 3 x 30 s + 2 x 5 s = 100 s, inside the jobs' 5-minute timeout.
ATTEMPTS = 3
GH_TIMEOUT_SECONDS = 30
RETRY_SECONDS = "5"


class Refused(Exception):
    """The context must fail, for the reason in the message."""


class NotReady(Refused):
    """As `Refused`, but listing the jobs again may settle it."""


def list_jobs(repo: str, run_id: str, attempt: str) -> list[dict]:
    """Every job of this run attempt, or `NotReady`."""
    path = f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
    try:
        proc = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", path],
            capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NotReady(f"could not list this run's jobs: {exc}") from exc
    if proc.returncode != 0:
        raise NotReady(f"could not list this run's jobs: {proc.stderr.strip()}")
    try:
        pages = json.loads(proc.stdout)
        jobs = [job for page in pages for job in page["jobs"]]
        totals = {page["total_count"] for page in pages}
    except (ValueError, KeyError, TypeError) as exc:
        raise NotReady(f"could not read this run's job list: {exc!r}") from exc
    if totals != {len(jobs)}:
        raise NotReady(f"job list is incomplete: got {len(jobs)}, GitHub reports {sorted(totals)}")
    return jobs


def no_macos_runner_took_it(job: dict) -> bool:
    """This macOS leg was cancelled before any runner took it."""
    labels = job["labels"]
    return (
        job["conclusion"] == "cancelled"
        and job["runner_name"] in ("", None)
        and bool(labels)
        and all(label.startswith("macos-") for label in labels)
    )


def judge(jobs: list[dict], matrix_prefix: str, leg_prefix: str, expected: list[str]) -> list[str]:
    """The waived legs' names. `Refused` if any leg neither passed nor is waived."""
    legs = [job for job in jobs if job["name"].startswith(leg_prefix)]
    names = sorted(job["name"] for job in legs)
    if not expected or names != sorted(expected):
        missing = set(expected) - set(names)
        raise (NotReady if missing else Refused)(
            f"expected exactly the legs {sorted(expected)}, found {names}"
        )

    waived, bad, unfinished = [], [], []
    for job in legs:
        state = f"{job['status']}/{job['conclusion']}, runner {job['runner_name'] or 'none'}"
        print(f"{job['name']}: {state}")
        if job["status"] != "completed":
            unfinished.append(f"{job['name']} ({state})")
        elif job["conclusion"] == "success":
            continue
        elif no_macos_runner_took_it(job):
            waived.append(job["name"])
        else:
            bad.append(f"{job['name']} ({state})")
    if bad:
        raise Refused("did not pass: " + "; ".join(bad))
    if unfinished:
        raise NotReady("did not finish: " + "; ".join(unfinished))

    # The matrix did not succeed, so some leg of it must say why.
    if all(j["conclusion"] == "success" for j in jobs if j["name"].startswith(matrix_prefix)):
        raise Refused("the matrix did not succeed, but every listed leg did")
    return sorted(waived)


def verdict(env: dict[str, str]) -> list[str]:
    """The waived legs' names on a pass, else `Refused`."""
    event, result = env["EVENT_NAME"], env["MATRIX_RESULT"]
    print(f"event {event}; matrix result: {result}")
    if result == "success":
        return []
    if event not in WAIVER_EVENTS:
        raise Refused(f"the matrix concluded '{result}', and '{event}' runs allow no waiver")
    if result not in LISTED_RESULTS:
        raise Refused(f"the matrix concluded '{result}'")
    expected = [line.strip() for line in env["EXPECTED_LEGS"].splitlines() if line.strip()]
    for attempt in range(1, ATTEMPTS + 1):
        try:
            jobs = list_jobs(env["REPO"], env["RUN_ID"], env["RUN_ATTEMPT"])
            return judge(jobs, env["MATRIX_PREFIX"], env["LEG_PREFIX"], expected)
        except NotReady as exc:
            if attempt == ATTEMPTS:
                raise
            print(f"attempt {attempt} of {ATTEMPTS}: {exc}; listing the jobs again")
            time.sleep(float(env.get("MATRIX_VERDICT_RETRY_SECONDS", RETRY_SECONDS)))
        except (KeyError, TypeError, AttributeError) as exc:
            raise Refused(f"a listed job has an unexpected shape: {exc!r}") from exc
    raise Refused("no attempt reached a verdict")


def main() -> int:
    try:
        waived = verdict(dict(os.environ))
    except Refused as exc:
        print(f"::error::{exc}")
        return 1
    if not waived:
        print("PASS: every leg this context stands for succeeded")
        return 0
    message = (
        f"PASS, but {len(waived)} macOS leg(s) were NOT TESTED: "
        f"{'; '.join(waived)}. They were cancelled and no runner ever took them, "
        "normally a hosted macOS runner shortage."
    )
    print(f"::warning::{message}")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
        summary.write(message + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
