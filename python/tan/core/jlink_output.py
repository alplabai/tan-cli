# SPDX-License-Identifier: Apache-2.0
"""Reads J-Link Commander's text (tan-cli#1693). Pure. It is not the only module that does; the
others are named below.

`read` turns a transcript into `JlinkFacts`, so that its callers match no J-Link text
themselves. SEGGER rewords and adds lines between versions, so three rules hold:

* A line tan does not know is ignored. From V9.88 on, J-Link prints a result line after
  every `exec`; such lines are dropped (`_EXEC_RESULT`) and never read as an error, except
  the one of `exec DisableAutoUpdateFW`, which protects the probe (`firmware_block_error`,
  `firmware_block_doubt`).
* A fact is set only by the line that proves it. A line that is missing, cut or reworded
  leaves the fact unset ("not proven"), which is never a success.
* Values (IDs, addresses, memory words, volts) are preferred to wording.

`tests/core/test_jlink_output.py` checks the same facts against recorded transcripts of
every version there is one for.

These read J-Link's text themselves: `jlink_crash` (where it crashed), `jlink_ending` (whether it
ended), `jlink_probe` (the list of the probes), `probe_regs`, `dp_id`, `dhcsr`,
`flow_d_halt`, `flow_d_sectors`, `flow_d_report`, `flow_d_running`, `flow_d_uptime` and `watchdog`
(a write to the flash memory), `ap_access` (a debug port without `connect`),
`ram_run`, `ram_load_check`, `ram_start`, `ram_watch` and `ram_cache` (`tan flash --ram`), and
`tan.commands.flash_watchdog`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from tan.core.dp_id import _dp_id_value
from tan.core.jlink_crash import count_starts, each_start, from_last_start
from tan.core.jlink_ending import starts, without_starts
from tan.core.jlink_probe import HANDSHAKE_PREFIX

PROMPT = "J-Link>"
#: `OK (returned: 0)` or its failing form, below the `exec` it belongs to.
_EXEC_RESULT = re.compile(
    r"^(J-Link>exec [^\n]*\n)\s*[A-Za-z ]+\(returned:? *-?\d+\)[ \t]*(?:\r?\n|\Z)", re.M | re.I)
#: Everything between `exec DisableAutoUpdateFW` and the next command, the probe's opening or
#: the end of the script. J-Link prints the answer to a command before it echoes the next one.
_FW_BLOCK_ANSWER = re.compile(
    r"^J-Link>exec DisableAutoUpdateFW[ \t]*\r?\n"
    r"(.*?)(?=^J-Link>|^Connecting |^Script processing completed|\Z)",
    re.M | re.I | re.S)
#: The only answers that count as a refusal. Recorded for a rejected `exec` (V9.74, V10.16, exit
#: code 0): `ERROR: Command not found.` right below its echo; for an accepted one no line (V9.74)
#: or `OK (returned: 0)` (V10.16; some settings give 1, see `exec_error`). The other forms are
#: precautions, not recorded. For `exec DisableAutoUpdateFW` another number is reported as a doubt
#: (`_DOUBTFUL`), and any other line without a number is ignored.
_REFUSED = re.compile(
    r"^[ \t]*(ERROR:.*|FAILED\b.*|Unknown command\b.*|.*\(returned:? *-0*[1-9]\d*\).*)$", re.M)
#: tan does not know what such an answer means (`OK (returned: 1)`), so it warns and goes on.
_DOUBTFUL = re.compile(r"^[ \t]*(.*\(returned:? *-?0*[1-9]\d*\).*)$", re.M | re.I)
_COMPLETED = re.compile(r"Script processing completed", re.I)

# -- the program and the probe --
#: Commander's first two lines: `SEGGER J-Link Commander V9.50 (Compiled ...)` and
#: `DLL version V9.50, compiled ...`.
_VERSION = re.compile(r"(?:J-Link Commander|DLL version)\s+V(\d+)\.(\d+)([a-z]?)", re.I)
#: Also one whose version tan cannot read.
_DLL_LINE = re.compile(r"\bDLL version\b.*", re.I)
_FIRMWARE = re.compile(r"^Firmware:\s*(\S.*?)\s*$", re.M)
_LISTED_PROBE = re.compile(r"^J-Link\[\d+\]:", re.M)
_SERIAL = re.compile(r"^S/N:\s*(\d+)\s*$", re.M)
_OPENED = re.compile(r"^Connecting to J-Link\b.*O\.K\.", re.M)
_VTREF = re.compile(r"\bVTref\s*=\s*(\d+(?:\.\d+)?)\s*V\b")
#: Without `SelectEmuBySN` every healthy session prints `J-Link connection not established yet
#: but required for command.`, so that line is no failure.
_PROBE_GONE = re.compile(
    r"Cannot connect to the probe/programmer|"
    r"No emulators? connected|J-Link connection not established(?! yet)|"
    r"(?:emulator|J-Link)(?: connection)? (?:was )?lost", re.I)
#: One failed try to open the probe. J-Link may try again, so it means nothing once the probe
#: was opened and the script ran to its end.
_NOT_OPENED = re.compile(
    r"Cannot connect to J-Link\b|Could not open J-Link|"
    r"^Connecting to J-Link\b.*FAILED[ \t]*$", re.I | re.M)  # recorded for a wrong serial
#: J-Link's own list has no probe at all.
_NO_EMULATOR = re.compile(r"No emulators? connected", re.I)
#: Recorded while another program (OpenOCD) held the probe's USB interface; exit code 0. Two
#: J-Link programs of one user share the probe, and nothing in the output shows it.
_PROBE_BUSY = re.compile(
    r"^Connecting to J-Link\b.*FAILED: Cannot connect to the probe/programmer", re.M)

# -- the target --
#: A message at the start of its line: the words inside a path or a command do not count.
_NO_CONNECT = re.compile(
    r"^\W*(?:Error(?: occurred)?\W+)?((?:Cannot|Could not) connect to (?:the )?(?:target|core|CPU)\b|"
    r"Failed to power up DAP)", re.M | re.I)
_NO_CORE = re.compile(r"Could not find core|Connecting to target failed")
_SAVED = re.compile(
    r"^Reading (\d+) bytes from addr 0x([0-9A-Fa-f]+) into file\.\.\.O\.K\.[ \t]*\r?$", re.M)
_NO_MEMORY = re.compile(r"(?:Could not|Cannot) read memory")
_FAILED = re.compile(r"FAILED|Could not open(?! J-Link)")
#: Any error that J-Link can have reported (`last_read_failed`).
_ERROR_WORDS = re.compile(r"ERROR|FAILED|Failed to|Could not|Cannot")
#: J-Link's fallbacks that reset the target without tan asking (tan-cli#1606, #1610).
#: Matched case-insensitively: V9.74 words the first one `Trying connect under reset`
#: and `Executing connect under reset`.
CONNECT_UNDER_RESET = "connect under reset"
RESET_PIN_FALLBACK = "using fallback: reset pin"
#: V9.74's lines for an actual reset-pin pulse. `(Debug logic also reset by reset pin?)` is
#: only a remark about one and must not be counted.
_RESET_PIN_PULSES = ("via reset pin", "toggling reset pin")
#: A reset that tan sends itself (`flow_d_reset.RESET_TAIL`): in its script, J-Link's echo of it, and
#: J-Link's own lines about it, for an output that lost the echo.
_SENDS_RESET = re.compile(r"^(?:RSetType\b|r[ \t]*$)", re.M | re.I)
_RESET_ECHO = re.compile(rf"^{PROMPT}(?:RSetType\b|r[ \t]*\r?$)", re.M | re.I)
_RESET_LINE = re.compile(r"^Reset(?: type)?:", re.M | re.I)
_DP_READ = re.compile(r"Read\s+DP\s+register\s+0\s*=\s*(0x[0-9A-Fa-f]{1,8})\b", re.IGNORECASE)
#: Recorded with V10.16 on a probe without a board: `Read DP register 0 = ERROR`.
_DP_READ_FAILED = re.compile(
    r"Read\s+DP\s+register\s+0\s*=\s*(?:ERROR|0x0{1,8}|0xF{8})\b", re.IGNORECASE)
#: Every line that names an SW-DP ID: the answer to `SWDReadDP 0` and the `connect` banner.
_DP_IDS = re.compile(
    r"(?:Read DP register 0 =|SW-DP with ID|DPIDR:) *(0x[0-9A-Fa-f]{1,8})\b", re.IGNORECASE)
#: What a floating or unpowered SWDIO line reads back as: no SW-DP answered.
_NO_DP = (0x00000000, 0xFFFFFFFF)

_AP_ADDR = re.compile(r"AP\[(\d+)\]\s*\(APAddr\s+(0x[0-9A-Fa-f]+)\)")
_AP_CORE_FOUND = re.compile(r"AP\[(\d+)\]:\s*Core found")
#: A user-specified AP map (`ram_run.ap_pin_lines`, tan-cli#1566) makes J-Link skip its AP
#: scan, so no `AP[n] (APAddr ...)` line appears; the address comes from the echoed command.
_AP_PINNED = re.compile(r"CORESIGHT_AddAP\s*=\s*Index=(\d+)\b[^\n]*?\bAddr=(0x[0-9A-Fa-f]+)")
#: J-Link's banner line proving it accepted the pinned map; without it the echoed
#: `CORESIGHT_AddAP` is only what tan SENT, not what J-Link used.
_AP_MAP_ACCEPTED = re.compile(r"AP map detection skipped|User specified AP map")
_CPUID = re.compile(r"CPUID register:\s*(0x[0-9A-Fa-f]+)")
_FOUND = re.compile(r"^Found Cortex-M\S*.*$", re.MULTILINE)
_MEM32_LINE = re.compile(r"^([0-9A-Fa-f]{8}) = ((?:[0-9A-Fa-f]{8}(?:\s+|$))+)$")

#: What J-Link prints when the halt did not land (looked for only in the `halt` command's
#: own output, `halt_output`).
HALT_FAILURES = ("CPU could not be halted", "Failed to halt CPU", "Failed to halt core",
                 "CPU is not halted")
#: `NAME = value` pairs of the register dump; `value` ends at a space, comma or colon.
_PAIR = re.compile(r"\b([A-Za-z][A-Za-z0-9_]*(?:\([A-Za-z0-9]+\))?)\s*=\s*([^\s,:]+)")
_HEX = re.compile(r"[0-9A-Fa-f]{1,8}")
_FP_REG = re.compile(r"FPS\d+")
#: J-Link's spellings of PC/LR/SP, mapped to one name each. Every other name in the dump
#: is kept as printed (upper-cased): none is dropped.
_ALIASES = {
    "R15": "PC", "R15(PC)": "PC", "PC(R15)": "PC",
    "R14": "LR", "R14(LR)": "LR", "LR(R14)": "LR",
    "R13": "SP", "SP(R13)": "SP", "R13(SP)": "SP",
}


def attached_core(transcript: str) -> dict | None:
    """Which core J-Link attached to, from its own `connect` banner: the AP that reports
    `AP[n]: Core found` (with its `APAddr`), the `CPUID register` and the `Found
    Cortex-M55 ...` line. The `APAddr` of the Core-found AP is what tells HE from HP --
    the `Found Cortex-M55 r1p0` line alone is identical for both. `None` when the
    transcript names no Core-found AP. More than one distinct Core-found AP is
    reported as `multiple`."""
    addrs = {int(m.group(1)): m.group(2) for m in _AP_ADDR.finditer(transcript)}
    pinned: set[int] = set()
    if _AP_MAP_ACCEPTED.search(transcript):
        for m in _AP_PINNED.finditer(transcript):
            if int(m.group(1)) not in addrs:
                addrs[int(m.group(1))] = m.group(2)
                pinned.add(int(m.group(1)))
    found = [int(m.group(1)) for m in _AP_CORE_FOUND.finditer(transcript)]
    cpuid = _CPUID.search(transcript)
    line = _FOUND.search(transcript)
    if not found and not cpuid and not line:
        return None
    ports = sorted(set(found))
    out: dict = {
        "coreFoundAp": ports[0] if len(ports) == 1 else (ports or None),
        "apAddr": addrs.get(ports[0]) if len(ports) == 1 else None,
        "cpuid": cpuid.group(1) if cpuid else None,
        "found": line.group(0).strip() if line else None,
    }
    if len(ports) > 1:
        out["multiple"] = [addrs.get(p) for p in ports]
    elif out["apAddr"] is not None:
        # `pinned`: the address is the one tan wrote, and J-Link said that it used it.
        out["apAddrSource"] = "pinned" if ports[0] in pinned else "scanned"
    return out


def mem32_reads(transcript: str) -> list[tuple[int, tuple[int, ...]]]:
    """Every `ADDR = WWWWWWWW ...` line, in order. Strict: a line of another shape is
    ignored, never guessed at."""
    out = []
    for raw in transcript.splitlines():
        match = _MEM32_LINE.match(raw.strip())
        if match:
            out.append((int(match.group(1), 16), tuple(int(t, 16) for t in match.group(2).split())))
    return out


def memory_words(transcript: str) -> dict[int, int]:
    """Address -> word over every `mem32` line; the first read of an address counts."""
    words: dict[int, int] = {}
    for base, values in mem32_reads(transcript):
        for i, value in enumerate(values):
            words.setdefault(base + 4 * i, value)
    return words


def parse_mem32(transcript: str, address: int, count: int = 4) -> tuple[int, ...] | None:
    """The `count` 32-bit words J-Link dumped at `address`, or `None` when the dump is
    missing, short, or not contiguous from `address` (an unreadable window prints
    `Could not read memory.` and no dump line)."""
    words = memory_words(transcript)
    wanted = [address + 4 * i for i in range(count)]
    if not all(a in words for a in wanted):
        return None
    return tuple(words[a] for a in wanted)


#: Arm v8-M System Control Block (CMSIS-Core `SCB_BASE` 0xE000ED00): ICSR, then CFSR and HFSR.
_ICSR, _CFSR = 0xE000ED04, 0xE000ED28
_NO_ANSWER = 0xFFFFFFFF  # what a bus without an answer can read as; ICSR has reserved zero bits


@dataclass(frozen=True)
class CoreState:
    """ICSR as read twice in the console session, and the fault status registers."""

    icsr: tuple[int, int]
    cfsr: int | None
    hfsr: int | None


def core_state(transcript: str) -> CoreState | None:
    """The answers to `ram_run.FAULT_LINES`, or `None` when one of the two ICSR reads is missing."""
    reads = mem32_reads(transcript)
    icsr = [values[0] for base, values in reads if base == _ICSR][-2:]
    if len(icsr) < 2 or _NO_ANSWER in icsr:
        return None
    status = [values for base, values in reads if base == _CFSR and len(values) == 2]
    cfsr, hfsr = status[-1] if status else (None, None)
    return CoreState((icsr[0], icsr[1]), cfsr, hfsr)


def parse_dp_read(transcript: str) -> str | None:
    """The SW-DP ID as J-Link printed it, or `None` when it read nothing or only
    `0x00000000` / `0xFFFFFFFF` (no SW-DP answered). The `SWDReadDP 0` answer leads; a
    `... with ID 0x...` / `DPIDR: 0x...` line of the connect banner is the fallback."""
    match = _DP_READ.search(transcript)
    value = match.group(1) if match else _dp_id_value(transcript)
    if value is None or int(value, 16) in _NO_DP:
        return None
    return value


def attach_reset_marker(transcript: str) -> str | None:
    """J-Link's own line saying it fell back to connect-under-reset, or `None`."""
    for line in transcript.splitlines():
        if CONNECT_UNDER_RESET in line.lower():
            return line.strip()
    return None


def reset_fallbacks(transcript: str) -> dict[str, int]:
    """How many times J-Link reports each reset fallback. One announced pin fallback can pulse
    the pin more than once, so the pulses count when there are more of them."""
    lines = transcript.lower().splitlines()
    pulses = sum(any(m in ln for m in _RESET_PIN_PULSES) for ln in lines)
    return {
        "resetPin": max(pulses, sum(RESET_PIN_FALLBACK in ln for ln in lines)),
        "connectUnderReset": sum(CONNECT_UNDER_RESET in ln for ln in lines),
    }


def resets_on_its_own(transcript: str, script: str) -> dict[str, int]:
    """`reset_fallbacks` of a session that ran `script`, without J-Link's lines after a reset that tan sent
    in it: after the pin reset of every good Flow D write, J-Link prints `connect under reset`, too."""
    if _SENDS_RESET.search(script):
        transcript = "\n".join(map(_before_own_reset, each_start(transcript)))
    return reset_fallbacks(transcript)


def _before_own_reset(one_start: str) -> str:
    found = _RESET_ECHO.search(one_start) or _RESET_LINE.search(one_start)
    return one_start[:found.start()] if found else one_start


@dataclass(frozen=True)
class JlinkFacts:
    """What one session's output proves. An unset fact is "not proven", never "no"."""

    text: str
    #: `(major, minor, letter)` of the J-Link software
    version: tuple[int, int, str] | None
    firmware: str | None
    #: of every probe that was opened, in order
    serials: tuple[str, ...]
    #: how often J-Link started: a wrapper may repeat it, and all output is in one text
    starts: int
    #: J-Link's answer when it refused `exec DisableAutoUpdateFW`
    firmware_block_error: str | None
    #: J-Link's answer to it when that is neither a known success nor a known refusal
    firmware_block_doubt: str | None
    #: the probe answered over USB
    probe_opened: bool
    #: the target's reference voltage
    volts: float | None
    #: the SW-DP ID as printed; `None` also for "no SW-DP answered"
    dpidr: str | None
    #: the attached core and its access port, `attached_core`'s dict
    attached: dict[str, Any] | None
    #: J-Link ran the script to its end
    completed: bool
    #: J-Link's line for a connect-under-reset fallback, which resets the board (recorded, also
    #: with `InhibitConnectRetries = 1`)
    reset_fallback: str | None
    #: J-Link's words for a probe it could not open or that it lost
    probe_refusal: str | None
    probe_busy: bool
    #: J-Link's words for a refused connect
    connect_error: str | None
    core_error: bool
    memory_error: bool
    #: another failure word, outside the `exec` result lines
    failed: bool

    @property
    def serial(self) -> str | None:
        return self.serials[0] if self.serials else None

    @property
    def probe_error(self) -> bool:
        """The probe could not be opened; never when the session shows that it was."""
        return self.probe_refusal is not None and not self.probe_opened

    @property
    def no_emulator(self) -> bool:
        return _NO_EMULATOR.search(self.text) is not None

    @property
    def dp_ids(self) -> list[str]:
        """Every SW-DP ID in the output. A wrapper can start J-Link more than once, and each
        start can meet another board."""
        return [i for i in _DP_IDS.findall(self.text) if int(i, 16) not in _NO_DP]

    @property
    def dp_read_failed(self) -> bool:
        """J-Link shows that the chip did not answer, unlike "tan found no ID in the output"."""
        return self.dpidr is None and (self.core_error or self.connect_error is not None
                                       or _DP_READ_FAILED.search(self.text) is not None)

    @property
    def foreign_line(self) -> str | None:
        """The first line of an output in which nothing shows that J-Link started: a wrapper's,
        or the system's. `None` when J-Link did start or nothing was printed. The count of a wrapper
        is no such line: it names nothing."""
        if (self.version is not None or self.probe_opened or self.completed or self.probe_refusal
                or commands(self.text) or _LISTED_PROBE.search(self.text)):
            return None
        lines = (ln.strip() for ln in without_starts(self.text).splitlines())
        return next((ln for ln in lines if ln and not ln.startswith(HANDSHAKE_PREFIX)), None)

    @cached_property
    def memory(self) -> dict[int, int]:
        return memory_words(self.text)

    def words(self, address: int, count: int) -> tuple[int, ...] | None:
        return parse_mem32(self.text, address, count)

    @property
    def reached_target(self) -> bool:
        """The target interface was in use: `si` was echoed, or a core answered."""
        return self.attached is not None or bool(self.memory) or any(
            c.lower().startswith("si ") for c in commands(self.text))


def printed_version(text: str) -> tuple[int, int, str] | None:
    """The J-Link version that Commander prints when it starts: `(9, 50, "")` for V9.50. Every
    command and `tan doctor` read it here; `jlink_version` only sorts install folders."""
    found = _VERSION.search(text)
    return (int(found[1]), int(found[2]), found[3].lower()) if found else None


def loader_version(text: str) -> tuple[int, int, str] | None:
    """The version for `cannot_write`. The flash loaders are in the DLL, which can be another version
    than Commander, so its line counts. Commander's counts only when J-Link prints none for the DLL."""
    dll = _DLL_LINE.search(text)
    return printed_version(dll[0] if dll else text)


def _firmware_block_line(text: str, pattern: re.Pattern[str]) -> str | None:
    """The first line that J-Link answered to `exec DisableAutoUpdateFW` and `pattern` matches."""
    for answer in _FW_BLOCK_ANSWER.findall(text):
        found = pattern.search(answer)
        if found:
            return found[1].strip()
    return None


def read(text: str) -> JlinkFacts:
    block_error = _firmware_block_line(text, _REFUSED)
    block_doubt = None if block_error else _firmware_block_line(text, _DOUBTFUL)
    text = _EXEC_RESULT.sub(r"\1", text)
    firmware = _FIRMWARE.search(text)
    serials, volts = tuple(_SERIAL.findall(text)), _VTREF.findall(text)
    refused = _NO_CONNECT.search(text)
    opened = bool(serials or volts or _OPENED.search(text))
    completed = _COMPLETED.search(text) is not None
    gone = _PROBE_GONE.search(text)
    if gone is None and not (opened and completed):
        gone = _NOT_OPENED.search(text)
    return JlinkFacts(
        text=text,
        version=printed_version(text),
        firmware=firmware[1] if firmware else None,
        serials=serials,
        starts=count_starts(text),
        firmware_block_error=block_error,
        firmware_block_doubt=block_doubt,
        probe_opened=opened,
        volts=float(volts[-1]) if volts else None,
        dpidr=parse_dp_read(text),
        attached=attached_core(text),
        completed=completed,
        reset_fallback=attach_reset_marker(text),
        probe_refusal=gone[0] if gone else None,
        probe_busy=not opened and _PROBE_BUSY.search(text) is not None,
        connect_error=refused[1] if refused else None,
        core_error=_NO_CORE.search(text) is not None,
        memory_error=_NO_MEMORY.search(text) is not None,
        failed=_FAILED.search(text) is not None,
    )


def no_id_from(stdout: str, stderr: str) -> str | None:
    """Why the output has no SW-DP ID: `"target"` (the board did not answer), `"probe"`, or
    `None` when the output does not say. The target wins: its remedy is power and cable, and
    advice to wait would never fix an unplugged cable (tan-cli#312). Of stdout only the last
    start of J-Link counts, as in `seen_chip`."""
    text = f"{from_last_start(stdout)}\n{stderr}"
    facts = read(text)
    if facts.dp_read_failed or _DP_IDS.search(text) is not None:  # an ID in `_NO_DP`
        return "target"
    return "probe" if facts.probe_refusal else None


def same_id(one: str, other: str) -> bool:
    """Compared as numbers: `0x0BE12477` and `0xBE12477` are the same."""
    return int(one, 16) == int(other, 16)


def seen_chip(stdout: str, stderr: str, known: str | None) -> str | None:
    """The chip ID of an output for the comparison with `known`. A wrapper can start J-Link more
    than once, and each start can meet another board (tan-cli#1761). So any other ID in the output
    counts first, then the ID of the last start. `None`: the last start read none.
    Only lines of an SW-DP count; every healthy `connect` in our recordings (V9.74, V10.16) has
    one, behind its echo. A wrapper's own lines on stderr can name J-Link too, so the last start
    is looked for on stderr only when stdout has nothing of J-Link's."""
    ids = _DP_IDS.findall(f"{stdout}\n{stderr}")
    for found in ids:
        if known and int(found, 16) not in _NO_DP and not same_id(found, known):
            return found
    own = PROMPT in stdout or _VERSION.search(stdout) or _DP_IDS.search(stdout)
    last = from_last_start(stdout if own else stderr).rpartition(f"{PROMPT}connect")[2]
    first = _DP_IDS.search(last)
    return first[1] if first and int(first[1], 16) not in _NO_DP else None


def session_problem(facts: JlinkFacts) -> str | None:
    """Why a session that exited 0 still did not do its work, or `None`."""
    refusal = facts.probe_refusal or facts.connect_error
    if refusal:
        return f"J-Link reported `{refusal}`"
    if facts.core_error and facts.attached is None:  # connect under reset may have found it
        return "J-Link found no core"
    if not facts.completed:
        return ("the J-Link transcript has no 'Script processing completed.' line -- the "
                "process crashed, was killed or was truncated before finishing")
    return None


# ── one command's answer ────────────────────────────────────────────────────


def commands(transcript: str) -> list[str]:
    """The script lines J-Link echoed, in order."""
    return [ln[len(PROMPT):].strip() for ln in transcript.splitlines() if ln.startswith(PROMPT)]


def all_answers(transcript: str) -> list[tuple[str, list[str]]]:
    """Every command that J-Link echoed, with the lines behind it, without the empty ones."""
    out: list[tuple[str, list[str]]] = []
    for line in map(str.strip, transcript.splitlines()):
        if line.startswith(PROMPT):
            out.append((line[len(PROMPT):].strip(), []))
        elif out and line:
            out[-1][1].append(line)
    return out


def answer(transcript: str, command: str) -> str | None:
    """What J-Link printed for the first `command`, or `None` when it was not echoed."""
    lines = transcript.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"{PROMPT}{command}"), None)
    if start is None:
        return None
    end = next((i for i, ln in enumerate(lines[start + 1:]) if ln.startswith(PROMPT)), None)
    return "\n".join(lines[start + 1:] if end is None else lines[start + 1:start + 1 + end])


def savebin_done(transcript: str, address: int, size: int) -> bool:
    """J-Link says that its only `savebin` read all of this region: `Reading 16384 bytes from addr
    0x80038000 into file...O.K.` in V9.50, V9.74 and V10.16. A failed one has other words in place of
    `O.K.`, for example `Could not read memory.`, and can leave a file of the full length."""
    after = re.split(rf"^{PROMPT}savebin\b.*\n", transcript, flags=re.M | re.I)[1:]
    if len(after) != 1:
        return False
    said = _SAVED.findall(re.split(rf"^{PROMPT}", after[0], maxsplit=1, flags=re.M)[0])
    return [(int(n), int(at, 16)) for n, at in said] == [(size, address)]


def exec_error(transcript: str, command: str) -> str | None:
    """The line in which J-Link refuses the `exec` line `command`. `OK (returned: 1)` is no
    refusal: V10.16 prints it for `exec SetRestartOnClose = 0`, which works. `transcript` is
    J-Link's own output: `JlinkFacts.text` has no `(returned: <number>)` lines any more."""
    found = _REFUSED.search(answer(transcript, command) or "")
    return found[1].strip() if found else None


def _echo(facts: JlinkFacts, command: str) -> re.Match[str] | None:
    return re.search(rf"^{PROMPT}{re.escape(command)}[ \t]*\r?$", facts.text, re.M)


def reached(facts: JlinkFacts, command: str) -> bool:
    """J-Link had the probe and the core when it came to `command`: nothing that it printed
    before the first echo says otherwise."""
    echo = _echo(facts, command)
    if echo is None:
        return False
    first = read(facts.text[:echo.start()])
    return not (first.probe_refusal or first.connect_error or first.core_error)


def only_memory_failed(facts: JlinkFacts, command: str) -> bool:
    """J-Link reached `command`, a memory read from there on failed, and the probe was not lost."""
    echo = _echo(facts, command)
    return (echo is not None and reached(facts, command) and facts.probe_refusal is None
            and _NO_MEMORY.search(facts.text, echo.end()) is not None)


def last_read_failed(stdout: str, stderr: str, command: str, address: int) -> bool:
    """`command`, the last one of the script, is a read of `address`, and nothing shows that anything
    else failed. What is checked: one start of J-Link with its end, no error word before the command, no
    value of `address` behind it, and there either J-Link's known words, or other words and no command
    after them (`-ExitOnError 1` ended the script there). This is no proof: a probe that was lost at this
    read passes when J-Link says so in words that tan does not know. So the next session must connect
    and prove the halt again before it writes, as the write and the load session do."""
    facts = read(f"{stdout}\n{stderr}")
    if facts.starts != 1 or starts(facts.text) != 1 or facts.probe_refusal or not reached(facts, command):
        return False
    echo = _echo(facts, command)
    ends = list(_COMPLETED.finditer(facts.text))
    if len(ends) != 1 or ends[0].start() < echo.end():
        return False
    answer, more, later = facts.text[echo.end():ends[0].start()].partition(PROMPT)
    if (_ERROR_WORDS.search(facts.text[:echo.start()]) or "J-Link" in facts.text[ends[0].end():]
            or re.search(rf"^\s*{address:08X}\b", answer, re.M | re.I) or later.strip() not in ("", "exit")):
        return False
    return bool(_NO_MEMORY.search(answer) or (answer.strip() and not more))


def halt_output(transcript: str) -> str:
    """What J-Link printed for `halt` (the register dump, or its failure line), from the
    echo on. Without the echo the whole transcript (conservative: a failure marker
    anywhere then counts)."""
    found = answer(transcript, "halt")
    return transcript if found is None else f"{PROMPT}halt\n{found}"


def halt_failure(transcript: str) -> str | None:
    """J-Link's line for a halt that did not land, or `None`."""
    return next((m for m in HALT_FAILURES if m in halt_output(transcript)), None)


@dataclass
class Dump:
    """J-Link's register dump for `halt`: `core` (every hex `NAME = value` but the FP
    registers), `fp` (FPS0-FPS31) and `unparsed` (`NAME = value` pairs whose value is not
    a hex word, e.g. `APSR = nZcvQ`, kept verbatim) -- nothing it printed is dropped."""

    core: dict[str, int]
    fp: dict[str, int]
    unparsed: list[str]


def parse_dump(transcript: str) -> Dump:
    """Parse the `halt` command's own output (`halt_output`); `mem32` lines are skipped."""
    dump = Dump({}, {}, [])
    for raw in halt_output(transcript).splitlines():
        if raw.startswith(PROMPT) or _MEM32_LINE.match(raw.strip()):
            continue
        for name, value in _PAIR.findall(raw):
            key = _ALIASES.get(name.upper(), name.upper())
            if not _HEX.fullmatch(value):
                dump.unparsed.append(f"{name} = {value}")
            elif _FP_REG.fullmatch(key):
                dump.fp[key] = int(value, 16)
            else:
                dump.core[key] = int(value, 16)
    return dump


# ── known versions ──────────────────────────────────────────────────────────

#: `(first bad, first not bad, what it does, what to install)`: versions from `first bad` up
#: to, not including, `first not bad`. Only advice in an error message, never a refusal:
#: Alp Lab's notes recommend V9.46, because it is the oldest version that worked on an Alif E8 there.
#: Nobody measured whether an older one can write the MRAM.
KNOWN_BAD_VERSIONS: tuple[tuple[tuple[int, int], tuple[int, int], str, str], ...] = (
    ((0, 0), (9, 46), "is older than the versions that Alp Lab recommends", "V9.46 or newer"),
    ((9, 74), (9, 75), "crashes now and then when it opens the probe", "a newer one"),
)


#: The first J-Link that can write the MRAM of these chips. SEGGER's release notes, V8.84 (2025-11-05):
#: "Alif Semiconductor E4/E6/E8 device family: Added debug and internal flash programming support". They
#: name no such version for E1/E3/E5/E7, so there tan refuses none.
FIRST_WITH_MRAM = (8, 84)
_MRAM_DEVICE = re.compile(r"AE[468]\d\d", re.I)


def cannot_write(version: tuple[int, int, str] | None, device: Any) -> bool:
    """This J-Link is known to be too old to write the MRAM of `device`, J-Link's name of the chip. An
    unknown version or device is no reason to refuse, and a newer version never is."""
    return (version is not None and version[:2] < FIRST_WITH_MRAM
            and isinstance(device, str) and _MRAM_DEVICE.match(device) is not None)


#: The newest version with a hang on record. There is none of V10.16.
LAST_HANG = (9, 74)


def version_text(version: tuple[int, int, str]) -> str:
    """`V9.74`"""
    return f"V{version[0]}.{version[1]:02d}{version[2]}"


def may_hang(version: tuple[int, int, str] | None) -> bool:
    """Whether a newer J-Link may help against a hang."""
    return version is not None and version[:2] <= LAST_HANG


def known_problem(version: tuple[int, int]) -> str | None:
    """What a known-bad version does, for example `crashes now and then when ...`, or `None`."""
    return next((why for first, end, why, _ in KNOWN_BAD_VERSIONS if first <= version < end), None)


def version_advice(version: tuple[int, int, str] | None) -> str | None:
    """`J-Link V9.40 is older than ..., so install V9.46 or newer`, or `None`."""
    for first, end, why, install in KNOWN_BAD_VERSIONS:
        if version is not None and first <= version[:2] < end:
            return f"J-Link {version_text(version)} {why}, so install {install}"
    return None
