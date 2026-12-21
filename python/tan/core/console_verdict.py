# SPDX-License-Identifier: Apache-2.0
"""The RAM-run verdict convention: a self-checking image ends its console with a
`RESULT PASS ...` or `RESULT FAIL ...` line (alp-sdk's bench and benchmark apps).

One definition, read by `tan flash --ram --ram-console` (tan-cli#1643) and by the
on-device model parser (`tan.core.model_device`, tan-cli#1387). Pure."""
from __future__ import annotations

import re

#: The two verdict prefixes, as the apps print them.
RESULT_PASS = "RESULT PASS"
RESULT_FAIL = "RESULT FAIL"

#: A verdict starts the line, after at most one `[tag]` and one `word:` tag -- the
#: shapes alp-sdk's examples print: `RESULT FAIL: ...`, `[se] RESULT FAIL: ...`,
#: `f%d: RESULT FAIL (no buffer)`, `[evkdemo] ENCODER: RESULT PASS -- ...`. It is
#: followed by the end of the line, white space, `:` or `(`. `RESULT PASSED`,
#: `XRESULT FAIL`, a mention inside a sentence and a Zephyr log-subsystem line
#: (`<inf> app: RESULT ...`) are not verdicts.
_VERDICT_RE = re.compile(r"^(?:\[[^\]]*\]\s*)?(?:[\w.-]+:\s*)?RESULT (PASS|FAIL)(?=$|[\s:(])")


def line_verdict(line: str) -> str | None:
    """`"pass"`, `"fail"` or `None` for one console line (surrounding white space ignored)."""
    match = _VERDICT_RE.match(line.strip())
    return match.group(1).lower() if match else None


def console_result(text: str) -> tuple[str | None, str | None]:
    """The console's verdict and the line that decided it.

    Any `RESULT FAIL` line makes it `"fail"` (the first one is returned), so a later
    PASS cannot hide an earlier failure; otherwise the last `RESULT PASS` line makes it
    `"pass"`; a console with neither is `(None, None)`. This reads what the buffer
    holds: a wrapped or truncated ring buffer can have lost the verdict, and a verdict
    found is not proof that this image wrote it."""
    passed: str | None = None
    for raw in text.splitlines():
        verdict = line_verdict(raw)
        if verdict == "fail":
            return "fail", raw.strip()
        if verdict == "pass":
            passed = raw.strip()
    return ("pass", passed) if passed is not None else (None, None)
