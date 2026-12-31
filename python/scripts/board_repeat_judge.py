# SPDX-License-Identifier: Apache-2.0
"""The part of the board repeat test that decides whether a run was good (tan-cli#1693).

`board_repeat_test.py` runs `tan`; this module only reads what `tan` reported and starts nothing.
A value that is missing, or not of the expected type, is "not known" and never counts as good.
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from tan.core.other_core_board import LOOKS, Port

#: The J-Link sessions a run needs, as `kind` in `data.connection.attempts`, in this order.
NEEDED_SESSIONS = {"connections": ("identify",), "ram": ("ram-load", "read"),
                   "flash": ("mram-write", "read"), "stopped flash": ("read",), "dump": ("read",),
                   "reset": ("reset",)}
#: How the name of a session begins that only looks which probe is there.
PROBE_CHECK = "probe check before "
#: The session that halts the core before a write.
HALT_CHECK = "halt check"
#: The sessions that a flash needs, by name and in this order: several of them have the same kind, so a
#: missing one would not show in `NEEDED_SESSIONS`.
NEEDED_NAMES = {"flash": (HALT_CHECK, "MRAM write", "read-back"), "stopped flash": (HALT_CHECK,)}
#: The sessions at the debug port of the Cortex-M55 that a flash does not halt (tan-cli#1825): the check, the
#: halt, and the release.
OTHER_CHECK, OTHER_HALT, OTHER_RELEASE = "other core check", "other core halt", "other core release"
#: What a wrapper around JLinkExe prints once per call: how often it started J-Link in it.
WRAPPER_STARTS = "TAN_JLINK_STARTS="
#: How a compiled program begins: ELF, Windows, and macOS (thin and universal, 32 and 64 bits, both
#: byte orders).
NATIVE = (b"\x7fELF", b"MZ", b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
          b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca", b"\xca\xfe\xba\xbf",
          b"\xbf\xba\xfe\xca")
#: tan's own words for "a J-Link session was repeated".
RETRY_CODES = {"probe.jlink-retried", "flash.ram-session-retried", "flash.session-retried"}
RETRY_LISTS = ("failedSessions", "retriedSessions", "preTargetCrashRetries",
               "preTargetHangRetries", "sessionRetries")
#: tan reports success beside these, but the board did not behave as it should.
FAIL_CODES = {
    "flash.jlink-reset-unconfirmed": "the reset after the flash was not confirmed",
    "flash.program-crashed": "the program crashed after the flash",
    "flash.ram-reset-fallback": "J-Link had to reset the board to connect",
    "flash.reset-fallback": "J-Link had to reset the board to connect",
    "flash.other-core-not-held": "tan did not hold the other Cortex-M55 during the write",
    "flash.other-core-left-halted": "after the flash the other Cortex-M55 may still be halted, or run its old program",
    "probe.connect-under-reset": "J-Link had to reset the board to connect",
    "probe.resume-unconfirmed": "the core may still be halted after tan has read the memory",
    "flash.ram-console-result-fail": "the program in RAM reported a failure",
}
SEVERITIES = {"error", "warning", "info"}
#: What Zephyr prints when a program crashed. tan does not see every crash in the core's state: the
#: core may not answer, or Zephyr ended only the thread.
FATAL, CRASHED = "ZEPHYR FATAL ERROR", "the program in RAM crashed"

OK, FAILED, MISMATCH = "ok", "failed", "read-back mismatch"


# ── reading what tan reported ───────────────────────────────────────────────


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]] | None:
    """A list that holds only objects, else `None`: one odd row makes the list unusable."""
    if isinstance(value, list) and all(isinstance(v, dict) for v in value):
        return value
    return None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _match(pattern: str, value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _address(value: Any) -> int | None:
    return int(value, 16) if _match(r"0x[0-9A-Fa-f]{1,16}", value) else None


def _sha256(value: Any) -> str | None:
    return value.lower() if _match(r"[0-9A-Fa-f]{64}", value) else None


def file_sha256(path: Any) -> str | None:
    if not isinstance(path, (str, Path)):  # `open` takes a number for one of our own open files
        return None
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except (OSError, ValueError):
        return None


def parse_envelope(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and "exitCode" in value else None


def issue_codes(envelope: Any, severity: str | None = None) -> list[str]:
    return [i["code"] for i in _rows(_dict(envelope).get("issues")) or []
            if isinstance(i.get("code"), str) and severity in (None, i.get("severity"))]


def issue_problem(envelope: dict[str, Any]) -> str | None:
    """Why the list of issues does not allow a pass, or `None`."""
    issues = _rows(envelope.get("issues"))
    if issues is None or any(not _match(r"(?s).+", i.get("code")) or not isinstance(i.get("severity"), str)
                             or i["severity"] not in SEVERITIES for i in issues):
        return "the list of issues in the JSON result cannot be read"
    if any(i["severity"] == "error" for i in issues):
        return "tan reported an error beside its success"
    return next((FAIL_CODES[i["code"]] for i in issues if i["code"] in FAIL_CODES), None)


def ended_properly(returncode: int | None, envelope: Any) -> bool:
    """Whether tan itself ended this flash: it printed its whole result, which has the exit code
    that tan ended with. Otherwise its J-Link may still be writing."""
    code = _dict(envelope).get("exitCode")
    return (isinstance(code, int) and not isinstance(code, bool) and code == returncode
            and _dict(envelope).get("command") == "flash" and not jlink_left_running(envelope))


def jlink_left_running(envelope: Any) -> bool:
    """Whether tan says that it could not stop a J-Link. That can stand beside a success."""
    connection = _dict(_dict(_dict(envelope).get("data")).get("connection"))
    return (connection.get("cause") == "jlink-not-stopped"
            or any(a.get("outcome") == "jlink-not-stopped" for a in _rows(connection.get("attempts")) or [])
            or any(code.endswith(".jlink-not-stopped") for code in issue_codes(envelope)))


def entries_of(envelope: Any) -> list[dict[str, Any]] | None:
    """Without the row of a second core that tan wrote together with the first one: such a row only
    repeats the status of the first one, which has all the facts."""
    rows = _rows(_dict(_dict(envelope).get("data")).get("entries"))
    return rows and [
        r for r in rows if "plan" in r or "jlink" in r or r.get("status") != "ok"
        or "written in the combined ATOC led by" not in str(r.get("message"))]


def chip_id(value: Any) -> str | None:
    """A SW-DP ID a chip can answer with: all zeros or all ones means that none did."""
    text = _match(r"0x[0-9A-Fa-f]{8}", value)
    return None if text is None or int(text, 16) in (0, 0xFFFFFFFF) else text.upper()


def board_ids(kind: str, envelope: Any) -> dict[str, str | None]:
    """Which chip and probe answered: `{chip, serial, usbPath}`, `None` where tan does not say."""
    data = _dict(_dict(envelope).get("data"))
    if kind in ("connections", "dump", "reset"):  # `tan reset` reads no chip ID
        seen = _dict(data.get("identity" if kind == "connections" else "attached"))
        # `tan probe dump --halt` attaches two times and names the chip of each session.
        seen = [_dict(seen[s]) for s in ("state", "dump") if s in seen] or [seen]
        rows = [(s.get("dpidr"), _dict(data.get("probe"))) for s in seen]
    else:
        rows = [(_dict(e.get("jlink")).get("dpidr"), _dict(e.get("probe")))
                for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    found = [{"chip": chip_id(chip), "serial": _match(r".+", probe.get("serial")),
              "usbPath": _match(r".+", probe.get("usbPath"))} for chip, probe in rows]
    if not found or any(f != found[0] for f in found):
        return {"chip": None, "serial": None, "usbPath": None}
    return found[0]


def jlink_is_native(envelope: Any) -> bool | None:
    """Whether the program that tan started as JLinkExe is a compiled one, so J-Link itself. A script
    is a wrapper around it. `None` when tan does not name the program or it cannot be read."""
    data = _dict(_dict(envelope).get("data"))
    blocks = [b["jlink"] for b in (data, *(entries_of(envelope) or [])) if b.get("jlink") is not None]
    starts = []
    for block in blocks:
        path = _match(r"(?s).+", _dict(block).get("binary"))
        if path is None:
            return None
        try:
            with open(path, "rb") as fh:  # the target of a link
                starts.append(fh.read(4))
        except (OSError, ValueError):
            return None
    return all(start.startswith(NATIVE) for start in starts) if starts else None


def wrapper_repeats(texts: list[str], envelope: Any) -> int | None:
    """How often a wrapper around JLinkExe repeated a session by itself in one run, from the run's
    transcripts, or `None` when that is not known.

    Each call must hold the line of docs/reset.md, "What a wrapper prints", exactly once, and not
    more J-Link banners than it claims. Both are also looked for after an unfinished line. A
    wrapper that drops the output of an earlier start can only be believed. The transcripts must
    hold every session that tan lists as started, and a call without a start fits no good session."""
    # Every call is saved as `## stdout`, its output, `## stderr`, its output.
    calls = [call for text in texts for call in re.split(r"^## stdout$", text, flags=re.M)[1:]]
    attempts = _rows(_dict(_dict(_dict(envelope).get("data")).get("connection")).get("attempts")) or []
    if not calls or len(calls) < sum(1 for a in attempts if a.get("returncode") is not None):
        return None
    ended_well = any(a.get("outcome") == "ok" for a in attempts)
    repeats = 0
    for call in calls:
        line = re.search(rf"^{WRAPPER_STARTS}([0-9]{{1,4}})\r?$", call, re.M)
        if not line or call.count(WRAPPER_STARTS) != 1:
            return None
        starts = int(line[1])
        if call.count("SEGGER J-Link Commander") > starts or (not starts and ended_well):
            return None
        repeats += max(starts - 1, 0)
    return repeats


def hidden_retries(
    kind: str, envelope: Any, by_wrapper: int = 0, needed_again: int = 0,
) -> int | None:
    """How often a J-Link session was repeated in this run, by tan or by a wrapper, or `None` when
    that is not known.

    Only a complete `data.connection.attempts` counts: its rows must be numbered without a gap,
    every session this kind of run needs must have ended well, and nothing else in the result
    may name more repeats than the list shows. `needed_again`: how many of those that tan names are
    sessions that ended well and that tan had to follow with another one."""
    connection = _dict(_dict(_dict(envelope).get("data")).get("connection"))
    attempts = _rows(connection.get("attempts"))
    if not attempts or connection.get("cause", "missing") is not None:
        return None
    sessions: dict[str, list[dict[str, Any]]] = {}
    for row in attempts:
        if (not _match(r"(?s).+", row.get("session")) or not isinstance(row.get("kind"), str)
                or not isinstance(row.get("outcome"), str)):
            return None
        rows = sessions.setdefault(row["session"], [])
        number = _count(row.get("attempt"))
        # A second session of the same name starts at 1 again, but only after a good one.
        if number != (rows[-1]["attempt"] + 1 if rows else 1) and not (
                number == 1 and rows[-1]["outcome"] == "ok"):
            return None
        rows.append(row)
    needed = NEEDED_SESSIONS[kind]
    last = [rows[-1] for name, rows in sessions.items()
            if not name.startswith(PROBE_CHECK) and rows[-1]["kind"] in needed]
    # Right before a write tan can check the halt once more, and when only that one fails, the good
    # check before it counts. The failed one is a retry below.
    kept = [e for e in entries_of(envelope) or []
            if "failedAgain" in _dict(_dict(e.get("jlink")).get("haltCheck"))]
    if not all(_good(row) or (kept and row["session"] == HALT_CHECK) for row in last):
        return None
    names = NEEDED_NAMES.get(kind)
    found = iter(row["session" if names else "kind"]
                 for row in attempts if any(row is good for good in last))
    if not all(wanted in found for wanted in names or needed):  # `in` moves `found` on
        return None
    by_tan = sum(max(sum(1 for r in rows if not _good(r)), sum(1 for r in rows if r["attempt"] > 1))
                 for rows in sessions.values())
    known, second, other = by_tan + needed_again, second_reads(envelope), other_core_repeats(envelope)
    if second is None or other is None or _more_retries_than(known, by_wrapper, envelope):
        return None
    return by_tan + second + other + by_wrapper


def other_core_repeats(envelope: Any) -> int | None:
    """How many sessions at the port of the other Cortex-M55 were more than a flash needs, or `None` when that
    is not known. Each one ends well for J-Link, so the list of attempts does not show that it is a repeat. A
    try after a crash is not counted here, that list shows it.

    Needed: one check and one halt; one check right before each write session; after the reset one check, and
    before or after a release one more. `LOOKS` checks where the port must be shown to be silent."""
    data = _dict(_dict(envelope).get("data"))
    ours = [r for r in _rows(_dict(data.get("connection")).get("attempts")) or []
            if r.get("session") in (OTHER_CHECK, OTHER_HALT, OTHER_RELEASE)]
    if any(r.get("kind") != "read" for r in ours):
        return None
    rows = [r["session"] for r in ours if r.get("attempt") == 1]
    halts, checks = 0, rows.count(OTHER_RELEASE)
    for jlink in (_dict(e.get("jlink")) for e in entries_of(envelope) or []):
        if "otherCore" not in jlink:
            continue
        core = _dict(jlink["otherCore"])
        tries, state = core.get("tries"), core.get("state")
        if tries != 0 and _count(tries) is None:
            return None
        if not tries:
            checks += 0 if state == "not-known" else LOOKS
            continue
        halts, checks = halts + 1, checks + 1
        if state is not None:
            checks += 1 + ("oldDataRetry" in jlink)
        if jlink.get("reset") in ("pin-reset", "booted", "unconfirmed"):
            checks += LOOKS if core.get("silentAfterReset") is True else 1
    more = [rows.count(OTHER_CHECK) - checks, rows.count(OTHER_HALT) - halts]
    return None if min(more) < 0 else sum(more)


def held_problem(jlink: dict[str, Any], listed: tuple[bool | None, ...] = (False,)) -> str | None:
    """Why the write is not proven safe from a program on the other Cortex-M55, or `None`. The usual board has
    no program for that core: then it is right that no core answers, and tan holds none. `listed`: what tan may
    say about such a program in the boot list."""
    core = _dict(jlink.get("otherCore"))
    if core.get("state") == "held" or (
            core.get("state") == "not-held" and core.get("reason") == Port.SILENT
            and "startedByList" in core and any(core["startedByList"] is said for said in listed)):
        return None
    return (FAIL_CODES["flash.other-core-not-held"] if core else
            "tan did not say whether it held the other Cortex-M55 during the write")


NO_ORDER = "the list of sessions does not show that the other Cortex-M55 was held at each write"
NOT_SAID = "tan did not say how it left the other Cortex-M55"


@dataclass
class _Part:
    """The sessions of one entry in `data.connection.attempts`."""

    jlink: dict[str, Any]
    before: list[list[dict[str, Any]]]  # for each write session, all those before it in this entry
    after: list[dict[str, Any]]  # since the last write session; without one, all of them


def _blocks(envelope: Any) -> list[dict[str, Any]]:
    return [_dict(e.get("jlink")) for e in entries_of(envelope) or [] if e.get("status") != "skipped"]


def _parts(envelope: Any, wrote: bool) -> list[_Part] | str | None:
    """The list names no entry, but each one writes once, or twice when tan had to read the old data again.
    `None`: it has less write sessions than that, or there is no list. Then `hidden_retries` is not known, and that
    is no pass. A text: what is wrong when it has more."""
    connection = _dict(_dict(_dict(envelope).get("data")).get("connection"))
    rows = [{"outcome": None, **row} for row in _rows(connection.get("attempts")) or []]
    blocks = _blocks(envelope)
    writes = [n for n, row in enumerate(rows) if row.get("kind") == "mram-write"]
    counts = [1 + ("oldDataRetry" in block) if wrote else 0 for block in blocks]
    if sum(counts) < len(writes):
        return NO_ORDER
    if not wrote and len(blocks) > 1:
        return NOT_SAID
    if sum(counts) > len(writes):
        return None
    out, start = [], 0
    for at_block, (block, count) in enumerate(zip(blocks, counts), 1):
        own, writes = writes[:count], writes[count:]
        after = rows[own[-1] + 1 if own else 0 : writes[0] if writes else len(rows)]
        if writes:  # without what belongs to the next entry: its halt, and the checks that it needs before that
            after = after[: next((n for n, row in enumerate(after) if row.get("session") == OTHER_HALT), None)]
            core = _dict(blocks[at_block].get("otherCore"))
            needs = 1 if core.get("tries") else 0 if core.get("state") == "not-known" else LOOKS
            checks = [n for n, row in enumerate(after) if row.get("session") == OTHER_CHECK]
            after = after[: checks[-needs] if 0 < needs <= len(checks) else 0 if needs else None]
        out.append(_Part(block, [rows[start:at] for at in own], after))
        start = own[-1] + 1 if own else 0
    return out


def _since_halt(rows: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The sessions after the last halt of the other Cortex-M55. `None`: there is none, or a release after it."""
    marks = [n for n, row in enumerate(rows) if row.get("session") in (OTHER_HALT, OTHER_RELEASE)]
    return rows[marks[-1] + 1 :] if marks and rows[marks[-1]]["session"] == OTHER_HALT else None


def _has(rows: list[dict[str, Any]], session: str) -> bool:
    return any(row.get("session") == session and _good(row) for row in rows)


def order_problem(envelope: Any) -> str | None:
    """Why the list of sessions does not show that the other Cortex-M55 was held at each write, or `None`. Before
    each write session: the halt, then a good check, and no halt or release after that check. For a list that is
    not whole see `_parts`."""
    parts = _parts(envelope, True)
    if isinstance(parts, str):
        return parts
    for part in parts or ():
        last = 0
        for rows in part.before if _dict(part.jlink.get("otherCore")).get("state") == "held" else ():
            since = _since_halt(rows)
            if since is None or not _has(since, OTHER_CHECK) or not _has(rows[last:], OTHER_CHECK):
                return NO_ORDER
            last = len(rows) + 1
    return None


def left_halted(envelope: Any) -> list[Any]:
    """Why the other Cortex-M55 is halted, or may be, for each entry where tan says so."""
    cores = [_dict(_dict(e.get("jlink")).get("otherCore")) for e in entries_of(envelope) or []]
    return [c["leftHalted"] for c in cores if c.get("leftHalted") is not None]


def end_problem(envelope: Any, wrote: bool = True, first: bool = False) -> str | None:
    """Why tan's words do not show what became of a core that it has halted, or `None`. For each entry exactly
    one is right: it runs again, nothing starts it, or it stays halted and a warning says so.

    `startedByList` is about the boot list before this flash. `first`: another flash than those of this test
    wrote that list, so it says nothing about the new one."""
    warned = issue_codes(envelope).count("flash.other-core-left-halted")
    parts = _parts(envelope, wrote)
    if isinstance(parts, str) or warned < len(left_halted(envelope)):
        return parts if isinstance(parts, str) else NOT_SAID
    for n, jlink in enumerate(_blocks(envelope)):
        core = _dict(jlink.get("otherCore"))
        freed, silent = core.get("released") is True, core.get("silentAfterReset") is True
        left = core.get("leftHalted") is not None
        if core.get("tries") == 0 and core.get("state") != "held" and not (freed or silent or left):
            continue
        if freed + silent + left != 1 or silent and not first and core.get("startedByList") is not False:
            return NOT_SAID
        if core.get("stayedHalted") and not left:  # it cannot run and stay halted
            return NOT_SAID
        if not freed or parts is None:
            continue
        after = parts[n].after
        if jlink.get("reset") in ("pin-reset", "booted", "unconfirmed"):
            halts = [at for at, row in enumerate(after, 1) if row.get("session") == OTHER_HALT]
            shown = _has(after[halts[-1] if halts else 0 :], OTHER_CHECK)
        else:  # without a reset only a release lets it go on
            shown = _has(after, OTHER_RELEASE) and _since_halt(after) is None
        if not shown:
            return "the list of sessions does not show that the other Cortex-M55 runs again"
    return None


def second_reads(envelope: Any) -> int | None:
    """How often tan read the board a second time after a write, with the core halted, because the first
    read showed other data or a core in lockup (`haltedRead`), or `None` when that is not known. The
    first read ended well, so the list of attempts does not show that this is a repeat. `tries` over 1
    are failed halts, which that list shows."""
    if not isinstance(envelope, dict):
        return None
    found = [b["haltedRead"] for e in entries_of(envelope) or [] for jlink in [_dict(e.get("jlink"))]
             for b in (jlink, *(_dict(jlink.get(key)) for key in ("freshReadback", "failedWrite")))
             if "haltedRead" in b]
    tries = [_dict(read).get("tries") for read in found]
    if any(n != 0 and _count(n) is None for n in tries):
        return None
    return sum(n > 0 for n in tries)


def _good(row: dict[str, Any]) -> bool:
    code = row.get("returncode")
    return row["outcome"] == "ok" and code == 0 and isinstance(code, int) and not isinstance(code, bool)


def _more_retries_than(count: int, by_wrapper: int, envelope: Any) -> bool:
    """Whether tan's other notes about repeats say more than the list of attempts, or are odd.

    `count` is how many repeats that list shows. A wrapper's repeats explain only an issue code:
    tan's own lists and counts name only what tan repeated."""
    if not count + by_wrapper and RETRY_CODES & set(issue_codes(envelope)):
        return True
    data = _dict(_dict(envelope).get("data"))
    blocks = [_dict(b.get("jlink")) for b in (data, *(entries_of(envelope) or []))]
    for key in RETRY_LISTS:
        named = [b[key] for b in blocks if b.get(key) is not None]
        if not all(isinstance(n, list) for n in named) or sum(map(len, named)) > count:
            return True
    starts = [b["preflightAttempts"] for b in blocks if b.get("preflightAttempts") is not None]
    return (any(not isinstance(n, int) or isinstance(n, bool) or n < 0 for n in starts)
            or sum(max(n - 1, 0) for n in starts) > count)


def transcript_paths(value: Any) -> Iterator[str]:
    """Every transcript file the JSON names, in order."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("transcriptPath", "transcript") and isinstance(item, str):
                yield item
            else:
                yield from transcript_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from transcript_paths(item)


def session_transcripts(envelope: Any) -> set[str]:
    """The transcripts that hold each J-Link start of the run once. A flash also has a file for each
    session, for the user."""
    data = _dict(_dict(envelope).get("data"))
    whole = _dict(data.get("connection")).get("transcriptPath")
    return {whole} if isinstance(whole, str) else set(transcript_paths(data))


def jlink_facts(text: str) -> tuple[set[str], set[str], set[str]]:
    """`(versions, firmware strings, probe serial numbers)` in one transcript."""
    versions = re.findall(r"^(?:SEGGER J-Link Commander|DLL version) (V\d+\.\d+[a-z]?)\b", text, re.M)
    firmware = re.findall(r"^Firmware: (.+?)\s*$", text, re.M)
    serials = re.findall(r"^S/N: (\d+)\s*$", text, re.M)
    return set(versions), {without_serials(f) for f in firmware}, set(serials)


def without_serials(text: str) -> str:
    """`text` without any number that is long enough to be a serial number. Paths stay whole."""
    return re.sub(r"(?<![\w/\\.\-])\d{6,}(?![\w/\\.\-])", "<number>", text)


def other_core_states(envelope: Any) -> list[str]:
    """What tan did with the other Cortex-M55 in each flash, in words for a public text."""
    words = {"held": "held", "not-held": "not held", "not-stopped": "not stopped", "not-known": "not held"}
    out = []
    for jlink in (_dict(e.get("jlink")) for e in entries_of(envelope) or []):
        if "otherCore" in jlink:
            core = _dict(jlink["otherCore"])
            state = core.get("state")
            word = words.get(state, "not known") if isinstance(state, str) else "not known"
            quiet = word == "not held" and held_problem(jlink) is None
            out.append("no core answered, and no program for it" if quiet else word)
    return out


def other_core_tested(envelope: Any) -> bool:
    """tan held the other Cortex-M55 in each flash, and let it run again. Without a program for that core a flash
    can be good without that (`held_problem`)."""
    cores = [_dict(jlink.get("otherCore")) for jlink in _blocks(envelope)]
    return bool(cores) and all(core.get("state") == "held" and core.get("released") is True for core in cores)


def lists_both_cores(envelope: Any) -> bool | None:
    """Whether the boot list in this preview starts a program on both Cortex-M55 cores. `None`: tan does not name
    the programs, as in a package that the user supplied."""
    names: set[str] = set()
    for entry in entries_of(envelope) or []:
        if entry.get("status") != "skipped":
            rows = _rows(_dict(_dict(entry.get("plan")).get("atoc")).get("entries"))
            if rows is None:
                return None
            names |= {str(row.get("name")).lower() for row in rows}
    return {"m55_he", "m55_hp"} <= names


# ── judging a run ───────────────────────────────────────────────────────────


@dataclass
class Image:
    """What one flash project writes, as tan's preview named it."""

    project: str
    statuses: dict[str, str]  # entry -> status
    sizes: dict[int, int]  # address -> bytes
    hashes: dict[int, str]  # address -> SHA-256; without the part tan signs anew each time
    rows: list[dict[str, Any]]  # to print


def _statuses(entries: list[dict[str, Any]]) -> dict[str, str] | None:
    pairs = [(e.get("id"), e.get("status")) for e in entries]
    if not all(isinstance(a, str) and isinstance(b, str) for a, b in pairs):
        return None
    return dict(pairs) if len(dict(pairs)) == len(pairs) else None


def _writes(entries: list[dict[str, Any]]) -> dict[int, dict[str, Any]] | None:
    """`{address: row}` of everything the entries write. `signed` marks the boot list that tan
    signs itself: its file exists only while the flash runs."""
    out: dict[int, dict[str, Any]] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        plan = _dict(entry.get("plan"))
        atoc = _dict(plan.get("atoc"))
        rows = _rows(plan.get("writes"))
        if not rows:
            return None
        for row in rows:
            address = _address(row.get("address"))
            if address is None or address in out or _count(row.get("size")) is None:
                return None
            signed = atoc.get("signedByTan") is True and _address(atoc.get("address")) == address
            out[address] = {**row, "signed": signed}
    return out or None


def read_image(project: str, envelope: Any) -> Image | None:
    """The preview (`--dry-run`) of one flash project, or `None` when it leaves anything open."""
    entries = entries_of(envelope)
    if not entries or _dict(envelope).get("ok") is not True or _dict(envelope).get("command") != "flash":
        return None
    if "flash.preview-sign-skipped" in issue_codes(envelope):  # the boot list is not in the preview
        return None
    statuses, writes = _statuses(entries), _writes(entries)
    if statuses is None or writes is None or set(statuses.values()) - {"ok", "skipped"}:
        return None
    hashes: dict[int, str] = {}
    for address, row in writes.items():
        digest = file_sha256(row.get("path"))
        if digest is not None:
            hashes[address] = digest
        elif not row["signed"]:
            return None
    if not hashes:
        return None
    return Image(project, statuses, {a: r["size"] for a, r in writes.items()}, hashes,
                 list(writes.values()))


@dataclass
class RamImage:
    """A program for the RAM stage, as tan's preview named it."""

    project: str
    entry: str
    files: dict[str, str]  # "elf" and "binary" -> path
    load: tuple[int, int]  # where tan puts it: address, bytes
    console: tuple[int, int]  # where the program leaves its text: address, bytes

    @property
    def name(self) -> str:
        """What the program must print: the name of its folder."""
        return Path(self.project).resolve().name


def _loaded_entry(envelope: Any) -> dict[str, Any] | None:
    """The one entry that a RAM run is about."""
    entries = [e for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    if len(entries) == 1 and entries[0].get("status") == "ok" and entries[0].get("method") == "ram_run":
        return entries[0]
    return None


def _console(entry: dict[str, Any]) -> tuple[int, int] | None:
    console = _dict(entry.get("ramConsole"))
    address, size = _address(console.get("address")), _count(console.get("size"))
    if console.get("selected") != "ram" or address is None or size is None:
        return None
    return address, size


def read_ram_image(project: str, envelope: Any) -> RamImage | None:
    """The preview (`--dry-run`) of one RAM project, or `None` when it leaves anything open."""
    entry = _loaded_entry(envelope)
    if entry is None or _dict(envelope).get("ok") is not True or _dict(envelope).get("command") != "flash":
        return None
    ram, console = _dict(entry.get("ram")), _console(entry)
    files = {key: _match(r"(?s).+", ram.get(key)) for key in ("elf", "binary")}
    address, size = _address(ram.get("loadAddress")), _count(ram.get("size"))
    if (console is None or None in files.values() or address is None or size is None
            or ram.get("writesMram") is not False or not isinstance(entry.get("id"), str)):
        return None
    return RamImage(project, entry["id"], files, (address, size), console)


def elf_sections(data: bytes) -> list[tuple[str, int, int]] | None:
    """`(name, address, size)` of every section that takes memory on the board, those that hold
    only zeros included. `None` when this is not a complete 32-bit little-endian ELF file."""
    try:
        if data[:6] != b"\x7fELF\x01\x01":
            return None
        table, = struct.unpack_from("<I", data, 32)
        row, count, names = struct.unpack_from("<HHH", data, 46)
        if row != 40 or not 0 < names < count:
            return None
        rows = [struct.unpack_from("<10I", data, table + row * n) for n in range(count)]
        found = []
        for name, _type, flags, address, _offset, size, *_ in rows:
            if flags & 0x2 and size:  # SHF_ALLOC
                start = rows[names][4] + name
                found.append((data[start:data.index(b"\0", start)].decode("ascii", "replace"), address, size))
    except (struct.error, ValueError):
        return None
    return found or None


def _judge_ram(envelope: Any, image: RamImage, other: str) -> str | None:
    """Why this run does not prove that `image` ran, or `None`.

    tan does not clear the text that a program left in RAM, so text alone proves nothing. The two
    programs run in turn, keep their text at the same address and print different names. The run
    before this one read `other` there. So the name of `image` can only have come from this run.
    After a failed run that is not certain, but then the test cannot pass any more."""
    entry = _loaded_entry(envelope)
    if entry is None or _dict(entry.get("ram")).get("loaded") is not True:
        return "tan reported success but no program loaded into RAM"
    if (entry.get("id") != image.entry or _console(entry) != image.console
            or _address(entry["ram"].get("loadAddress")) != image.load[0]
            or any(entry["ram"].get(key) != path for key, path in image.files.items())):
        return "tan did not load the program that its preview named"
    if entry["ramConsole"].get("result") == "fail":
        return "the program in RAM reported a failure"
    text = entry["ramConsole"].get("text")
    if not isinstance(text, str) or image.name not in text:
        return "the program was loaded, but it did not print its name"
    if other in text:
        return "the text of the program before it is still in RAM"
    # With only its own name in the text, a fatal error is from this run too.
    return CRASHED if FATAL in text else None


def judge(kind: str, returncode: int, envelope: Any, image: Image | RamImage | None = None,
          previous: dict[int, str] | None = None, other: str = "",
          resets: tuple[str, ...] = ("pin-reset", "booted"), listed: tuple[bool | None, ...] = (False,),
          may_stay: bool = False) -> tuple[str, str, dict[int, str]]:
    """`(result, reason, what the flash now holds)` for a run that ended by itself. `resets`: what
    tan may say about the reset after a flash. `listed`: see `held_problem`. `may_stay`: the other
    Cortex-M55 may stay halted after this flash, and the caller judges that."""
    if envelope is None:
        return FAILED, "tan printed no JSON result", {}
    if envelope.get("command") != ("probe" if kind == "connections" else "flash"):
        return FAILED, "the JSON result belongs to another command", {}
    if "flash.readback-mismatch" in issue_codes(envelope):
        return MISMATCH, "the board does not hold the image that was written", {}
    code = envelope.get("exitCode")
    if returncode != 0 or envelope.get("ok") is not True or code != 0 or isinstance(code, bool):
        crashed = "flash.ram-program-crashed" in issue_codes(envelope)
        return FAILED, CRASHED if crashed else "tan reported an error", {}
    if jlink_left_running(envelope):
        return FAILED, "tan could not stop a J-Link that it had started", {}
    problem = issue_problem(envelope)
    if problem is not None:
        return FAILED, problem, {}
    if board_ids(kind, envelope)["chip"] is None:
        return FAILED, "tan reported success but no chip ID", {}
    if kind == "connections":
        if _dict(envelope.get("data")).get("verb") == "identify":
            return OK, "", {}
        return FAILED, "the JSON result belongs to another command", {}
    if kind == "ram" and isinstance(image, RamImage) and other:
        problem = _judge_ram(envelope, image, other)
        return (OK, "", {}) if problem is None else (FAILED, problem, {})
    if kind != "flash" or not isinstance(image, Image):
        return FAILED, "the image is not known", {}
    found = _judge_flash(entries_of(envelope) or [], image, previous or {}, resets, listed)
    if found[0] != OK:
        return found
    problem = order_problem(envelope)
    if problem is None and not may_stay:
        problem = (FAIL_CODES["flash.other-core-left-halted"] if left_halted(envelope)
                   else end_problem(envelope, first=not previous))
    return found if problem is None else (FAILED, problem, found[2])


def _judge_flash(entries: list[dict[str, Any]], image: Image, previous: dict[int, str],
                 resets: tuple[str, ...], listed: tuple[bool | None, ...],
                 ) -> tuple[str, str, dict[int, str]]:
    """Exactly the planned parts were written, read back in a new J-Link session, match the image
    (compared here, not only by tan) and differ from what the flash before left there."""
    writes = _writes(entries)
    if _statuses(entries) != image.statuses:
        return FAILED, "tan did not flash the parts that its preview named", {}
    if writes is None or {a: w["size"] for a, w in writes.items()} != image.sizes:
        return FAILED, "tan did not write what its preview named", {}
    held: dict[int, str] = {}
    for entry in entries:
        if entry.get("status") == "skipped":
            continue
        jlink = _dict(entry.get("jlink"))
        readback, fresh = _dict(jlink.get("readback")), _dict(jlink.get("freshReadback"))
        if fresh.get("state") == "differs":
            return MISMATCH, "a second read-back after the reset gave different data", {}
        for region in _rows(readback.get("regions")) or []:
            address = _address(region.get("address"))
            expected, actual = _sha256(region.get("sha256Expected")), _sha256(region.get("sha256Actual"))
            if region.get("match") is False or (expected and actual and expected != actual):
                return MISMATCH, "the board does not hold the image that was written", {}
            if (address is None or address in held or expected is None or actual is None
                    or region.get("match") is not True
                    or _count(region.get("size")) != image.sizes.get(address)):
                return FAILED, "the read-back is incomplete", {}
            held[address] = actual
        # J-Link may answer a read inside the write session from its cache.
        if (readback.get("ok") is not True or fresh.get("state") != "verified"
                or jlink.get("verification") != "readback-verified"):
            return FAILED, "the flash was not confirmed by a read-back in a new session", held
        if jlink.get("reset") not in resets:
            return FAILED, FAIL_CODES["flash.jlink-reset-unconfirmed"], held
        if problem := held_problem(jlink, listed):
            return FAILED, problem, held
    if set(held) != set(image.sizes):
        return FAILED, "the flash was not read back completely", held
    for address, actual in held.items():
        now = file_sha256(writes[address].get("path"))
        if now is None and not writes[address]["signed"]:
            return FAILED, "an image file is gone, so the read-back cannot be checked", held
        if now not in (None, actual) or image.hashes.get(address, actual) != actual:
            return FAILED, "an image file changed during the test", held
        if previous.get(address) == actual:
            return FAILED, "this flash changed nothing, so it proves no write", held
    return OK, "", held
