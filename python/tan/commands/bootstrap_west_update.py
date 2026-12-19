# Copyright 2026 Alp Lab AB
# SPDX-License-Identifier: Apache-2.0
"""`west update`, retried when a module download fails (tan-cli#1623).

It fetches dozens of repositories from github.com, and west exits non-zero if a
single one times out. One slow connection used to fail the whole bootstrap.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

#: Same count and waiting time as the toolchain downloads
#: (`bootstrap_cmd.TOOLCHAIN_INSTALL_ATTEMPTS` / `TOOLCHAIN_RETRY_BACKOFF_S`).
WEST_UPDATE_ATTEMPTS = 3
WEST_UPDATE_BACKOFF_S = 15

#: Removed before matching, so a repository's name is never read as an error.
_QUOTED_URL = re.compile(r"'https?://[^']*'")

#: git's prefix for every HTTP failure, as `_QUOTED_URL` leaves it (git says the
#: same of an unreadable local file). The rest of the line is curl's or the TLS
#: library's text, which differs per platform, so it is not matched by wording.
_ACCESS_ERROR = "unable to access <url>"

#: What a second attempt cannot fix: 4xx except 429, from the server or from a
#: proxy ("CONNECT tunnel failed, response 407"), and certificates.
_PERMANENT_ERROR = re.compile(r"(?:returned error:|response) 4(?!29)|certificate")

#: A connection that broke off outside that prefix, lower case.
_TRANSPORT_ERRORS = (
    "timed out",
    "could not resolve host",
    "connection refused",
    "connection reset",
    "early eof",
    "rpc failed",
    "bytes missing",
    "the remote end hung up",
    "unexpected disconnect",
)

#: `Runner.run` joins the lines it keeps with this.
_LINE_SEPARATOR = " | "

#: Lines read to find the cause: the failing module's error can sit far above
#: the end, because west goes on with the modules after it.
_SCAN_LINES = 100_000

#: Lines kept for the message -- `Runner.run`'s own default.
_REPORT_LINES = 4


def _is_download_failure(line: str) -> bool:
    # git's checkout notice quotes a commit subject, which can say anything.
    if line.startswith("head is now at "):
        return False
    line = _QUOTED_URL.sub("<url>", line)
    if _PERMANENT_ERROR.search(line):
        return False
    return _ACCESS_ERROR in line or any(error in line for error in _TRANSPORT_ERRORS)


def worth_retrying(detail: str) -> bool:
    """Whether a failed `west update` may succeed if run again.

    `""` means text mode: the output went straight to the terminal, so the cause
    is unknown, and a needless retry costs less than a failed bootstrap.

    tan's own INSTALL_TIMEOUT_S ("did not finish within") matches nothing here:
    another hour would not help.
    """
    if not detail.strip():
        return True
    return any(_is_download_failure(line) for line in detail.lower().split(_LINE_SEPARATOR))


def run_west_update(
    run: Callable[[int], str | None], say: Callable[[str], object]
) -> str | None:
    """`run(tail_lines)` until it succeeds, fails for good, or the attempts are
    used up. Returns what `Runner.run` does: `None` on success, else the detail."""
    for attempt in range(1, WEST_UPDATE_ATTEMPTS + 1):
        detail = run(_SCAN_LINES)
        if detail is None:
            return None
        if attempt == WEST_UPDATE_ATTEMPTS or not worth_retrying(detail):
            break
        wait = WEST_UPDATE_BACKOFF_S * attempt
        say(
            f"'west update' failed; trying again in {wait} s "
            f"(attempt {attempt + 1} of {WEST_UPDATE_ATTEMPTS})"
        )
        time.sleep(wait)
    detail = _LINE_SEPARATOR.join(detail.split(_LINE_SEPARATOR)[-_REPORT_LINES:])
    # JSON mode prints no progress, so the message is the only place that says it.
    return f"{detail} (after {attempt} attempts)" if detail and attempt > 1 else detail
