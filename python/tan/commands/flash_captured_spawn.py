# SPDX-License-Identifier: Apache-2.0
"""One captured program of `flash_cmd._spawn`. A J-Link that writes the flash is not started here
but in `flash_detached`: `subprocess.run` kills its program on a Ctrl-C and at the time limit."""
from __future__ import annotations

import contextlib
import os
import subprocess
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from tan.core.subprocess_env import spawn_env

#: Gets the number of each program that starts now.
_started: Callable[[int], None] | None = None


@contextlib.contextmanager
def tells(started: Callable[[int], None]) -> Iterator[None]:
    """Until the end of the block, `started(pid)` is called right after each start."""
    global _started
    before, _started = _started, started
    try:
        yield
    finally:
        _started = before


def run(argv: list[str], timeout: float, *, env: Mapping[str, str], **kw: Any) -> Any:
    """`subprocess.run` with its output as text. `env`: usually from `spawn_env` already; a second
    time changes nothing (tan-cli#992)."""
    text: dict[str, Any] = {
        "text": True, "encoding": "utf-8", "errors": "replace", **kw}
    if _started is None:
        return subprocess.run(
            argv, capture_output=True, timeout=timeout, env=spawn_env(base=env), **text)
    with subprocess.Popen(  # noqa: S603 -- as `subprocess.run`, which does not tell the number
            argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=spawn_env(base=env),
            **text) as proc:
        try:
            _started(proc.pid)
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as late:
            proc.kill()
            if os.name == "nt":  # only now Windows gives the output
                late.stdout, late.stderr = proc.communicate()
            else:
                proc.wait()
            raise
        except BaseException:
            proc.kill()
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)
