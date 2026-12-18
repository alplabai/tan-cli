# Copyright 2026 Alp Lab AB
# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1623: one timed-out module download must not fail the bootstrap."""

from __future__ import annotations

import sys

import pytest

from tan.commands import bootstrap_cmd, bootstrap_west_update
from tan.commands.bootstrap_west_update import run_west_update, worth_retrying

# From the CI run in the issue; other modules' output follows the error.
TIMED_OUT = " | ".join([
    "fatal: unable to access 'https://github.com/zephyrproject-rtos/nanopb/': "
    "Connection timed out after 300038 milliseconds",
    *(f"HEAD is now at {n:07x} module {n}" for n in range(20)),
    "ERROR: update failed for project nanopb",
])


@pytest.fixture
def waits(monkeypatch):
    seen: list[int] = []
    monkeypatch.setattr(bootstrap_west_update.time, "sleep", seen.append)
    return seen


def _runs(*results):
    left = list(results)
    return lambda _tail: left.pop(0), left


def test_a_timed_out_download_is_retried_and_then_succeeds(waits):
    run, left = _runs(TIMED_OUT, None)
    said: list[str] = []
    assert run_west_update(run, said.append) is None
    assert left == [] and waits == [15]
    assert said == ["'west update' failed; trying again in 15 s (attempt 2 of 3)"]


def test_it_gives_up_after_three_attempts_and_reports_the_last_lines(waits):
    run, left = _runs(TIMED_OUT, TIMED_OUT, TIMED_OUT, None)
    detail = run_west_update(run, lambda _line: None)
    assert left == [None] and waits == [15, 30]
    assert detail.endswith("ERROR: update failed for project nanopb")
    assert len(detail.split(" | ")) == 4


def test_an_unknown_cause_in_text_mode_is_retried_and_stays_a_failure(waits):
    run, left = _runs("", "", "")
    assert run_west_update(run, lambda _line: None) == ""
    assert left == [] and waits == [15, 30]


@pytest.mark.parametrize("detail", [
    "fatal: couldn't find remote ref 0123abc | ERROR: update failed for project x",
    "fatal: unable to access 'https://github.com/a/b/': The requested URL returned error: 403",
    "error: unable to write file x.c: No space left on device",
    "failed to launch /venv/bin/west: [Errno 2] No such file or directory",
    "/venv/bin/west did not finish within 3600s and was killed",
])
def test_an_error_another_attempt_cannot_fix_is_not_retried(waits, detail):
    run, _ = _runs(detail)
    assert run_west_update(run, lambda _line: None) == detail
    assert waits == []


@pytest.mark.parametrize("error", [
    "Could not resolve host: github.com",
    "error: RPC failed; curl 56 Recv failure: Connection reset by peer",
    "fatal: early EOF",
    "The requested URL returned error: 503",
])
def test_transport_errors_are_worth_retrying(error):
    assert worth_retrying(f"{error} | ERROR: update failed for project x")


def test_a_real_child_process_is_run_again_by_the_runner(waits, tmp_path):
    """Through the real `Runner`: fails like git the first time, then succeeds."""
    marker = tmp_path / "tried"
    child = tmp_path / "west.py"
    child.write_text(
        "import pathlib, sys\n"
        "marker = pathlib.Path(sys.argv[1])\n"
        "if marker.exists(): sys.exit(0)\n"
        "marker.touch()\n"
        "print('fatal: Connection timed out', file=sys.stderr)\n"
        "[print('HEAD is now at', n, file=sys.stderr) for n in range(50)]\n"
        "sys.exit(1)\n", encoding="utf-8")
    runner = bootstrap_cmd.Runner(json=True)
    argv = [sys.executable, str(child), str(marker)]
    assert run_west_update(lambda tail: runner.run(argv, tail_lines=tail), lambda _l: None) is None
    assert waits == [15] and len(runner.planned) == 2
