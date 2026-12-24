# SPDX-License-Identifier: Apache-2.0
"""One captured program of `flash_cmd._spawn`, for example `west` or CMake. No J-Link is started here:
the one that writes the flash is in `flash_detached`, and every other one in `flash_jlink`."""
from __future__ import annotations

import subprocess
from collections.abc import Mapping
from typing import Any

from tan.core.subprocess_env import spawn_env


def run(argv: list[str], timeout: float, *, env: Mapping[str, str], **kw: Any) -> Any:
    """`subprocess.run` with its output as text. `env`: usually from `spawn_env` already; a second
    time changes nothing (tan-cli#992)."""
    text: dict[str, Any] = {
        "text": True, "encoding": "utf-8", "errors": "replace", **kw}
    return subprocess.run(argv, capture_output=True, timeout=timeout, env=spawn_env(base=env), **text)
