# Copyright 2026 Alp Lab AB
# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1623: one timed-out module download must not fail the bootstrap."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from tan.commands import bootstrap_cmd, bootstrap_west_update
from tan.commands.bootstrap_west_update import run_west_update, worth_retrying
from tests.commands.test_bootstrap_export import FACTS

ACCESS = "fatal: unable to access 'https://github.com/zephyrproject-rtos/nanopb/': "

# From the CI run in the issue; other modules' output follows the error.
TIMED_OUT = " | ".join([
    f"{ACCESS}Connection timed out after 300038 milliseconds",
    *(f"HEAD is now at {n:07x} module {n}" for n in range(20)),
    "ERROR: update failed for project nanopb",
])


@pytest.fixture
def waits(monkeypatch):
    seen: list[int] = []
    # Not `time.sleep` itself: Python also sleeps while it waits for a child process to end.
    monkeypatch.setattr(bootstrap_west_update, "time", SimpleNamespace(sleep=seen.append))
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
    assert detail.endswith("ERROR: update failed for project nanopb (after 3 attempts)")
    assert len(detail.split(" | ")) == 4


def test_an_unknown_cause_in_text_mode_is_retried_and_stays_a_failure(waits):
    run, left = _runs("", "", "")
    assert run_west_update(run, lambda _line: None) == ""
    assert left == [] and waits == [15, 30]


@pytest.mark.parametrize("detail", [
    "fatal: couldn't find remote ref 0123abc | ERROR: update failed for project x",
    f"{ACCESS}The requested URL returned error: 403",
    f"{ACCESS}The requested URL returned error: 404",
    f"{ACCESS}SSL certificate problem: unable to get local issuer certificate",
    f"{ACCESS}CONNECT tunnel failed, response 407",
    "error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403",
    "warning: unable to access '/home/u/.config/git/attributes': Permission denied"
    " | fatal: couldn't find remote ref 0123abc",
    "error: unable to write file x.c: No space left on device",
    "failed to launch /venv/bin/west: [Errno 2] No such file or directory",
    "/venv/bin/west did not finish within 3600s and was killed",
    "HEAD is now at 0123abc net: fix connection reset | fatal: bad object 0123abc",
])
def test_an_error_another_attempt_cannot_fix_is_not_retried(waits, detail):
    run, _ = _runs(detail)
    assert run_west_update(run, lambda _line: None) == detail
    assert waits == []


@pytest.mark.parametrize("error", [
    # Printed by real git against a server that fails this way.
    f"{ACCESS}schannel: failed to receive handshake, SSL/TLS connection failed",
    f"{ACCESS}GnuTLS, handshake failed: The TLS connection was non-properly terminated.",
    f"{ACCESS}Empty reply from server",
    f"{ACCESS}end of response with 4970 bytes missing",
    # The repository's own name must not look like a certificate error.
    "fatal: unable to access 'https://github.com/a/mbedtls-certificate/': Connection timed out",
    # Known forms, not reproduced.
    f"{ACCESS}Could not resolve host: github.com",
    f"{ACCESS}The requested URL returned error: 429",
    f"{ACCESS}The requested URL returned error: 503",
    "error: RPC failed; curl 56 Recv failure: Connection reset by peer",
    "fatal: early EOF",
])
def test_a_failed_download_is_worth_retrying(error):
    assert worth_retrying(f"{error} | ERROR: update failed for project x")


def test_a_real_child_process_is_run_again_by_the_runner(waits, tmp_path):
    """Through the real `Runner`: fails like git the first time, then succeeds."""
    marker = tmp_path / "tried"
    child = tmp_path / "west.py"
    child.write_text(
        "import os, pathlib, sys, time\n"
        "marker = pathlib.Path(sys.argv[1])\n"
        "if marker.exists(): sys.exit(0)\n"
        "marker.touch()\n"
        "print('fatal: Connection timed out', file=sys.stderr)\n"
        "[print('HEAD is now at', n, file=sys.stderr) for n in range(50)]\n"
        "sys.stderr.flush(); os.close(1); os.close(2)\n"  # its output ends before the process does
        "time.sleep(0.3); os._exit(1)\n", encoding="utf-8")
    runner = bootstrap_cmd.Runner(json=True)
    argv = [sys.executable, str(child), str(marker)]
    assert run_west_update(lambda tail: runner.run(argv, tail_lines=tail), lambda _l: None) is None
    assert waits == [15] and len(runner.planned) == 2


@pytest.mark.parametrize("is_windows", [True, False])
def test_bootstrap_itself_retries_with_the_same_directory_and_environment(
    waits, monkeypatch, tmp_path, is_windows
):
    (tmp_path / ".west").mkdir()
    (tmp_path / "west").touch()
    results, spawns = [TIMED_OUT, None], []

    def fake_run(self, argv, cwd=None, extra_env=None, tail_lines=4):  # noqa: ARG001
        spawns.append((argv, cwd, extra_env))
        return results.pop(0)

    monkeypatch.setattr(bootstrap_cmd.Runner, "run", fake_run)
    monkeypatch.setattr(
        bootstrap_cmd.Runner, "capture", lambda self, argv, cwd=None: FACTS.west_extension_guard)
    ws = bootstrap_cmd.Workspace(
        is_windows=is_windows, facts=FACTS, repo_root=tmp_path / "alp-sdk",
        workspace_dir=tmp_path, venv_dir=tmp_path / ".venv")
    venv = bootstrap_cmd.VenvBin(tmp_path / "python", tmp_path / "west", "bin")

    assert bootstrap_cmd.west_phase(
        ws, venv, bootstrap_cmd.Log(json_mode=True), bootstrap_cmd.Runner(json=True), False
    ) is None
    assert waits == [15] and len(spawns) == 2 and spawns[0] == spawns[1]
    argv, cwd, extra_env = spawns[0]
    assert "update" in argv and cwd == tmp_path
    assert extra_env == (bootstrap_cmd.FORCE_GIT_LONG_PATHS_ENV if is_windows else None)
