# SPDX-License-Identifier: Apache-2.0
"""What J-Link prints in a Flow D write session (tan-cli#1712). The line shapes are those of
the bench recordings `tests/fixtures/jlink_halt_*.txt` and `jlink_ram_load_m55_he_v1016.txt`."""

_HALT = "J-Link>exec SetSkipProgOnCRCMatch = 0\nOK (returned: 0)\nJ-Link>h\n"
_READ = "J-Link>mem32 0xE000EDF0, 0x1\nE000EDF0 = "
_FAILED = (
    "\n**************************\nWARNING: CPU could not be halted\n"
    "**************************\n\n"
)
#: The core halted.
HALTED = _HALT + "PC = 00005EC8, CycleCnt = 59013762\n" + _READ + "00130003 \n"
#: The core kept running and J-Link went on, as V9.74 does.
NOT_HALTED = _HALT + _FAILED + _READ + "00110003 \n"
#: The session ended at the failed `h`, as V10.16 does under `-ExitOnError 1`.
STOPPED_AT_HALT = (
    _HALT + _FAILED + "ERROR: Failed to halt core(s): 'Connect' was not previously called on "
    "specified core(s)\n\nScript processing completed.\n"
)
LOADED = (
    "J-Link>loadbin atoc.bin 0x8057F5B0, noreset\n"
    "'loadbin': Skipping reset & halt of MCU before download.\n"
    "Downloading file [atoc.bin]...\nO.K.\n"
    "J-Link>verifybin atoc.bin 0x8057F5B0\nVerify successful.\n"
)
RESET = "J-Link>RSetType 2\nReset type PIN\nJ-Link>r\nReset delay: 0 ms\nReset type: PIN\nJ-Link>g\n"
DONE = "J-Link>exit\n\nScript processing completed.\n"


def starts(text: str, *ids: tuple[str, ...]) -> str:
    """`text` once for each start of J-Link by a wrapper. Each start prints its `ids` where J-Link
    does: as the answer to `connect`, which some of the short texts here leave out."""
    out = []
    for shown in ids:
        body = text if "J-Link Commander" in text else f"SEGGER J-Link Commander V10.16\n{text}"
        after = "J-Link>connect\n" if "J-Link>connect\n" in body else "V10.16\n"
        lines = "".join(f"Found SW-DP with ID {i}\nDPIDR: {i}\n" for i in shown)
        out.append(body.replace(after, after + lines, 1))
    return "".join(out)


def whole(text: str) -> str:
    """`text` with J-Link's end of a session, unless it has one."""
    return text if text.endswith("Script processing completed.\n") else text + DONE


def is_halt_check(script: str) -> bool:
    """The short session tan runs before a write: it halts the core and writes nothing."""
    return (
        "\nh\nmem32 0xE000EDF0, 0x1\n" in script and "loadbin" not in script
        and not is_halted_read(script))


def is_halted_read(script: str) -> bool:
    """The second read of the board, with the core halted; the core runs on after it."""
    return "savebin" in script and "loadbin" not in script and "\nh\n" in script and "\ng\n" in script


def is_board_read(script: str) -> bool:
    """A session that only reads the board: after a write, or after a failed one."""
    return "savebin" in script and "loadbin" not in script and not is_halt_check(script)
