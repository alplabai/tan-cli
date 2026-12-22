# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1406: the pure half of `tan probe` -- argument parsing, the region
safety rule and the read-only J-Link Commander scripts.

`tan probe` exists so the bench never needs raw `JLinkExe` for two READ-ONLY
questions: "which SW-DP / core is attached?" and "what do these words read?".
The default `identify` script reads the DPIDR at DP level (`SWDSelect`,
`SWDReadDP 0`) and attaches no CPU (tan-cli#1606); every other script is
`connect` plus `mem32` reads and `exit`. Nothing in this module can emit a
write, erase, `loadbin`, `setpc`, `go`, reset or `w1`/`w2`/`w4` command, and
`FORBIDDEN_VERBS` is what the tests hold the generated scripts to. A `connect`
can still reset the target: when J-Link fails to attach it falls back on its own
to "connect under reset", so the attaching scripts are opt-in or say so.
`tan probe regs` (tan-cli#1642), the one verb that halts and resumes, builds its
scripts in `tan.core.probe_regs`, held to its own verb allowlist. `tan probe dump`
(tan-cli#1670) builds its `savebin` script in `tan.core.probe_dump`.
"""
from __future__ import annotations

import re
from typing import Sequence

from tan.core.dp_id import _dp_id_value
from tan.core.ram_run import E8_SILICON, HE_AP_ADDR, HP_AP_ADDR, core_check_script, preamble

CODE_BAD_ARGUMENT = "probe.bad-argument"
CODE_READ_TOO_LARGE = "probe.read-too-large"
CODE_READ_UNSAFE_REGION = "probe.read-unsafe-region"
CODE_READ_FAILED = "probe.read-failed"
CODE_FAILED = "probe.failed"

#: Most words one `probe read` returns.
MAX_WORDS = 256
DEFAULT_WORDS = 4
#: The generic Cortex-M55 attach profile (the --ram attach check's own).
DEFAULT_DEVICE = "Cortex-M55"
CORES = ("m55_he", "m55_hp")

#: The Ensemble E8 AHB-AP of each core (tan-cli#1641): HE 0x00300000, HP 0x00200000.
CORE_AP = {"m55_he": HE_AP_ADDR, "m55_hp": HP_AP_ADDR}
#: The SW-DP ID the E1M-AEN Ensemble answers (bench, e1m-aen-evk-01; the GD32 bridge
#: probe that shares its serial answers 0x0BE12477). Required at DP level, before any
#: `connect`, for a core-name or HP pin and for every `regs` (tan-cli#1642 review).
AEN_DPIDR = 0x4C013477
#: The CPUID of the Ensemble M55s (bench, tan-cli#1566: `AP[0]: Core found`, CPUID
#: 0x411FD220). `regs` halts nothing whose attach banner reports another CPUID.
M55_CPUID = 0x411FD220

#: The window a session attached to the M55-HE must never touch: reading the HP
#: ITCM global alias from an HE attach leaves the core unhaltable until a PIN reset
#: (bench round 8, tan-cli#1354).
UNSAFE_WINDOW = (0x50000000, 0x5FFFFFFF)

#: Commander verbs a `probe` script must never contain (the tests scan for them).
FORBIDDEN_VERBS = (
    "w1", "w2", "w4", "w8", "write", "erase", "loadbin", "loadfile", "setpc", "go", "g",
    "reset", "r", "rx", "halt", "h", "unlock", "wreg", "savebin", "setbp", "step", "s",
)

_HEX = re.compile(r"^0[xX][0-9A-Fa-f]{1,8}$")
_DEC = re.compile(r"^[0-9]{1,10}$")


class ProbeArgError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def parse_number(text: str, what: str) -> int:
    """Plain hex (`0x...`) or decimal only -- no signs, underscores, expressions."""
    text = text.strip() if isinstance(text, str) else ""
    if _HEX.match(text):
        return int(text, 16)
    if _DEC.match(text):
        return int(text, 10)
    raise ProbeArgError(
        CODE_BAD_ARGUMENT, f"{what} {text!r} is not a plain hex (0x...) or decimal number"
    )


def parse_read(address: str, count: str | int | None) -> tuple[int, int]:
    """`(address, words)` for a `probe read`, or `ProbeArgError`."""
    addr = parse_number(address, "the address")
    if addr % 4:
        raise ProbeArgError(CODE_BAD_ARGUMENT, f"address 0x{addr:X} is not 4-byte aligned")
    if count is None:
        words = DEFAULT_WORDS
    else:
        words = parse_number(str(count), "the word count")
    if words < 1:
        raise ProbeArgError(CODE_BAD_ARGUMENT, "the word count must be at least 1")
    if words > MAX_WORDS:
        raise ProbeArgError(
            CODE_READ_TOO_LARGE,
            f"{words} words requested; `tan probe read` returns at most {MAX_WORDS} "
            "(1 KiB) per call; `tan probe dump` saves a larger region to a file",
        )
    if addr + 4 * words > 0x100000000:
        raise ProbeArgError(CODE_BAD_ARGUMENT, "the read would run past the 32-bit address space")
    return addr, words


def normalise_core(core: str | None) -> str | None:
    if core is None:
        return None
    value = core.strip().lower().replace("-", "_")
    if value not in CORES:
        raise ProbeArgError(CODE_BAD_ARGUMENT, f"--core {core!r} is not one of {', '.join(CORES)}")
    return value


def touches_unsafe_window(address: int, words: int) -> bool:
    lo, hi = UNSAFE_WINDOW
    return address <= hi and address + 4 * words - 1 >= lo


def window_refusal(address: int, words: int, verb: str = "read") -> str | None:
    """The refusal for ANY overlap with 0x50000000-0x5FFFFFFF, on every core -- there is
    no HP exception: a bench-proven-safe HP read is not something an attach check can
    establish (a multiple-AP banner or `conflict-hp` still looks HP-ish), so the window
    is simply not readable through `tan probe`."""
    if not touches_unsafe_window(address, words):
        return None
    return (
        f"refusing to read 0x{address:08X}..0x{address + 4 * words - 1:08X}: `tan probe {verb}` "
        "refuses 0x50000000-0x5FFFFFFF on every core. From the HE that window is the HP ITCM "
        "alias (reading it leaves the core unhaltable until a PIN reset), and tan does not "
        "read it from any attach."
    )


def _slice_ambiguity(distinct: dict[str, set[str]]) -> str | None:
    for key, values in distinct.items():
        if len(values) > 1:
            return (
                f"the manifest's slices pin different {key} values ({', '.join(sorted(values))}); "
                "pass --core to pick one, as `tan flash` requires"
            )
    return None


def select_slice(
    slices: Sequence[tuple[str, dict]], core: str | None
) -> tuple[dict, str | None, str | None, str | None]:
    """`(flash_args, selected core id, ambiguity message, note)` from `(core_id, flash_args)` pairs.

    The args are taken whether or not `expect_dpidr` is armed (`jlink_serial`,
    `jlink_speed`, `jlink_device` apply either way). With `--core` the matching slice
    wins (no match: `{}` plus a `note`); without it one slice is used as is, and several
    are acceptable only when they do not disagree on `jlink_serial` / `expect_dpidr`
    (then the selected id is unknown). A `jlink_serial` pinned by exactly one of them is
    carried onto the chosen args."""
    pool = [(c, a) for c, a in slices if isinstance(a, dict)]
    if core is not None:
        matched = [(c, a) for c, a in pool if c.lower() == core]
        if pool and not matched:
            return {}, None, None, f"the manifest has no slice for --core {core}; its settings were not used"
        pool = matched
    if not pool:
        return {}, None, None, None
    if len(pool) == 1:
        return dict(pool[0][1]), pool[0][0].lower(), None, None
    distinct = {
        key: {str(a[key]) for _c, a in pool if a.get(key) is not None}
        for key in ("jlink_serial", "expect_dpidr")
    }
    problem = _slice_ambiguity(distinct)
    if problem:
        return {}, None, problem, None
    armed = [a for _c, a in pool if a.get("expect_dpidr")]
    chosen = dict((armed or [a for _c, a in pool])[0])
    if chosen.get("jlink_serial") is None and distinct["jlink_serial"]:
        chosen["jlink_serial"] = next(iter(distinct["jlink_serial"]))
    return chosen, None, None, None


def is_he_target(core: str | None, selected_id: str | None) -> bool:
    """The target is the M55-HE: `--core m55_he`, or no `--core` and the manifest's
    selected slice is the HE."""
    return core == "m55_he" or (core is None and selected_id == "m55_he")


def itcm_check_allowed(target_he: bool, attach_verdict: str) -> bool:
    """The `mem32 0x0` / `mem32 0x58000000` session is bench-proven only from an HE attach:
    send it only when the target is the HE AND session 1's banner placed the attach on
    the HE access port (exactly `he`), never on the claim alone."""
    return target_he and attach_verdict == "he"


def itcm_skip_reason(core: str | None, selected_id: str | None, verdict: str) -> str:
    """Why the ITCM corroboration was not run, and the fix, for the info issue."""
    if core is None and selected_id is None:
        return ("the target core is ambiguous (several manifest slices, or none, and no --core); "
                "pass --core m55_he to corroborate an HE attach")
    if not is_he_target(core, selected_id):
        return (f"the target is {core or selected_id}, and the ITCM read is bench-proven only "
                "from an HE attach; pass --core m55_he to corroborate an HE attach")
    return (f"the connect banner placed the attach on '{verdict}', not the M55-HE access port, "
            "so the HE-window read was not sent")


class PartConflict(ValueError):
    """The manifest's part and the one alp-sdk gives for its SKU are different."""


def manifest_part(sku: str, from_sdk: str | None, from_manifest: str | None) -> str | None:
    """The part of a manifest (tan-cli#1679): what alp-sdk's metadata says for its SKU, else
    the manifest's own `hw_info.silicon`; `None` when neither names one. Raises
    `PartConflict` when both do and they differ."""
    if from_sdk and from_manifest and from_sdk != from_manifest:
        raise PartConflict(
            f"the build manifest says {sku or 'this board'} carries {from_manifest} "
            f"(hw_info.silicon), but the alp-sdk metadata says {from_sdk}; tan does not pick "
            "one. Rebuild, or pass --sdk-root <the alp-sdk checkout this image was built with>"
        )
    return from_sdk or from_manifest or None


def ap_pin(
    core: str | None, silicon: str | None, manifest_present: bool
) -> tuple[int | None, str | None]:
    """`(AP address, source)` for an attach to `core` (tan-cli#1641).

    * a manifest whose part resolves to the E8: that core's AP, source `silicon`;
    * a manifest whose part resolves to anything else: J-Link's scan, source `scan`;
    * a manifest whose part tan could not resolve (`manifest_part`: no alp-sdk metadata for
      its SKU and no `hw_info.silicon`): NO pin, source `part-unresolved` -- tan does not
      assume an E8 for a part a manifest names;
    * NO manifest: the core names are the Ensemble's, so the core alone picks the E8 AP,
      source `core-name`. The command gates that pin on the DP-level SW-DP read
      (`needs_dp_gate`) before any `connect`.
    `(None, None)` when no core is claimed."""
    if core not in CORE_AP:
        return None, None
    if not manifest_present:
        return CORE_AP[core], "core-name"
    if silicon is None:
        return None, "part-unresolved"
    return (CORE_AP[core], "silicon") if silicon == E8_SILICON else (None, "scan")


def needs_dp_gate(verb: str, core: str | None, pin_source: str | None) -> bool:
    """Whether a DP-level SW-DP read (no CPU attach) must show `AEN_DPIDR` (or the
    manifest's `expect_dpidr`) before any `connect`: every `regs`, every core-name pin,
    and every HP pin -- J-Link failing to find a powered-off HP at its pinned AP falls back
    to connect under reset, which pulses nRESET (tan-cli#1606)."""
    pinned = pin_source in ("silicon", "core-name")
    return verb == "regs" or pin_source == "core-name" or (pinned and core == "m55_hp")


def pin_hint(source: str | None) -> str:
    """The fix a core refusal names for how the AP was (not) chosen."""
    if source == "core-name":
        return ("; no system manifest was found, so tan pinned the Ensemble E8 access port "
                "for this core name -- pass --build-root <the build root of this board's "
                "image> so the part comes from its manifest")
    if source == "part-unresolved":
        return ("; the manifest has no hw_info.silicon and names a SKU tan could not resolve "
                "to a part (no alp-sdk metadata found), so no access port was pinned -- pass "
                "--sdk-root <alp-sdk checkout>, or rebuild")
    return ""


def claimed_core(core: str | None, selected_id: str | None) -> str | None:
    """`--core`, else the manifest's selected slice when that is one of the known cores."""
    return core or (selected_id if selected_id in CORES else None)


def core_contradiction(core: str | None, verdict: str) -> str | None:
    """A message when the attach `verdict` (`ram_run` vocabulary, or the bare AP verdict)
    contradicts the claimed `--core`; `None` when it agrees or says nothing."""
    if core == "m55_he" and verdict == "conflict":
        return f"--core m55_he, but the attach verdict is contradictory ({verdict})"
    if core == "m55_he" and verdict in ("hp", "conflict-hp"):
        return f"--core m55_he, but the probe attached to the M55-HP ({verdict})"
    if core == "m55_hp" and verdict in ("he", "conflict"):
        return f"--core m55_hp, but the probe attached to the M55-HE ({verdict})"
    return None


def dpidr_state(expected: str | None, actual: str | None) -> str | None:
    """`None` when no `expect_dpidr` is armed or it matches; `"unread"` / `"mismatch"` else."""
    if not expected:
        return None
    if actual is None:
        return "unread"
    try:
        return None if int(actual, 16) == int(expected, 16) else "mismatch"
    except ValueError:
        return "mismatch"


#: Commander verbs that set up or make a CPU attach. J-Link answers a failed attach on its
#: own with "Trying connect under reset", which can pulse nRESET (tan-cli#1606), so the
#: default `identify` script carries none of them (the tests hold it to that).
ATTACH_VERBS = ("connect", "device")

#: J-Link Commander's answer to `SWDReadDP 0` ("Read DP register 0 = 0x...").
_DP_READ = re.compile(r"Read\s+DP\s+register\s+0\s*=\s*(0x[0-9A-Fa-f]{1,8})\b", re.IGNORECASE)
#: What a floating or unpowered SWDIO line reads back as: no SW-DP answered.
_NO_DP = (0x00000000, 0xFFFFFFFF)


#: The attach preamble lines the DP-level read keeps: probe selection, interface, speed.
_DP_PREAMBLE_VERBS = ("selectemubysn", "si", "speed")


def dp_script(pre: Sequence[str]) -> str:
    """The DP-level DPIDR read (tan-cli#1606): `[SelectEmuBySN], si SWD, speed, SWDSelect,
    SWDReadDP 0, exit`, taken from the attach preamble `pre` minus its `device`, AP-pin
    `exec` and `connect` lines. No CPU is attached, so J-Link has no attach to fail and no
    connect-under-reset to fall back to."""
    keep = [ln for ln in pre if ln.split() and ln.split()[0].lower() in _DP_PREAMBLE_VERBS]
    return "\n".join([*keep, "SWDSelect", "SWDReadDP 0", "exit"]) + "\n"


def parse_dp_read(transcript: str) -> str | None:
    """The DPIDR a [`dp_script`] session read, as J-Link printed it, or `None` when it
    read nothing or only `0x00000000` / `0xFFFFFFFF` (no SW-DP answered). The
    `SWDReadDP 0` answer leads; a `... with ID 0x...` / `DPIDR: 0x...` line (the
    connect-banner wording `_dp_id_value` reads) is the fallback."""
    match = _DP_READ.search(transcript)
    value = match.group(1) if match else _dp_id_value(transcript)
    if value is None or int(value, 16) in _NO_DP:
        return None
    return value


def identity_script(pre: Sequence[str]) -> str:
    """The `--attach` session: the --ram DPIDR preflight plus the AP pin, if any --
    `[SelectEmuBySN], si SWD, speed, device, exec InhibitConnectRetries = 1, [AP pin],
    connect, exit`. `connect` attaches a CPU, and J-Link may fall back to
    connect-under-reset when that fails."""
    return "\n".join([*pre, "exit"]) + "\n"


def core_script(pre: Sequence[str]) -> str:
    """The --ram attach check, verbatim (`connect` + two read-only `mem32`)."""
    return core_check_script(pre)


def read_script(pre: Sequence[str], address: int, words: int) -> str:
    """`connect`, ONE `mem32`, `exit`. Address and count are ints rendered with `0x%X`."""
    return "\n".join([*pre, f"mem32 0x{address:X}, 0x{words:X}", "exit"]) + "\n"


def make_preamble(
    serial: str | None, speed: int, device: str = DEFAULT_DEVICE, ap_addr: int | None = None
) -> list[str]:
    return preamble(serial, speed, device, ap_addr=ap_addr)


def script_verbs(script: str) -> list[str]:
    """The first token of every non-empty script line, lower-cased."""
    return [ln.split()[0].lower() for ln in script.splitlines() if ln.split()]
