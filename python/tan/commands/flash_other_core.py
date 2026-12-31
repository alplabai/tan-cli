# SPDX-License-Identifier: Apache-2.0
"""Flow D and `--raw` hold the M55 that J-Link does not halt for the write (tan-cli#1825): a program on it
could restart the chip in the middle of the write. Only on the Ensemble E8, where both debug ports are proven.

`tan.core.other_core` has the scripts and reads their answers, `other_core_plan` decides. The order here:

1. `hold`, before the first halt check: READ until `settle` knows the port, then HOLD. So everything that tan
   reads of the old data comes after it, and the other core cannot change that data any more either.
2. `check`, directly before the record is saved: the READ that proves that the core is still halted. **No write
   session starts without it after a HOLD.** A restart of the chip in between shows in it, too. In a second
   write round only this READ is repeated, with no new HOLD. When the flash device names no core, only the halt
   check shows which one J-Link halts, so `check` then also does step 1, and the halt check once more. The write
   session can still take another core, so tan never says `held` then.
3. `let_go`, while the user types an answer. After that, `hold` starts again.
4. `finish`, at the end of the entry, when all its other sessions are over. After a reset, one READ says whether
   the reset has reached the core, and whether it runs. Then: nothing more, RELEASE, or the core stays halted and
   the user hears it (`notes`). **No RELEASE after a write without the mark of a reset, and none without a write
   when the core was halted before this command.** When a signal or an exception ends tan, a session starts only
   for the RELEASE of a core that this command has halted, and only when nothing was written. Else
   `flash_stopped` says that the core may be halted, and the note of `other_core_notes` tells the next command.

A session of these is repeated only when J-Link provably had not reached the board (`flash_read_session`)."""
from __future__ import annotations

import contextlib
import os
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from tan.commands import core_sizes, flash_jlink, flash_stopped, jlink_notes, other_core_notes
from tan.commands import flash_cmd as fc
from tan.commands import flash_read_session as read_session
from tan.commands import jlink_runner as jr
from tan.commands.flash_old_records import Refused, may_be_open
from tan.core import ap_access as ap
from tan.core import core_proof
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core import other_core as core
from tan.core import other_core_board as board
from tan.core import other_core_messages as words
from tan.core import other_core_plan as plan_
from tan.core import probe_plan as pp
from tan.core.atoc_table import AtocTable
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_read_script import Only
from tan.core.other_core_plan import Held, Next
from tan.core.ram_run import E8_SILICON, PROVEN_PORTS
from tan.envelope import Issue

NOT_STOPPED = "flash.other-core-not-stopped"
#: The names of the sessions in `data.connection`.
READ, HOLD, RELEASE = "other core check", "other core halt", "other core release"


def has_ports(ctx: Any) -> bool:
    """Both debug ports are proven on this chip."""
    from tan.commands.flash_sector_guard import size_measured

    return size_measured(ctx)


def _dtcm_kb(ctx: Any, name: str) -> float:
    """From the SDK, or what was measured on an E8."""
    return core_sizes.from_sdk(ctx.sdk_root, ctx.sku).get(name) or core_proof.size_kb(pp.AEN_DTCMCR[name]) or 0


def port_of(ctx: Any, halts: str | None) -> core.Port | None:
    """The debug port of the M55 that is not `halts`, the one that J-Link halts for the write."""
    if halts is None or not has_ports(ctx):
        return None
    other = plan_.writes_with(halts)
    return core.Port(other, PROVEN_PORTS[E8_SILICON][other], _dtcm_kb(ctx, other))


class OtherCore:
    """For one entry. `guard`: its `SectorGuard`."""

    def __init__(self, guard: Any) -> None:
        self._guard, self._ctx = guard, guard.ctx
        self._port: core.Port | None = None
        self._plan: FlashPlan | None = None
        self._words = messages.FLOW_D
        #: the flash device names no core
        self._not_named = False
        #: HOLD counts for what tan reads now
        self._holding = False
        #: the note of this entry
        self._note: Path | None = None
        #: no HOLD in this entry any more: tan writes with the core as it is
        self._as_it_is = False
        #: HOLD was sent, and nothing shows that the core goes on
        self._may_be_halted = False
        self._halted_before = self._by_tan = False
        #: the same, but a reset of the board was sent since then (`plan_.Facts.by_tan_once`)
        self._by_tan_once = False
        #: the first row of `Sessions.attempts` after the last HOLD, or after the last proof that it is held
        self._since = 0
        #: J-Link reported a good write, and nothing speaks against it
        self.good = False

    # ── before the write ────────────────────────────────────────────────────

    def hold(self, plan: FlashPlan, wording: messages.Wording = messages.FLOW_D) -> None:
        """Before a halt check. Raises `Refused`: then no write session may start."""
        from tan.commands import flash_write_guard as write_guard

        if self._holding or self._as_it_is:
            return
        self._plan, self._words = plan, wording
        named = core_proof.of_device(write_guard._device(plan))
        self._port = self._port or port_of(self._ctx, named)
        if self._port is not None:
            self._hold(self._port)
        elif named is None and has_ports(self._ctx):
            self._not_named = True
        else:
            self._as_it_is = True
            self._show(state=Held.NOT_KNOWN)

    def _hold_late(self) -> None:
        """The flash device names no core, so the halt check had to show first which one J-Link halts. What tan
        has read before this HOLD can have changed since then: the write session compares it before it writes.
        J-Link looks for a core again in each session, and the sessions here can have woken the other one. So
        one more halt check follows, and `check` wants the same core in it."""
        self._port = port_of(self._ctx, self._halted_by_jlink())
        if self._port is None:
            self._as_it_is = True
            self._show(state=Held.NOT_HELD, reason=plan_.CORE_NOT_KNOWN)
            return
        self._hold(self._port)
        if self._holding:
            self._halt_check_again()

    def _halt_check_again(self) -> None:
        from tan.commands import flash_write_guard as write_guard

        guard = self._guard
        assert self._plan is not None
        refusal = write_guard.check_halt(
            self._plan, self._ctx, guard.probe, guard.jlink_exe, guard.entry_id, guard.report, self._words)
        if refusal is not None:
            raise Refused(None, refusal, write_guard.probe_code(self._jlink().get("haltCheck", {})))

    def _halted_by_jlink(self) -> str | None:
        """By its DTCM size in the last halt check."""
        size = (self._jlink().get("haltCheck", {}).get("coreProof") or {}).get("dtcmKb")
        fits = [name for name in core_proof.CORES if size is not None and _dtcm_kb(self._ctx, name) == size]
        return fits[0] if len(fits) == 1 else None

    def _hold(self, port: core.Port) -> None:
        self._show(core=port.core, port=f"0x{port.address:08X}")

        def once(tries: int) -> tuple[Next, core.Result, int]:
            look, holds = self._look(port), self._block()["tries"]
            if (step := plan_.before_hold(look, holds)) is not Next.HOLD:
                return step, look, tries - 1
            self._starts(port, look)
            result = self._session(HOLD, core.hold_steps(port), core.judge_hold, Only.HALTS)
            self._show(tries=holds + 1)
            return plan_.after_hold(result, tries), result, tries

        step, result, tries = jr.tried(
            Only.HALTS, once, lambda last: js.Again.NO_HALT if last[0] is Next.AGAIN else None)
        if step is not Next.GO_ON:
            self._not_stopped(result, tries)
        elif result.state is core.State.HALT_TAKEN:
            self._holding = True
        else:
            self._as_it_is = True
            self._show(state=Held.NOT_HELD, reason=str(result.found))

    def check(self, table: AtocTable | None = None) -> None:
        """Directly before the record of the write is saved. `table`: the boot list of the board."""
        if self._not_named and not (self._holding or self._as_it_is):
            self._hold_late()
        port, self._ctx.sessions.probe_core = self._port, plan_.probe_core(self._jlink())
        if port is None:
            return
        self._show(startedByList=plan_.starts_it(port.core, plan_.started(table)))
        if not self._holding:
            return
        halts = self._halted_by_jlink()
        if halts == port.core or self._not_named and halts is None:
            # `flash.other-core-halted`: nothing halts the core that the device names.
            self._holding = False
            if self._not_named:
                self._refuse(plan_.CORE_NOT_KNOWN, words.other_core_now(self._words.nothing, port.core))
            else:
                self._refuse(plan_.JLINK_HALTS_IT, words.jlink_halts_it(
                    self._words.nothing, port.core, plan_.writes_with(port.core)))
            self._show(state=Held.NOT_HELD)
            return
        result = self._session(READ, core.read_steps(port), core.judge_held)
        if plan_.after_check(result) is Next.GO_ON:
            if self._not_named:  # the write session looks for a core once more, and does not say which it took
                self._show(state=Held.NOT_HELD, reason=plan_.CORE_NOT_KNOWN)
            else:
                self._show(state=Held.HELD)
            self._since = len(self._ctx.sessions.attempts)
            return
        self._holding = False
        self._not_stopped(result, 0)

    def _look(self, port: core.Port) -> core.Result:
        looks: list[core.Result] = []

        def once(_tries: int) -> core.Result | None:
            looks.append(self._session(READ, core.read_steps(port), core.judge_read))
            return core.settle(looks)

        found = jr.tried(
            Only.READS, once, lambda settled: js.Again.NO_STATE if settled is None else None)
        return found or core.Result(core.State.NOT_PROVEN, "the looks at the port do not agree")

    def _starts(self, port: core.Port, look: core.Result) -> None:
        """Before HOLD: from now on the core may be halted."""
        names, first = jlink_notes.probe_names(self._guard.probe), not self._may_be_halted
        if first:
            self._halted_before = plan_.was_halted(look)
            self._by_tan = other_core_notes.by_tan(names, port.core)
            self._by_tan_once = other_core_notes.by_tan(names, port.core, after_reset=True)
        # Also for a core that was halted already: after a failed write nothing may free it, and after SIGKILL the
        # next command must say so.
        self._note = other_core_notes.halted(
            names, port.core, self._note, self._halted_before and not self._by_tan) or self._note
        self._may_be_halted, self._since = True, len(self._ctx.sessions.attempts)
        _step, before = plan_.at_end(plan_.Facts(
            plan_.Write.NOTHING, halted_before=self._halted_before, by_tan=self._by_tan))
        flash_stopped.halts(port.core, self._earlier_open(), before, first)

    def _not_stopped(self, result: core.Result, tries: int) -> None:
        port, why = self._port, result.reason or "no reason"
        assert port is not None
        if result.found is board.Port.OTHER_SIZE and not self._may_be_halted:
            self._refuse(why, words.other_size(self._words.nothing, port.core, why))
        else:
            self._refuse(why, words.not_stopped(self._words.nothing, port.core, why, tries))

    def _refuse(self, reason: str, text: str) -> None:
        """Refuses the write, but not the repair of an earlier one: then it returns."""
        self._show(state=Held.NOT_STOPPED, reason=reason)
        self._as_it_is = True
        if self._earlier_open():
            return
        self._ctx.sessions.failed()
        self._ctx.stopped_by.append((self._guard.entry_id, messages.STOP_NO_HALT))
        raise Refused(NOT_STOPPED, text)

    # ── the end ─────────────────────────────────────────────────────────────

    def let_go(self) -> None:
        """While tan waits for an answer of the user, before anything was written. A core that was halted before
        this command stays halted."""
        if not self._may_be_halted or self._as_it_is:
            return
        end, _why = plan_.at_end(self._facts())
        if end is plan_.End.RELEASE and self._release() is None:
            self._goes_on()
        self._holding = False

    def finish(self, failed: Any, *_error: Any) -> None:
        """`ExitStack.push`. After an exception or a signal a session starts only to give the core back
        (`_ends_early`). Else tan ends, and says that the core may be halted. A signal says it itself
        (`flash_stopped.run`)."""
        if not self._may_be_halted:
            if failed is None and self._as_it_is and self._block()["reason"] == core.Found.SILENT:
                self._reset_without_hold()
            return
        try:
            if failed is None:
                self._end()
                return
            if flash_stopped.nothing_since_halt():
                self._ends_early()
            if self._may_be_halted and not issubclass(failed, (KeyboardInterrupt, SystemExit)):
                flash_stopped.say_still_held()
        except Exception:
            flash_stopped.say_still_held()
            raise

    def _reset_without_hold(self) -> None:
        """The port gave no answer, so tan sent no HOLD. After a good write a confirmed reset counts for the notes of
        earlier tans like `tan reset`. Else each later flash says them again."""
        facts = self._facts()
        if (facts.write is plan_.Write.GOOD and facts.reset_sent and self._jlink().get("reset") != "unconfirmed"
                and facts.reachable and not facts.earlier_open):
            other_core_notes.reset_sent(jlink_notes.probe_names(self._guard.probe))

    def _ends_early(self) -> None:
        """Nothing was written since the first HOLD. tan lets go on what this command has halted, as at the end of
        an entry, but not while a J-Link of this run may still use the probe. A second signal ends that."""
        guard, names = self._guard, jlink_notes.probe_names(self._guard.probe)
        with contextlib.suppress(Exception):  # the first error must reach the user
            end, _why = plan_.at_end(replace(self._facts(), write=plan_.Write.NOTHING))
            if end is not plan_.End.RELEASE:
                other_core_notes.put_back(names, self._note, self._earlier_open(), False)
            elif jlink_notes.still_run(guard.probe, guard.jlink_exe) is None:
                flash_stopped.say(words.lets_go(self._block()["core"]))
                if self._release() is None:
                    self._goes_on()

    def _end(self) -> None:
        not_proven = self._not_named and self._block()["reason"] == plan_.CORE_NOT_KNOWN
        if (plan_.is_held(self._jlink()) or not_proven) and self._ctx.sessions.reset_in_write(self._since):
            self._show(state=Held.NOT_HELD, reason=plan_.RESET_IN_WRITE)
        facts, names = self._facts(), jlink_notes.probe_names(self._guard.probe)
        end, why = plan_.at_end(facts)
        if end is plan_.End.LOOK:
            end, why = self._after_reset(facts)
        elif end is plan_.End.RELEASE:
            why = self._release()
            end = plan_.End.RUNS if why is None else plan_.End.UNKNOWN
        if why in plan_.OF_THIS_BOARD and messages.STOP_CHIP in [stop for _e, stop in self._ctx.stopped_by]:
            end, why = plan_.End.UNKNOWN, plan_.Why.ANOTHER_CHIP
        if end is plan_.End.RUNS:
            self._goes_on()
        elif end is plan_.End.SILENT:
            self._show(silentAfterReset=True)
            other_core_notes.reset_sent(names, self._note)
            flash_stopped.other_core(None)
        else:
            self._show(released=False if end is plan_.End.STAYS else None,
                       stayedHalted=end is plan_.End.STAYS)
        other_core_notes.put_back(
            names, self._note, facts.write is plan_.Write.UNSURE or facts.earlier_open,
            facts.write is plan_.Write.GOOD)
        if why is not None:
            self._show(leftHalted=str(why))
            flash_stopped.other_core(
                self._block()["core"], why not in plan_.RESET_IS_SAFE or facts.earlier_open,
                why if why is plan_.Why.BY_EARLIER_TAN else None)

    def _facts(self) -> plan_.Facts:
        from tan.commands.flash_sector_guard import jlink_may_run

        jlink, guard, stops = self._jlink(), self._guard, [why for _e, why in self._ctx.stopped_by]
        #: Without the block, only `flash_stopped` knows whether a write has started.
        without = {"written": "nothing"} if flash_stopped.nothing_since_halt() else {}
        wrote = jlink.get("haltBeforeWrite", without).get("written")
        #: "unconfirmed" after a failed write: nobody knows whether the reset was sent.
        reset = jlink.get("reset")
        return plan_.Facts(
            write=plan_.Write.NOTHING if wrote == "nothing" else (
                plan_.Write.GOOD if self.good else plan_.Write.UNSURE),
            reset_sent=reset == "pin-reset" or "resetConfirmedBy" in jlink
            or (jlink.get("failedWrite") or {}).get("reset") == "sent" or self.good and reset == "unconfirmed",
            reachable=not (
                jlink_may_run(self._ctx) or messages.STOP_CHIP in stops
                or messages.STOP_SIGNAL in stops and wrote != "nothing"
                or guard.probe is not None and guard.probe.tripped
                or guard.record is not None and guard.record.jlink_may_run),
            halted_before=self._halted_before, by_tan=self._by_tan, by_tan_once=self._by_tan_once,
            earlier_open=self._earlier_open(),
            restarted=reset == "unconfirmed" or jlink_may_run(self._ctx)
            or self._not_named and wrote != "nothing"  # those sessions could take this core, and let it go on
            or self._ctx.sessions.may_have_restarted(self._since),
            starts_nothing=self._port is not None and guard.boot_list is not None
            and plan_.starts_nothing(self._port.core, guard.boot_list.new))

    def _after_reset(self, facts: plan_.Facts) -> tuple[plan_.End, plan_.Why | None]:
        """The first READ after the reset says whether it has reached the core, and whether that runs. No session
        before it may read DHCSR of this core (`other_core_board.RESET_MARK`). When the reset has reached the
        core, but it is still halted: RELEASE, and one more READ."""
        port = self._port
        assert port is not None
        looks: list[core.Result] = []

        def look() -> core.Result:
            return self._session(READ, core.read_steps(port), core.judge_end)

        def once(_tries: int) -> core.Result | None:
            looks.append(look())
            return core.settle_end(looks) if facts.may_be_silent else looks[0]

        try:
            now = jr.tried(Only.READS, once, lambda found: js.Again.NO_STATE if found is None else None)
            assert now is not None
            # A reset by J-Link itself in the write session sets the mark, too, and came before the end of the write.
            end, why = plan_.at_end(
                facts, now.state, now.was_reset and not self._ctx.sessions.reset_in_write(self._since))
            if end is plan_.End.RELEASE:
                freed = self._session(RELEASE, core.release_steps(port), core.judge_release, Only.HALTS)
                if freed.state is core.State.FREE and look().state is core.State.FREE:
                    return plan_.End.RUNS, None
                self._ctx.sessions.failed()
                return plan_.End.UNKNOWN, plan_.Why.RELEASE_FAILED
        except (Refused, OSError):
            return plan_.at_end(facts, core.State.NOT_PROVEN)
        if now.state is core.State.NOT_PROVEN:
            self._ctx.sessions.failed()
        return end, why

    def _release(self) -> plan_.Why | None:
        """`None`: the core goes on. RELEASE writes, so a READ must first prove that this core is held."""
        port = self._port
        assert port is not None
        try:
            held = self._session(READ, core.read_steps(port), core.judge_held)
            if held.state is core.State.HELD:
                held = self._session(RELEASE, core.release_steps(port), core.judge_release, Only.HALTS)
        except (Refused, OSError):
            return plan_.Why.NO_SESSION
        if held.state is not core.State.FREE:
            self._ctx.sessions.failed()
            return plan_.Why.RELEASE_FAILED
        return None

    def _goes_on(self) -> None:
        self._may_be_halted = self._holding = False
        self._show(released=True)
        other_core_notes.clear(jlink_notes.probe_names(self._guard.probe), self._note)
        flash_stopped.other_core(None)

    # ── one session ─────────────────────────────────────────────────────────

    def _session(
        self, name: str, steps: Sequence[ap.Step], judge: Any, only: Only = Only.READS,
    ) -> core.Result:
        """Raises `Refused` when it does not count for this board, or J-Link may still run."""
        from tan.commands import flash_write_guard as write_guard

        guard, ctx, jlink = self._guard, self._ctx, self._jlink()
        probe, exe = guard.probe, guard.jlink_exe
        script = ap.script([*self._chooses_probe(), *core.HEAD], steps)
        argv = [os.path.basename(exe or "JLinkExe"), "-ExitOnError", "1", "-NoGui", "1", "-CommanderScript"]

        def run() -> Any:
            if exe is None:
                return fc._Outcome(False, stderr=fc._NO_TRUSTED_JLINK, captured=True, started=False)
            if probe is not None and (
                    refusal := fc._probe_guard_refusal(probe, exe, None, ctx.workspace)) is not None:
                return fc._Outcome(False, stderr=refusal, captured=True, started=False)
            return flash_jlink.run(
                argv, script, board.LIMIT_S, exe, probe, ctx.workspace, only=only)

        outcome = read_session.or_not_started(lambda: read_session.repeated(
            run, name, script, ctx, guard.entry_id, jlink, probe, only=only), name, script, ctx)
        if probe is not None and probe.tripped:
            raise Refused(None, probe.tripped)
        log = fc._save_session_log(ctx, guard.entry_id, name.replace(" ", "-"), script, outcome)
        if not write_guard.ended(outcome, ctx, guard.entry_id):
            raise Refused(None, messages.check_unfinished(
                self._words, name, log.get("transcriptPath"), halts=only is Only.HALTS))
        if write_guard._another_chip(outcome, ctx, jlink):
            known, seen = write_guard._chip(outcome, ctx, jlink)
            ctx.stopped_by.append((guard.entry_id, messages.STOP_CHIP))
            ctx.sessions.failed(js.Cause.WRONG_CHIP)
            raise Refused(None, f"{self._words.nothing}: " + messages.chip_changed(
                str(known), seen, bool((jlink.get("idCheck") or {}).get("dpidr")), name))
        result: core.Result = judge(self._port, outcome.stdout, outcome.stderr, outcome.returncode)
        if result.dhcsr is not None and name != RELEASE:
            self._show(dhcsr=f"0x{result.dhcsr:08X}")
        return result

    def _chooses_probe(self) -> list[str]:
        """The line of the write session, which `_plan` has when a serial number was selected."""
        lines = (self._plan.jlink_script or "").splitlines() if self._plan else []
        return [line for line in lines if line.startswith("SelectEmuBySN ")][:1]

    def _earlier_open(self) -> bool:
        from tan.commands.flash_write_guard import _earlier_open

        return _earlier_open(self._jlink()) is not None

    def _jlink(self) -> dict[str, Any]:
        return self._guard._block()

    def _block(self) -> dict[str, Any]:
        return self._jlink().setdefault("otherCore", {
            "core": None, "port": None, "state": None, "dhcsr": None, "tries": 0, "stayedHalted": False,
            "released": None, "reason": None})

    def _show(self, **facts: Any) -> None:
        self._block().update({name: str(value) if isinstance(value, Held) else value
                              for name, value in facts.items()})


# ── what the user hears ─────────────────────────────────────────────────────


def _wrote(jlink: dict[str, Any]) -> bool:
    return jlink.get("haltBeforeWrite", {"written": "nothing"}).get("written") != "nothing"


def _quiet(found: dict[str, Any]) -> bool:
    """No core answered, and the boot list starts none: the usual board without a program on it."""
    return found.get("reason") == board.Port.SILENT and found.get("startedByList") is False


def text_line(jlink: dict[str, Any]) -> list[str]:
    found = jlink.get("otherCore") or {}
    if found.get("silentAfterReset"):
        return [words.still_silent(found["core"])]
    return [words.not_held_line(found["core"])] if (
        _wrote(jlink) and found.get("state") == Held.NOT_HELD and _quiet(found)) else []


def notes(entry: Any) -> list[Issue]:
    jlink = entry.extra.get("jlink", {})
    found, out = jlink.get("otherCore") or {}, []
    state, reason = found.get("state"), found.get("reason")
    matches = (jlink.get("failedWrite") or {}).get("state") == "matches"
    if _wrote(jlink):
        said = None
        if reason == plan_.CORE_NOT_KNOWN:
            said = words.core_not_proven(found["core"]) if found.get("core") else words.core_not_known()
        elif reason == plan_.JLINK_HALTS_IT:
            said = words.jlink_halted_it(found["core"], plan_.writes_with(found["core"]))
        elif state == Held.NOT_STOPPED:
            said = words.went_on(found["core"], reason)
        elif state == Held.NOT_HELD and reason == plan_.RESET_IN_WRITE:
            said = words.reset_in_write(found["core"])
        elif state == Held.NOT_HELD and reason in set(board.Port) and not _quiet(found):
            said = words.not_held(found["core"], board.Port(reason), found.get("startedByList"))
        if said:
            said = words.with_the_data_there(said) if matches else said
            out.append(Issue("flash.other-core-not-held", "warning", f"{entry.id}: {said}"))
    if why := found.get("leftHalted"):
        probe = entry.probe or {}
        earlier = [r for r in (jlink.get("openBackups") or {}).get("records", ()) if not r["writeGood"]]
        out.append(Issue("flash.other-core-left-halted", "warning", f"{entry.id}: " + words.left_halted(
            found["core"], plan_.Why(why), bool(earlier), not _wrote(jlink), bool(found.get("stayedHalted")),
            _wrote(jlink) and entry.status == "ok", not all(r["onlyErased"] for r in earlier), matches,
            bool(may_be_open(probe.get("serial"), probe.get("usbPath"))))))
    return out
