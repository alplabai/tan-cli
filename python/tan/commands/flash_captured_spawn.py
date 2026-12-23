# SPDX-License-Identifier: Apache-2.0
"""One captured program of `flash_cmd._spawn` (tan-cli#1712).

`subprocess.run` kills its program on a Ctrl-C and at the time limit. For a J-Link that writes the
flash this leaves an incomplete program on the board, so tan never kills that one."""
from __future__ import annotations

import io
import subprocess
from collections.abc import Mapping
from typing import Any

from tan.commands import flash_cmd as fc
from tan.core.subprocess_env import spawn_env


class StillRuns(subprocess.TimeoutExpired):
    """The time limit of a program that tan did not kill."""


def run(
    argv: list[str], keep: bool, timeout: float, *, env: Mapping[str, str], **kw: Any,
) -> Any:
    """Like `subprocess.run` with its output as text. `keep`: never kill it. `env`: usually from
    `spawn_env` already; a second time changes nothing (tan-cli#992)."""
    env = spawn_env(base=env)
    if not keep:
        return subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, **kw)
    proc = subprocess.Popen(  # noqa: S603
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **kw)
    out, err = (fc._Tee(stream, io.StringIO()) for stream in (proc.stdout, proc.stderr))
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise StillRuns(argv, timeout, output=out.text(), stderr=err.text()) from None
    return subprocess.CompletedProcess(
        argv, proc.returncode, *(t.text().replace("\r\n", "\n") for t in (out, err)))
