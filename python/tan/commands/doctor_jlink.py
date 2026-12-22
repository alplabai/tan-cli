# SPDX-License-Identifier: Apache-2.0
"""How `tan doctor` finds J-Link Commander and reads its version (tan-cli#1694).

The same finder and the same way to start it as `tan flash`, so doctor judges the J-Link a
flash would use: `resolve_jlink` (`TAN_JLINK`, PATH, the SEGGER install folders) and
`_spawn_jlink` (`-NoGui 1`, `exec DisableAutoUpdateFW` as the first script line)."""
from __future__ import annotations

import os
import re

from tan.commands.flash_cmd import _spawn_jlink
from tan.core.jlink_binary import ENV_OVERRIDE, explicit_jdk_refusal, resolve_jlink
from tan.core.probe import PROBE_TIMEOUT_S

#: The two lines Commander prints first: `SEGGER J-Link Commander V9.50 (Compiled ...)`
#: and `DLL version V9.50, compiled ...`. Anything else is skipped, such as the result of
#: `exec`, which Commander prints since V9.88.
_VERSION_RE = re.compile(r"(?:J-Link Commander|DLL version)\s+V(\d+)\.(\d+)")


def find_commander(project_dir: str) -> tuple[str | None, str | None]:
    """`(path, problem)`: the Commander `tan flash` would run for the project, and, when
    `TAN_JLINK` is set but unusable, why. tan never replaces a named binary by another one,
    so doctor does not either."""
    found = resolve_jlink(None, project_dir=project_dir)
    if found is not None:
        return found.path, None
    named = os.environ.get(ENV_OVERRIDE)
    if not named:
        return None, None
    return None, explicit_jdk_refusal(None) or f"{ENV_OVERRIDE} names {named}, which is no file."


def jlink_banner(jlink_exe: str, timeout: int = PROBE_TIMEOUT_S) -> str | None:
    """What Commander prints when it starts, version first, or `None` when it printed
    nothing or could not run.

    Its script only switches the probe firmware update off and exits, so no probe is
    opened: an update written to a clone probe cannot be undone. There is no version
    option (`-?` is refused, tan-cli#641). The output counts whatever the exit status is,
    because the version is printed before Commander decides that.

    Commander only: `JLinkGDBServerCL` runs no script and would hold its port until the
    timeout."""
    outcome = _spawn_jlink(
        [jlink_exe, "-NoGui", "1", "-CommanderScript"], "exit\n", True, timeout,
        executable=jlink_exe, no_stdin=True, script_prefix="tan-doctor-",
    )
    return outcome.stdout or None


def banner_version(banner: str | None) -> tuple[int, int] | None:
    """The J-Link version a banner states, `(9, 50)` for V9.50."""
    match = _VERSION_RE.search(banner or "")
    return (int(match.group(1)), int(match.group(2))) if match else None
