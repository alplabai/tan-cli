# SPDX-License-Identifier: Apache-2.0
"""Every J-Link session of one `tan flash` run, for `data.connection` and one transcript of the whole
run (tan-cli#1693): the lists of the probes, the sessions that read, and the write. `--ram` has its own
list (`jlink_runner`), of the same shape."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from tan.commands import jlink_runner as jr
from tan.commands import jlink_transcript
from tan.core import jlink_session as js
from tan.core.core_proof import only_this_failed
from tan.core.flow_d_report import VERIFICATION_READBACK
from tan.core.jlink_ending import session_end
from tan.core.jlink_output import read, resets_on_its_own, seen_chip


@dataclass(frozen=True)
class Judged:
    """How one session ended."""

    outcome: js.Outcome
    cause: js.Cause | None
    #: another chip than the expected one answered
    identity: js.Identity | None
    #: no J-Link of this session can still run
    ended: bool


@dataclass(frozen=True)
class OwnReset:
    """J-Link connected under reset on its own in this session."""

    session: str
    #: `jlink_output.resets_on_its_own`
    counts: dict[str, int]
    #: this is a write session, or one started after it in the same entry
    write_follows: bool


def known_chip(block: Mapping[str, Any]) -> str | None:
    """The chip ID that the last check before a write read. `block`: `report["jlink"]`. Without
    `expect_dpidr`, only the halt check reads one."""
    return (block.get("idCheck") or {}).get("dpidr") or (block.get("haltCheck") or {}).get("dpidr")


def judge(
    outcome: Any, expected: str | None = None, *, direct: bool = False, on_usb: bool = True,
) -> Judged:
    """`expected`: the chip ID that the board must have. `direct`: tan started J-Link itself and no
    wrapper, for a list of the probes: the end of that program is the proof, whatever it printed.
    `on_usb`: tan has seen the probe on USB. The exit status does not count when only the last read of
    a halt check failed and `flash_read_session.execute` accepted that (tan-cli#1756)."""
    facts = read(f"{outcome.stdout}\n{outcome.stderr}")
    accepted = outcome.success and only_this_failed(outcome)
    found = js.classify(
        outcome.stdout, outcome.stderr, 0 if accepted else outcome.returncode, started=outcome.started,
        timed_out=outcome.timed_out, hung=getattr(outcome, "hung", False),
        idle=getattr(outcome, "idle", False), probe_seen=on_usb,
        problem=None if outcome.success else "J-Link failed")
    identity = js.identity_in(facts, expected)
    identity = identity if identity is js.Identity.WRONG_CHIP else None
    if identity is not None and found is js.Outcome.OK:
        found = js.Outcome.FAILED
    # `ended`: known from a session that tan never stops. Else tan has waited for or stopped every
    # program of it on this PC, and J-Link's output must show its end unless tan stopped it.
    ended = getattr(outcome, "ended", None)
    if ended is None:
        ended = getattr(outcome, "stopped", True) and (
            direct or outcome.timed_out or session_end(
                outcome.stdout, outcome.stderr, outcome.returncode, started=outcome.started).ended)
    return Judged(found, js.cause_of(found, identity), identity, ended)


#: J-Link was stopped or crashed.
_CUT = js._CRASHES | js._HANGS | {js.Outcome.TIMED_OUT, js.Outcome.JLINK_NOT_STOPPED}


@dataclass
class Sessions:
    attempts: list[js.Attempt] = field(default_factory=list)
    cause: js.Cause | None = None
    transcript_path: str | None = None
    #: the serial number of the only probe in the lists, when nothing selected one. An empty one counts.
    serial: str | None = None
    #: the serial number of the probe in the last good list, and the first chip ID that J-Link read
    #: through each probe in this run. A probe does not change its board during a run.
    probe: str = ""
    chips: dict[str, str] = field(default_factory=dict)
    #: the probes through which a chip answered although J-Link measured no power: VTref is not connected
    no_vtref: set[str] = field(default_factory=set)
    #: another probe was there in this entry: the serial numbers before and now
    swapped: tuple[str, str] | None = None
    #: what is wrong and its repair hint, from the last list of the probes that failed after a write
    #: (`flash_listing`)
    list_cause: str = ""
    #: serial number, USB path and "the only one with that number" of the probe in the last good list, and of
    #: the one in the list before the last write session
    listed_probe: tuple[str, str | None, bool | None] | None = None
    wrote_probe: tuple[str, str | None, bool | None] | None = None
    #: `other_core_plan.probe_core` of the last write
    probe_core: str = ""
    #: an earlier entry wrote, and tan did not compare that with the chip
    earlier_unproven: bool = False
    #: the report of the entry that runs now
    _report: Mapping[str, Any] = field(default_factory=dict)
    #: the transcript cannot be written, so it would not be complete
    _broken: bool = False
    #: the first row of the entry that runs now: tries and crashes count for one entry
    _first: int = 0
    #: `(row, counts)` of the sessions with an own reset since the last `take_resets`. Not in the row
    #: itself, because that is `data.connection`.
    _resets: list[tuple[int, dict[str, int]]] = field(default_factory=list)
    #: the rows of all sessions of the run in which J-Link reset the board on its own, in any way
    reset_rows: list[int] = field(default_factory=list)

    def reset_in_write(self, first: int) -> bool:
        """From row `first` on, J-Link has reset the board on its own in a write session."""
        return any(self.attempts[at].kind is js.Kind.MRAM_WRITE for at in self.reset_rows if at >= first)

    def may_have_restarted(self, first: int) -> bool:
        """The board, from row `first` on: J-Link has reset it on its own, or J-Link was stopped or crashed.
        Then the probe can restart some seconds later, and reset the board."""
        return any(at >= first for at in self.reset_rows) or any(
            row.outcome in _CUT for row in self.attempts[first:])

    def new_entry(self, report: Mapping[str, Any] | None = None) -> None:
        """`report`: of the entry that starts now."""
        if self.written_in_entry:
            block = self._report.get("jlink", {})
            compared = (block.get("verification") == VERIFICATION_READBACK
                        or block.get("freshReadback", {}).get("state") == "verified")
            if not compared and block.get("haltBeforeWrite", {}).get("written") != "nothing":
                self.earlier_unproven = True
        self._first, self.swapped, self._report = len(self.attempts), None, report or {}

    def take_resets(self) -> list[OwnReset]:
        """Those of the entry that has just ended. They are given out only once."""
        taken, self._resets = self._resets, []
        return [OwnReset(
            self.attempts[at].session, counts,
            any(a.kind is js.Kind.MRAM_WRITE and a.starts for a in self.attempts[at:]))
            for at, counts in taken]

    def chip(self, block: Mapping[str, Any]) -> str | None:
        """The chip ID that a session must read: that of the chip ID check of the entry (`block`:
        `report["jlink"]`), else the first one of the run through this probe."""
        return (block.get("idCheck") or {}).get("dpidr") or self.chips.get(self.probe)

    def add(
        self, name: str, kind: js.Kind, outcome: Any, judged: Judged, script: str,
        build_root: str | None,
    ) -> js.Attempt:
        """One start of J-Link, or one that failed."""
        found, cause = judged.outcome, judged.cause
        if not judged.ended:
            found = js.Outcome.FAILED if found is js.Outcome.OK else found
            cause = js.Cause.JLINK_NOT_STOPPED
        ran, facts = outcome.started, read(f"{outcome.stdout}\n{outcome.stderr}")
        row = self.look(name, kind, found, cause, outcome.returncode if ran else None,
                        facts.starts if ran else 0)
        if ran:
            chip = seen_chip(outcome.stdout, outcome.stderr, None)
            if chip and js.unpowered(facts):
                self.no_vtref.add(self.probe)
            if judged.identity is None and chip:
                self.chips.setdefault(self.probe, chip)
            resets = resets_on_its_own(f"{outcome.stdout}\n{outcome.stderr}", script)
            if resets["connectUnderReset"]:
                self._resets.append((len(self.attempts) - 1, resets))
            if any(resets.values()):
                self.reset_rows.append(len(self.attempts) - 1)
            self._log(row, script, outcome, build_root)
        return row

    def look(
        self, name: str, kind: js.Kind, found: js.Outcome, cause: js.Cause | None,
        returncode: int | None = None, starts: int = 0,
    ) -> js.Attempt:
        """One row. Without `starts` it is a look at the USB devices alone. A row after one of the same
        session and entry that did not end well is its next try."""
        last = next((a for a in reversed(self.attempts[self._first:]) if a.session == name), None)
        number = last.attempt + 1 if last is not None and last.outcome is not js.Outcome.OK else 1
        row = js.Attempt(name, kind, number, found, returncode, starts)
        self.attempts.append(row)
        if kind is js.Kind.MRAM_WRITE and starts:
            self.wrote_probe = self.listed_probe
        self.cause = cause
        return row

    def failed(self, cause: js.Cause | None = None) -> None:
        """The last session ended well for J-Link, but it did not do what tan needs."""
        if self.attempts and self.attempts[-1].outcome is js.Outcome.OK:
            self.attempts[-1] = replace(self.attempts[-1], outcome=js.Outcome.FAILED)
            self.cause = cause

    @property
    def listed(self) -> bool:
        """J-Link has listed the probe in this run. Without a list tan has seen no probe at all."""
        return any(a.session.startswith(js.CHECK_BEFORE) for a in self.attempts)

    @property
    def written(self) -> bool:
        """A write session of this run has started."""
        return any(a.kind is js.Kind.MRAM_WRITE and a.starts for a in self.attempts)

    @property
    def written_in_entry(self) -> bool:
        """The same, of the entry that runs now."""
        return any(a.kind is js.Kind.MRAM_WRITE and a.starts for a in self.attempts[self._first:])

    def crashes(self) -> int:
        """How often the last session crashed in a row."""
        name = self.attempts[-1].session if self.attempts else ""
        rows = [a.outcome in js._CRASHES for a in self.attempts[self._first:] if a.session == name]
        return next((n for n, crashed in enumerate(reversed(rows)) if not crashed), len(rows))

    def connection(self) -> dict[str, Any] | None:
        """`data.connection`, or `None` when this run started no J-Link."""
        return jr.connection_data(self.cause, self.attempts, self.transcript_path) if (
            self.attempts) else None

    def _log(self, row: js.Attempt, script: str, outcome: Any, build_root: str | None) -> None:
        """At once, so that it is there whatever comes next."""
        if self._broken:
            return
        again = f" (try {row.attempt})" if row.attempt > 1 else ""
        chunk = jlink_transcript.of_session(f"{row.session}{again}", script, outcome)
        try:
            if self.transcript_path is None:
                self.transcript_path = jr._create(
                    jr.transcript_file("flash-sessions", build_root), f"# tan flash\n{chunk}")
            else:
                jlink_transcript.append(self.transcript_path, chunk)
        except OSError:
            self._broken, self.transcript_path = True, None
