# SPDX-License-Identifier: Apache-2.0
"""JLinkExe transcripts from the 2026-12-21 E1M-AEN803 M55-HE bench (tan-cli#1639),
sanitised: no host names, no local paths, a generic J-Link serial.

`PRE_TARGET_CRASH` is the DPIDR preflight that segfaulted (rc 139) inside
`libjlinkarm.so` while JLinkExe V9.74 opened the emulator: right after `S/N:`, before
`License(s)` and before `si SWD` was echoed. `CONNECTED_BANNER` is the start of a clean
session from the same run, up to the SW-DP ID it read."""

PRE_TARGET_CRASH = """\
SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)
DLL version V9.74, compiled Sep  2 2026 12:34:24


J-Link Command File read successfully.
Processing script file...
J-Link>exec DisableAutoUpdateFW
J-Link>SelectEmuBySN 000600000000
Connecting to J-Link ...O.K.
Firmware: J-Link V13 compiled Aug 26 2026 13:07:02
Hardware version: V13.00
J-Link uptime (since boot): 9d 18h 12m 09s
S/N: 600000000
"""

PRE_TARGET_CRASH_STDERR = """\
jlink-run: selecting emulator by serial 000600000000 (unambiguous under the mask)
--: line 135: 1237027 Segmentation fault         (core dumped) "$JLINK_BIN" $JLINK_SEL "$@"
jlink-run: JLinkExe crashed (rc=139) on attempt 1/3 -- this invocation carries a write \
operation, refusing to retry a write, surfacing rc=139
"""

CONNECTED_BANNER = """\
SEGGER J-Link Commander V9.74 (Compiled Sep  2 2026 12:35:07)
DLL version V9.74, compiled Sep  2 2026 12:34:24

J-Link Command File read successfully.
Processing script file...
J-Link>exec DisableAutoUpdateFW
J-Link>SelectEmuBySN 000600000000
Connecting to J-Link ...O.K.
Firmware: J-Link V13 compiled Aug 26 2026 13:07:02
Hardware version: V13.00
J-Link uptime (since boot): 9d 18h 12m 16s
S/N: 600000000
License(s): RDI,FlashBP,FlashDL,JFlash,GDB
USB speed mode: High speed (480 MBit/s)
VTref=1.780V
J-Link>si SWD
Selecting SWD as current target interface.
J-Link>speed 4000
Selecting 4000 kHz as target interface speed
J-Link>device Cortex-M55
J-Link>connect
Device "CORTEX-M55" selected.


Connecting to target via SWD
Found SW-DP with ID 0x4C013477
DPIDR: 0x4C013477
"""

#: The same session crashing after `si SWD` was echoed: target access had begun.
POST_TARGET_CRASH = CONNECTED_BANNER.split("J-Link>speed")[0]
