# SPDX-License-Identifier: Apache-2.0
"""What `tan flash` makes of the board's boot list (ATOC) before a Flow D write (tan-cli#1696):
which sectors it reads, what several reads say together, and the words and JSON for it. Pure.

`tan.commands.flash_boot_list` reads. `tan.core.atoc_decision` has the rules."""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any

from tan.core.atoc_decision import ASK, NOT_JUDGED, NOT_READABLE, NOTHING_LOST, AtocDecision, Span
from tan.core.atoc_region import AtocRegion
from tan.core.atoc_table import EMPTY, OK, UNREADABLE, AtocTable, parse_atoc
from tan.core.boot_list_report import judge, list_data
from tan.core.flow_d_report import SECTOR_BYTES, hex_addr
from tan.core.setools_scratch import AtocReport, parse_atoc_report

#: `bootList.state` as long as tan has not read the list. A dry run starts no J-Link at all.
NOT_READ = "not-read"
NOT_READ_WHY = "tan reads the boot list only right before a write, and this run did not get that far"
#: `jlink.sessionRetries[].reason`: why a session that reads the list ran again.
READ_FAILED = "the read of the boot list failed"
NO_GOOD_LIST = "the first read gave no good boot list"
#: The same for `flash.session-retried`.
RETRIES = {
    READ_FAILED: "The read of the boot list on the board failed, so tan ran the halt check again "
    "without it. Nothing was written by that.",
    NO_GOOD_LIST: "tan read the boot list on the board a second time to be sure, because the first "
    "read showed no good list. Nothing was written by that."}
#: The sessions of an entry that only read for the boot list take at most this long together, by the
#: bits on the wire. It is enough for 1.9 MiB at 4000 kHz: a long package two times, or memory that
#: no entry names, which a program of that size writes slower than tan reads it. A wrong word in the
#: list can name a package as large as the MRAM.
READ_LIMIT_S = 4.0
_MAP_END = "END of APP Package"


# ── which sectors ───────────────────────────────────────────────────────────


def sectors_in(spans: Collection[Span]) -> list[int]:
    """The addresses of all 16 KiB sectors that these ranges touch, in order."""
    return sorted({
        base for low, high in spans
        for base in range(low - low % SECTOR_BYTES, high, SECTOR_BYTES)})


def list_sectors(region: AtocRegion) -> list[int]:
    return sectors_in([(region.atoc_start, region.end)])


def ranges_of(sectors: Collection[int]) -> list[tuple[int, int]]:
    """`(address, size)`, with neighbours as one range: one J-Link command each."""
    out: list[tuple[int, int]] = []
    for base in sorted(sectors):
        if out and sum(out[-1]) == base:
            out[-1] = (out[-1][0], out[-1][1] + SECTOR_BYTES)
        else:
            out.append((base, SECTOR_BYTES))
    return out


def read_seconds(size: int, speed_khz: int) -> float:
    return size * 8 / (speed_khz * 1000)


def too_long(size: int, speed_khz: int) -> str:
    return (
        f"it would take too long to read {size} bytes at {speed_khz} kHz; tan spends at most "
        f"{READ_LIMIT_S:g} s on extra reads of a flash")


# ── what the reads say ──────────────────────────────────────────────────────


def decode(sectors: Mapping[int, bytes], region: AtocRegion) -> AtocTable:
    """The list in `sectors` (`{address: data}`): all of them from the lowest one to the end of the
    region, with nothing missing. With the damage that its checksum does not cover."""
    base = min(sectors)
    data = b"".join(sectors[at] for at in range(base, region.end, SECTOR_BYTES))
    return judge(parse_atoc(data, base, region), data, base)


def of_the_list(
    table: AtocTable, sectors: Mapping[int, bytes], region: AtocRegion,
) -> dict[int, bytes]:
    """The sectors that the list was decoded from, without any below its package and its row: there
    was no need to read those for this list."""
    low = region.atoc_start
    if table.state == OK and table.package_start is not None:
        low = min(low, table.package_start)
    return {at: data for at, data in sectors.items() if table.state != OK or at + SECTOR_BYTES > low}


def two_reads(
    first: Mapping[int, bytes], second: AtocTable, again: Mapping[int, bytes],
) -> AtocTable:
    """The list after a first read that gave no good one. `second` was decoded from `again`. A good
    second read counts: its checksum and signatures prove the content."""
    if second.state in (OK, UNREADABLE):
        return second
    if not first:
        return replace(second, reason=f"{second.reason} (tan could read it only one time)")
    if all(again.get(at) == data for at, data in first.items()):
        return second
    return AtocTable(UNREADABLE, "two reads of it gave different bytes", region=second.region)


def last_report(text: str) -> AtocReport:
    """The last block of an `app-package-map.txt`: an install collects one for each run."""
    blocks = text.split(_MAP_END)
    return parse_atoc_report(blocks[-2] if len(blocks) > 1 else text)


# ── the decision ────────────────────────────────────────────────────────────


def not_readable(why: str) -> AtocDecision:
    return AtocDecision(
        ASK, f"tan cannot prove that nothing is lost: {why}.", because=NOT_READABLE)


def without_map(decision: AtocDecision) -> AtocDecision:
    """For a package that the manifest supplies without its `app-package-map.txt`. The rules need
    the map as a second source for what is in the package, so nothing is proven without it."""
    if decision.verdict != NOTHING_LOST:
        return replace(decision, unnamed=())
    why = "there is no app-package-map.txt for the boot package that the manifest supplies"
    return replace(
        decision, verdict=ASK, because=NOT_JUDGED,
        doubts=(f"{why} (flash_args.atoc_map can name the one from its signing)",),
        sentence=f"tan cannot prove that nothing is lost: {why}. Set flash_args.atoc_map to the one "
        "from its signing.")


def in_use(spans: Collection[Span], sectors: Mapping[int, bytes]) -> bool:
    """A byte of `spans` in these sectors is not 0x00. A sector that is not there says nothing."""
    return any(
        any(sectors[base][max(low - base, 0) : max(high - base, 0)])
        for low, high in spans for base in sectors_in([(low, high)]) if base in sectors)


def unnamed_is_blank(decision: AtocDecision) -> AtocDecision:
    """`decision.unnamed` was the only reason to ask, and all of it is blank."""
    where = ", ".join(f"{hex_addr(low)}-{hex_addr(high)}" for low, high in decision.unnamed)
    swaps = "".join(f" {new} replaces {old}." for old, new in decision.replaced)
    return replace(
        decision, verdict=NOTHING_LOST, because=None, unnamed=(), doubts=(),
        sentence="Every program that the board's list names stays in the new one."
        f"{swaps} This write also covers memory that the list does not name (in the sectors at "
        f"{where}). tan read it, and it is blank.")


# ── words and JSON ──────────────────────────────────────────────────────────


def report(
    table: AtocTable, region: AtocRegion | None, decision: AtocDecision | None,
) -> dict[str, Any]:
    """`entries[].bootList`: the shape of `data.bootList` of `tan probe boot-list`, and `decision`,
    which is `None` as long as the list was not read. `question` is what tan asked or would ask, and
    `answerFrom` where the yes came from; `BootList.note_answer` fills them."""
    return {**list_data(table, region), "decision": decision and {
        "verdict": decision.verdict,
        "because": decision.because,
        "lost": list(decision.lost),
        "overwritten": list(decision.overwritten),
        "replaced": [{"old": old, "new": new} for old, new in decision.replaced],
        "notJudged": list(decision.not_judged),
        "unnamed": [{"address": hex_addr(low), "end": hex_addr(high)}
                    for low, high in decision.unnamed],
        "sentence": decision.sentence,
        "question": None, "answer": None, "answerFrom": None,
    }}


def text_line(entry_id: str, block: Mapping[str, Any] | None) -> list[str]:
    """One line for a person when the flash can cost a program or tan cannot tell, else nothing.
    Also nothing when the person saw it already: in the question, in the refusal, or in the warning
    `flash.programs-delisted`."""
    decision = (block or {}).get("decision")
    if not block or not decision or decision["verdict"] == NOTHING_LOST:
        return []
    lost, gone = decision["lost"], decision["overwritten"]
    if decision["question"]:
        silent = lost or gone or decision["answerFrom"] in (None, "terminal")
        return [] if silent else [f"{entry_id}: {decision['question']}"]
    if lost or gone:
        said = [
            *([f"The new boot list does not start these programs as before: {', '.join(lost)}."]
              if lost else []),
            *([f"The write covers the stored program of {', '.join(gone)}, which must then be "
               "flashed again."] if gone else [])]
    elif decision["because"] == NOT_READABLE:
        why = "reads as blank" if block["state"] == EMPTY else f"is not readable ({block['reason']})"
        said = ["tan cannot tell if another program no longer starts after this flash: the boot "
                f"list on the board {why}."]
    else:
        said = ["tan cannot tell if another program no longer starts after this flash. The reason "
                "is in `bootList.decision` with `--format json`."]
    return [f"{entry_id}: {' '.join(said)}"]
