# SPDX-License-Identifier: Apache-2.0
"""The one stderr line a `--format json` check may tolerate (tan-cli#1600).

`load_board_yaml` warns on stderr when a board.yaml omits `som.hw_rev` and its
family has more than one buildable revision (alp-sdk#3155). The examples at
alp-sdk `a70eec741` omit it, so `tan generate` prints this one line for them.
`unexpected_stderr` drops that line, once, and returns whatever else stderr
carried; anything else, a traceback included, still fails the caller.

TEMPORARY: the tan-cli#1598 re-sync past alp-sdk `65b7c5a64` (where every
example sets `hw_rev: r2`) deletes this module and restores an empty-stderr
check at each call site. `test_planner_emit_parity.py`'s
`test_the_hw_rev_default_stderr_allowance_is_still_needed` fails once the
bound examples all set `som.hw_rev`, so the allowance cannot outlive its use.
"""

from __future__ import annotations

import re

HW_REV_DEFAULT_WARNING = re.compile(
    r"alp-sdk: WARNING: board\.yaml does not set som\.hw_rev, so this build "
    r"targets E1M-[A-Z0-9]+'s default hardware revision '(r[0-9]+)'\. "
    r"The [a-z0-9-]+ family has more than one buildable revision "
    r"\(r[0-9]+(?:, r[0-9]+)+\)\. Set `som\.hw_rev:` in board\.yaml to the "
    r"revision of your module \(for example `hw_rev: \1`\) so a later SDK "
    r"that changes the default cannot retarget this build\."
)


def unexpected_stderr(stderr: str) -> str:
    """`stderr` minus ONE line that is exactly the hw_rev-default warning."""
    lines = stderr.strip().splitlines()
    for i, line in enumerate(lines):
        if HW_REV_DEFAULT_WARNING.fullmatch(line):
            del lines[i]
            break
    return "\n".join(lines).strip()
