# SPDX-License-Identifier: Apache-2.0
"""What tan takes from the board tests about the other M55 (tan-cli#1825). Pure.

Everything here waits for a measurement, or was measured only in part. A new recording changes this file and
the recorded outputs of the tests, and no other code.

Measured with J-Link V10.16 on the M55-HP of an E1M-AEN803: READ (273 sessions, 1.40 s on average), HOLD (121,
2.39 s) and RELEASE (118, 1.33 s), all with the expected verdict and without a reset. Not measured: a port that
does not answer, V9.74, the M55-HE through this path, and a held core across a reset or a real write."""
from __future__ import annotations

from enum import StrEnum

from tan.core import dhcsr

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
    #: something answers, but by its IDR or CPUID it is no M55
    ANOTHER = "another-answer"
    #: an M55 answers, but its DTCM does not have the size of this core
    OTHER_SIZE = "another-dtcm-size"
    #: the port answers, but gives no data of the core
    NO_DATA = "no-data"
    #: none of them, or not three times the same
    UNCLEAR = "not-proven"


#: Where the write goes on without the hold, as before tan-cli#1825. Every other answer refuses it.
#: `NO_DATA` is not in here, and that is decided only after the measurement (M0, state H: the board started
#: without a program for the M55-HP). Nobody knows yet how a core that never started answers. If it is
#: `NO_DATA`, a board that uses only the M55-HE could never be written, and `NO_DATA` belongs in here. If it
#: is not, `NO_DATA` can also be a core that runs and gives no answer, so until then tan refuses the write.
GOES_ON = frozenset({Port.SILENT, Port.ANOTHER})

# ── M3: the end of a good write ─────────────────────────────────────────────

# Nobody has measured yet whether J-Link's pin reset (`RSetType 2`, `r`) starts a core that DHCSR holds, so no
# code depends on it: tan reads the port once after the reset (`other_core_plan.at_end`). M3 also has to show
# that this READ does not come before the core answers again.

#: Bit 25 of DHCSR, S_RESET_ST: the core was reset since DHCSR was read the last time. Only with this mark does
#: tan believe that the reset after the write reached the core, and only then may it release it or say that it
#: runs. MEASURE IN M3, BEFORE THE MERGE: J-Link's write and reset session, or the compare after it, may read
#: DHCSR of this core too and so clear the mark. Then every good write would end with a warning.
RESET_MARK = dhcsr.S_RESET_ST
