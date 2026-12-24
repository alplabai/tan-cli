# SPDX-License-Identifier: Apache-2.0
"""One captured program of `flash_cmd._spawn`. A J-Link that writes the flash is not started here
but in `flash_detached`: `subprocess.run` kills its program on a Ctrl-C and at the time limit."""
from __future__ import annotations

import subprocess
from collections.abc import Mapping
from typing import Any

from tan.core.subprocess_env import spawn_env


def run(argv: list[str], timeout: float, *, env: Mapping[str, str], **kw: Any) -> Any:
    """`subprocess.run` with its output as text. `env`: usually from `spawn_env` already; a second
    time changes nothing (tan-cli#992)."""
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=spawn_env(base=env), **kw)
