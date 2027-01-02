# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1548: `status: ok` of a `tan flash` entry does not say that something was written."""
from __future__ import annotations

import os

import pytest

from tests.commands.test_flash_command import OK_SLICE, envelope, run_flash


@pytest.mark.skipif(os.name == "nt", reason="the stand-in `west` is a /bin/sh script")
def test_a_dry_run_entry_reads_like_a_real_write(tmp_path):
    """docs/commands.md, "The JSON result of `tan flash --dry-run`": the entry of a preview and
    of a real write differ in `message` only, and no field of the envelope says dry-run. `PATH`
    holds the stand-in `west` alone, so no real tool can be started."""
    tools = tmp_path / "bin"
    tools.mkdir()
    ran = tmp_path / "west-ran"
    west = tools / "west"
    west.write_text(f'#!/bin/sh\necho "$@" >> "{ran}"\n', encoding="utf-8")
    west.chmod(0o755)
    manifest = OK_SLICE.replace("flash_args: {}", "flash_args: {runner: openocd}")

    results = []
    for argv in (["--dry-run"], []):
        exit_code, out, _ = run_flash(
            tmp_path, "--format", "json", *argv, env={"PATH": str(tools)}, manifest=manifest
        )
        payload = envelope(out)
        assert (exit_code, payload["ok"]) == (0, True), payload
        assert "dryRun" not in payload["data"], payload
        [entry] = payload["data"]["entries"]
        results.append({k: v for k, v in entry.items() if k != "message"})
        assert ran.exists() is (not argv), payload

    assert results[0] == results[1]
    assert (results[0]["status"], results[0]["rc"]) == ("ok", 0)
