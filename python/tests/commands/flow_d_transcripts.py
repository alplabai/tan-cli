# SPDX-License-Identifier: Apache-2.0
"""What J-Link prints for the part of a Flow D write session that comes before the first
`loadbin` (tan-cli#1712). The line shapes are those of the bench recordings
`tests/fixtures/jlink_halt_m55_he_v974.txt` and `jlink_ram_load_m55_he_v1016.txt`."""

_HALT = "J-Link>exec SetSkipProgOnCRCMatch = 0\nOK (returned: 0)\nJ-Link>h\n"
#: The core halted: DHCSR has S_HALT (bit 17) set.
HALTED = (
    _HALT + "PC = 00005EC8, CycleCnt = 59013762\n"
    "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 00130003\n"
)
#: The core kept running: the failure line of the bench and a DHCSR without S_HALT.
NOT_HALTED = (
    _HALT + "WARNING: CPU could not be halted\n"
    "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = 00110003\n"
)
#: The session ended at the failed `h`: no later command was echoed.
STOPPED_AT_HALT = _HALT + "WARNING: CPU could not be halted\n\nScript processing completed.\n"
LOADED = (
    "J-Link>loadbin atoc.bin 0x8057F5B0, noreset\n"
    "'loadbin': Skipping reset & halt of MCU before download.\n"
    "Downloading file [atoc.bin]...\nO.K.\n"
)
DONE = "J-Link>exit\n\nScript processing completed.\n"
