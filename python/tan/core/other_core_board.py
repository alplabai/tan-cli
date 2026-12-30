# SPDX-License-Identifier: Apache-2.0
"""What tan takes from the board tests about the other M55 (tan-cli#1825). Pure.

Everything here waits for a measurement, or was measured only in part. A new recording changes this file and
the recorded outputs of the tests, and no other code. READ was measured with J-Link V10.16 on an E1M-AEN803:
1.32 s, no reset. HOLD, RELEASE and V9.74 were not."""
from __future__ import annotations

from enum import StrEnum

# ── M0: the sessions ────────────────────────────────────────────────────────

# `jlink_session.most` allows 3 for `NO_STATE` and `NO_HALT`. More `LOOKS` or `HOLDS` need more there; a test
# compares them.
#: The READs that must agree before "nothing answers" counts: one failed access looks the same.
LOOKS = 3
#: The last line of HOLD before its second look. A restart that was asked for before the halt came up to
#: 686 ms later (`tan.core.watchdog.WAIT_LINE`).
HOLD_WAIT_MS = 1000
#: The time limit of one session, that of a chip ID check. tan stops J-Link after it.
LIMIT_S = 75.0
#: How often tan sends HOLD in all when the core does not halt, and when it was reset meanwhile.
HOLDS, HOLDS_AFTER_RESET = 3, 2


class Port(StrEnum):
    """What the READs before the first HOLD found, when it is not the core."""

    #: nothing answers at the port
    SILENT = "no-answer"
    #: something answers, but it is not this core
    ANOTHER = "another-answer"
    #: the port answers, but gives no data of the core
    NO_DATA = "no-data"
    #: none of them, or not three times the same
    UNCLEAR = "not-proven"


#: Where the write goes on without the hold, as before tan-cli#1825. Every other answer refuses it.
#: Open: `NO_DATA`. When an M55 without power answers like this (M0, state H), a board that uses only the
#: M55-HE could never be written. Then it belongs in here.
GOES_ON = frozenset({Port.SILENT, Port.ANOTHER})

# ── M3: the end of a good write ─────────────────────────────────────────────

#: J-Link's pin reset (`RSetType 2`, `r`) starts a core that DHCSR holds.
PIN_RESET_FREES = True
