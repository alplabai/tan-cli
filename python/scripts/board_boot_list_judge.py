# SPDX-License-Identifier: Apache-2.0
"""The part of the board boot list test that decides whether tan judged a list right (tan-cli#1712).

`board_boot_list_test.py` runs `tan`; this module only reads what `tan` reported and starts nothing.
What must come out is written down before the run (`Expect`). Every value that is missing, or that
this module does not know, is a problem: a wrong "good" is the worst fault of this test."""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from board_repeat_judge import (
    FAIL_CODES, FAILED, OK, Image, _address, _count, _dict, _rows, _sha256, board_ids, chip_id,
    end_problem, entries_of, file_sha256, held_problem, hidden_retries, issue_codes, issue_problem,
    jlink_left_running, left_halted, other_core_repeats, second_reads)
from board_repeat_judge import judge as judge_flash
from tan.core import dhcsr
from tan.core import flash_boot_list as core
from tan.core.atoc_decision import ASK, NOTHING_LOST
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import TYPE_APP, AtocTable
from tan.core.boot_list_report import list_data

SECTOR = 0x4000
#: The chips on which it was measured that J-Link rewrites 16 KiB. On another chip a write to the
#: area could erase memory beside it.
MEASURED = ("alif:ensemble:e8",)
METHOD = "alif_mram_jlink"
#: The error of a flash that stops because of the boot list.
STOP_CODE = "flash.atoc-replacement-unacknowledged"
#: tan wrote and compared everything, but cannot prove that the board was reset after it.
RESET_UNCONFIRMED = "flash.jlink-reset-unconfirmed"
#: tan wrote and compared everything, but the M55 that the write does not halt is halted, or may be.
LEFT_HALTED, NOT_HELD = "flash.other-core-left-halted", "flash.other-core-not-held"
#: tan found the core halted, for example by the flash before with `--no-reset`. A flash that writes nothing must
#: leave it so.
FOUND_HALTED = ("halted-before-tan", "halted-by-earlier-tan")
#: The reasons for `LEFT_HALTED` that are right without a reset. The other one: tan had no reset to send.
STAYS_HALTED = ("no-reset", *FOUND_HALTED)
#: A reason for a repeat that is right when the list is not good: tan must read such a list twice.
SECOND_READ = core.NO_GOOD_LIST
#: M55-HE after tan has stopped. No recording shows that J-Link's `exit` lets it run again.
CORE_STATES = CORE_RUNS, HALTED, NOT_JUDGED = "runs", "halted", "not judged"


@dataclass(frozen=True)
class Expect:
    """What tan must report about the list that is on the board. `None`: nothing to compare."""

    region: AtocRegion
    state: str = "ok"
    verdict: str = NOTHING_LOST
    because: str | None = None
    #: The names in `lost`, `overwritten` and `notJudged`. `None`: compared later (`names_in`).
    names: tuple[list[str], list[str], list[str]] | None = ([], [], [])
    programs: frozenset[str] | None = None  # the names of the programs in the list
    entries: tuple[dict[str, Any], ...] | None = None  # the whole list, as tan reports it
    stops: bool = False  # tan must stop before the write
    list_reason: str | None = None  # why the list is not good, in tan's words


def table_of(whole: bytes, region: AtocRegion) -> AtocTable:
    """The list in a copy of the flash memory, decoded from as many sectors as tan reads for it."""
    low = region.atoc_start
    for _ in range(2):
        table = core.decode({
            at: whole[at - region.mram_start :][:SECTOR]
            for at in range(low, region.end, SECTOR)}, region)
        if table.needed_from is None:
            break
        low = table.needed_from - table.needed_from % SECTOR
    return table


def raw_names(whole: bytes, region: AtocRegion) -> list[str]:
    """The names in a good list, from its 32-byte rows and not through tan's decoder."""
    header = struct.unpack_from("<I", whole, region.end - region.mram_start - 12)[0]
    at = header - region.mram_start
    count = struct.unpack_from("<H", whole, at + 10)[0]
    return [whole[at + 0x20 * n + 20 :][:8].rstrip(b"\0").decode("ascii")
            for n in range(1, count + 1)]


def linux_in(whole: bytes, region: AtocRegion) -> list[str]:
    """The programs for the Linux cores (A32_0 and A32_1) in a good list."""
    return [name for name, e in zip(raw_names(whole, region), table_of(whole, region).entries,
                                    strict=True) if e.type == TYPE_APP and e.flags & 0xF < 2]


def names_in(before: bytes, after: bytes, image: Image,
             region: AtocRegion) -> tuple[list[str], list[str], list[str]]:
    """The names that tan must report as lost, overwritten and not judged when `image` replaces the
    list in `before` with the one in `after`. The two lists have only DEVICE in common, so every
    program is lost. DEVICE is lost when its content changed, not judged when only its keys did."""
    old, new = table_of(before, region), table_of(after, region)
    kept = {n: e for n, e in zip(raw_names(after, region), new.entries, strict=True)}
    lost, overwritten, not_judged = [], [], []
    for name, entry in zip(raw_names(before, region), old.entries, strict=True):
        then = kept.get(name)
        if then is None or (entry.signed_hash, entry.size) != (then.signed_hash, then.size):
            lost.append(name)
            if any(at < entry.image_end and entry.image_address < at + size
                   for at, size in image.sizes.items()):
                overwritten.append(name)
        elif entry.key_chain_hash != then.key_chain_hash:
            not_judged.append(name)
    return lost, overwritten, not_judged


def list_problem(envelope: Any, want: Expect, wrote: bool) -> str | None:
    """Why `entries[].bootList` is not what it must be, or `None`. `wrote`: tan did not stop."""
    if wrote == want.stops:
        return ("tan did not stop because of the boot list" if wrote
                else "tan stopped, but it had no reason to ask")
    rows = [e for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    if len(rows) != 1:
        return "tan did not report exactly one flash"
    block = _dict(rows[0].get("bootList"))
    decision, region = _dict(block.get("decision")), _dict(block.get("region"))
    verdict, state = decision.get("verdict"), block.get("state")
    if verdict == NOTHING_LOST and want.verdict != NOTHING_LOST:
        return "WRONG `nothing-lost`: a program is lost, or the list is not good"
    if (_address(region.get("address")), _address(region.get("end"))) != (
            want.region.atoc_start, want.region.end):
        return "tan did not read the list at the place that this test uses"
    if state != want.state:
        return f"the state of the list is `{_word(state)}`, not `{want.state}`"
    if want.list_reason is not None and block.get("reason") != want.list_reason:
        return f"tan does not say about the list: {want.list_reason}"
    if verdict != want.verdict:
        return f"the decision is `{_word(verdict)}`, not `{want.verdict}`"
    if "because" not in decision or decision["because"] != want.because:
        return f"the reason is `{_word(decision.get('because'))}`, not `{want.because}`"
    entries = _rows(block.get("entries"))
    names = [decision.get(key) for key in ("lost", "overwritten", "notJudged")]
    if entries is None or not all(
            isinstance(v, list) and all(isinstance(n, str) for n in v) for v in names):
        return "the entries of the list or the names of the lost programs are missing"
    if want.entries is not None and entries != list(want.entries):
        return "the entries are not those of the list on the board"
    if want.programs is not None and sorted(want.programs) != sorted(
            str(e.get("name")) for e in entries if e.get("kind") == "program"):
        return "the programs in the list are not those that the flash before wrote"
    if want.names is not None and [*map(sorted, names)] != [*map(sorted, want.names)]:
        return "tan did not name exactly the programs that are lost, overwritten or not judged"
    return None


def _word(value: Any) -> str:
    """For a public text: a word of tan, never another text."""
    known = {NOTHING_LOST, ASK, "ok", "empty", "damaged", "unknown-format", "unreadable",
             "not-read", "lost", "not-readable", "not-judged"}
    return value if isinstance(value, str) and value in known else "missing or unknown"


def reset_problem(envelope: Any) -> str | None:
    """The fault of a flash whose own reset tan could not confirm, or did not see at the other Cortex-M55. The
    bytes can still be proven."""
    unsure = RESET_UNCONFIRMED in issue_codes(envelope) or any(
        _dict(e.get("jlink")).get("reset") == "unconfirmed" for e in entries_of(envelope) or [])
    if unsure:
        return FAIL_CODES[RESET_UNCONFIRMED]
    if LEFT_HALTED in issue_codes(envelope) or left_halted(envelope):
        return FAIL_CODES[LEFT_HALTED]
    # Only a flash of both programs has tan's own reset, so its boot list starts one on each core.
    silent = any(_dict(_dict(e.get("jlink")).get("otherCore")).get("silentAfterReset") is True
                 for e in entries_of(envelope) or [])
    return "the other Cortex-M55 did not answer after the reset, but the list starts a program on it" if (
        silent) else None


def stop_problem(envelope: Any, halted: bool) -> str | None:
    """The fault of a flash that stopped before its write, and did not let the other Cortex-M55 go on that it
    had halted itself. `halted`: see `other_core_problem`."""
    left = left_halted(envelope)
    if any(why not in FOUND_HALTED for why in left):
        return "the other Cortex-M55 may still be halted after tan had stopped"
    return ("tan says that an earlier tan had halted the other Cortex-M55, but the flash before had not"
            if "halted-by-earlier-tan" in left and not halted else None)


def other_core_problem(envelope: Any, wrote: bool, resets: bool, halted: bool) -> tuple[str | None, bool]:
    """The fault of how a flash left the other Cortex-M55, and whether it left it halted. `halted`: the flash
    before it in this run did."""
    problem = reset_problem(envelope) if resets else None
    if not wrote:
        problem = stop_problem(envelope, halted)
    return problem or end_problem(envelope, wrote), bool(left_halted(envelope))


def _expected(envelope: Any, resets: bool) -> set[str]:
    """The warnings about the other Cortex-M55 that are right here. After a flash without a reset it stays
    halted. After one with a reset `reset_problem` judges it. And where the list on the board is not good, tan
    cannot know whether it starts a program on a core that does not answer."""
    blocks = [_dict(e.get("jlink")) for e in entries_of(envelope) or [] if e.get("status") != "skipped"]
    out = set()
    if resets or all(why in STAYS_HALTED for why in left_halted(envelope)):
        out.add(LEFT_HALTED)
    if (not any(held_problem(b, (False, None)) for b in blocks)
            and any(_dict(b.get("otherCore")).get("state") == "not-held" for b in blocks)):
        out.add(NOT_HELD)
    return out


def may_have_written(envelope: Any) -> bool:
    """For a flash that is not good: only what tan says in its result can rule out a write."""
    entries = entries_of(envelope)
    if entries is None:
        return True
    halts = [(_dict(e.get("jlink")), _dict(_dict(e.get("jlink")).get("haltBeforeWrite")))
             for e in entries]
    return any(halt.get("written", "" if "backup" in block or halt else "nothing") != "nothing"
               for block, halt in halts)


def judge(code: int, envelope: Any, image: Image, want: Expect | None,
          resets: bool) -> tuple[str, str, dict[int, str]]:
    """`(result, reason, what the flash now holds)`: did this flash write what it had to, or stop
    before the write? Not good means that nobody knows what the board holds. A stop or a write that
    was not `want`ed is good here, as the memory is known: `list_problem` finds that fault. So is a
    good write after which tan's own reset was not confirmed: see `reset_problem`."""
    if _rows(_dict(envelope).get("issues")) is not None:
        right = _expected(envelope, resets) | ({RESET_UNCONFIRMED} if resets else set())
        envelope = {**envelope, "issues": [i for i in envelope["issues"] if i.get("code") not in right]}
    entries = entries_of(envelope) or []
    blocks = [_dict(e.get("jlink")) for e in entries if e.get("status") != "skipped"]
    if want is not None and STOP_CODE in issue_codes(envelope, "error"):
        errors = set(issue_codes(envelope, "error"))
        if (code != 1 or _dict(envelope).get("command") != "flash" or errors != {STOP_CODE}
                or _dict(envelope).get("ok") is not False or jlink_left_running(envelope)):
            return FAILED, "tan stopped because of the boot list, but not only because of it", {}
        if not blocks or any("backup" in b or _dict(
                b.get("haltBeforeWrite")).get("written", "nothing") != "nothing" for b in blocks):
            return FAILED, "tan stopped, but not before the write", {}
        return OK, "", {}
    found = judge_flash("flash", code, envelope, image, {}, "",
                        ("pin-reset", "booted", "unconfirmed") if resets else ("not-sent",),
                        (False, None), may_stay=True)
    if found[0] == OK and any(
            chip_id(_dict(b.get("idCheck")).get("dpidr")) is None for b in blocks):
        return FAILED, "tan did not check the chip ID before the write", found[2]
    return found


def judge_dump(
    code: int, envelope: Any, address: int, size: int, path: Path,
) -> tuple[str, str, dict[int, str]]:
    """The same for `tan probe dump`."""
    data = _dict(_dict(envelope).get("data"))
    dump = _dict(data.get("dump"))
    if (code != 0 or _dict(envelope).get("ok") is not True or envelope.get("command") != "probe"
            or data.get("verb") != "dump" or issue_problem(envelope)
            or jlink_left_running(envelope)):
        return FAILED, "the flash memory could not be read back", {}
    if _dict(data.get("halt")).get("halted") is not True:
        return FAILED, "the core was not halted for the read-back", {}
    if (_address(dump.get("address")) != address or _count(dump.get("length")) != size
            or not path.is_file() or path.stat().st_size != size
            or _sha256(dump.get("sha256")) != file_sha256(path)):
        return FAILED, "the read-back is incomplete", {}
    if board_ids("dump", envelope)["chip"] is None:
        return FAILED, "tan reported success but no chip ID", {}
    return OK, "", {}


def judge_core(code: int, envelope: Any) -> tuple[str, str, dict[int, str]]:
    """The same for `tan probe read` of DHCSR, which halts and resets nothing. The third part is the
    word that was read."""
    data = _dict(_dict(envelope).get("data"))
    read = _dict(data.get("read"))
    words = read.get("data")
    if (code != 0 or _dict(envelope).get("ok") is not True or envelope.get("command") != "probe"
            or data.get("verb") != "read" or issue_problem(envelope)
            or jlink_left_running(envelope) or board_ids("dump", envelope)["chip"] is None
            or _address(read.get("address")) != int(dhcsr.ADDRESS, 16)
            or not isinstance(words, list) or len(words) != 1 or _address(words[0]) is None):
        return FAILED, "the state of the core could not be read", {}
    return OK, "", {int(dhcsr.ADDRESS, 16): words[0]}


def core_state(word: int) -> str:
    """What a DHCSR word that was read without a halt says about the core."""
    if word == dhcsr.NO_ANSWER or not word & dhcsr.C_DEBUGEN or word & dhcsr.S_LOCKUP:
        return NOT_JUDGED
    return HALTED if word & dhcsr.S_HALT else CORE_RUNS


def judge_reset(code: int, envelope: Any) -> tuple[str, str, dict[int, str]]:
    """The same for `tan reset`."""
    if (code != 0 or _dict(envelope).get("ok") is not True or envelope.get("command") != "reset"
            or issue_problem(envelope) or jlink_left_running(envelope)):
        return FAILED, "tan could not reset the board", {}
    return OK, "", {}


def flash_retries(envelope: Any, state: str, by_wrapper: int = 0) -> int | None:
    """How often a J-Link session was repeated in one flash, or `None` when that is not known.

    `data.connection.attempts` lists the sessions. `state`: that of the list on the board. The second
    read of a list that is not good is no hidden retry: tan must do it. Both reads ended well, so only
    `sessionRetries` shows it. What tan says about an entry must fit to the list."""
    again = named = 0
    for entry in entries_of(envelope) or []:
        if entry.get("status") == "skipped":
            continue
        block = _dict(entry.get("jlink"))
        rows = _rows(block.get("sessionRetries", []))
        tries = _count(_dict(block.get("haltCheck")).get("tries"))
        if rows is None or tries is None:
            return None
        again += sum(r.get("reason") == SECOND_READ for r in rows)
        named += max(tries - 1, "oldDataRetry" in block)
    connection = _dict(_dict(_dict(envelope).get("data")).get("connection"))
    wrote = any(r.get("kind") == "mram-write" for r in _rows(connection.get("attempts")) or [])
    count = hidden_retries("flash" if wrote else "stopped flash", envelope, by_wrapper, again)
    if count is None or count - (second_reads(envelope) or 0) - (other_core_repeats(envelope) or 0) < named:
        return None
    return count + again - (again > 0 and state != "ok")


# ── what a flash must have left on the board ────────────────────────────────


@dataclass
class Memory:
    """The flash memory as it must be now. `signed`: `(address, bytes, SHA-256)` of the boot lists
    that tan signed itself: only their hashes are known until they are read back."""

    start: int
    data: bytearray
    signed: list[tuple[int, int, str]]

    def wrote(self, image: Image, held: dict[int, str]) -> None:
        paths = {int(r["address"], 16): r.get("path") for r in image.rows}
        for address, digest in held.items():
            size = image.sizes[address]
            if file_sha256(paths[address]) == digest:
                self.put(address, Path(paths[address]).read_bytes())
            else:
                self.signed.append((address, size, digest))

    def put(self, address: int, data: bytes) -> None:
        end = address + len(data)
        self.data[address - self.start : end - self.start] = data
        self.signed = [s for s in self.signed if not (address <= s[0] and s[0] + s[1] <= end)]

    def differing(self, read: bytes) -> list[int]:
        """The sectors in which the memory that was read is not the expected one."""
        want, wrong = bytearray(self.data), []
        if self.signed:
            address, size, digest = self.signed[-1]
            low = min(s[0] for s in self.signed)
            at = slice(low - self.start, address - self.start + size)
            want[at] = read[at]
            if hashlib.sha256(read[address - self.start :][:size]).hexdigest() != digest:
                wrong = core.sectors_in([(address, address + size)])
        return sorted({*wrong, *(self.start + at for at in range(0, len(want), SECTOR)
                                 if want[at : at + SECTOR] != read[at : at + SECTOR])})

    def accept(self, read: bytes) -> bool:
        """`read` had no differing sector, so every byte is known. `False`: except an old list."""
        whole = not self.signed or min(s[0] for s in self.signed) == self.signed[-1][0]
        self.data, self.signed = bytearray(read), []
        return whole


def shape_problem(low: int, high: int, region: AtocRegion) -> str | None:
    """Why `[low, high)` can never be the area for the made-up lists, or `None`."""
    if low % SECTOR or high % SECTOR or high - low < 3 * SECTOR:
        return "the area must be whole 16 KiB sectors, and at least three of them"
    if low < region.mram_start or high > region.atoc_start:
        return "the area is not inside the flash memory below the boot list"
    return None


def area_problem(
    low: int, high: int, whole: bytes, region: AtocRegion, content: bytes | None,
) -> str | None:
    """Why nothing may be written to `[low, high)` on this board, or `None`. `whole`: the flash
    memory as it was read. `content`: what the user says is there, instead of blank memory."""
    table = table_of(whole, region)
    if table.state != "ok" or table.package_start is None:
        return "the boot list on the board is not good, so nobody can tell which memory is free"
    named = [(e.image_address, e.image_end) for e in table.entries]
    named.append((table.package_start, region.end))
    if any(start < high and low < end for start, end in named):
        return "the boot list on the board names something in this area"
    there = whole[low - region.mram_start : high - region.mram_start]
    if content is not None:
        return None if there == content else "the area does not hold what the given file has"
    return None if there in (bytes(len(there)), b"\xff" * len(there)) else "the area is not blank"


def with_state(want: Expect, whole: bytes) -> Expect:
    """`want` with the entries that the list in `whole` has. Their names do not come from tan."""
    entries = list_data(table_of(whole, want.region), want.region)["entries"]
    if want.state == "ok":
        entries = [{**e, "name": name} for e, name in zip(
            entries, raw_names(whole, want.region), strict=True)]
    return replace(want, entries=tuple(entries))
