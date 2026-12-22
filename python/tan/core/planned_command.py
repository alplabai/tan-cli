# SPDX-License-Identifier: Apache-2.0
"""How an argv is shown in `tan bootstrap --dry-run`'s `data.plannedCommands`."""
from __future__ import annotations

import re

#: What a shell would act on inside a pip requirement: pasted unquoted,
#: `pip install ply>=3.10` installs any `ply` and writes a file named `=3.10`.
_SHELL_ACTIVE = re.compile(r"[<>|&;]")


def planned_command(argv: list[str]) -> str:
    """``argv`` on one line, its requirement specifiers safe to paste.

    Double quotes mean the same in a POSIX shell, PowerShell and `cmd`, unless
    the argument (an environment marker) holds some itself. The program and the
    `# tan downloads ...` notes are left as they are. This is display only: tan
    spawns the argv list, never a shell.
    """
    if argv[:1] == ["#"]:
        return " ".join(argv)
    quote = lambda a: f"'{a}'" if '"' in a else f'"{a}"'  # noqa: E731
    return " ".join([*argv[:1], *(quote(a) if _SHELL_ACTIVE.search(a) else a for a in argv[1:])])
