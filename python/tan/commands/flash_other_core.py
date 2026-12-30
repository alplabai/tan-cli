# SPDX-License-Identifier: Apache-2.0
"""Flow D and `--raw` hold the M55 that J-Link does not halt for the write (tan-cli#1825): a program on it
could restart the chip in the middle of the write. Only on the Ensemble E8, where both debug ports are proven.

`tan.core.other_core` has the scripts and reads their answers, `other_core_plan` decides. The order here:

1. `hold`, before the first halt check: READ until `settle` knows the port, then HOLD. So everything that tan
   reads of the old data comes after it, and the other core cannot change that data any more either.
2. `check`, directly before the record is saved: the READ that proves that the core is still halted. **No write
   session starts without it after a HOLD.** A restart of the chip in between shows in it, too.
3. `let_go`, while the user types an answer. After that, `hold` starts again.
4. `finish`, at the end of the entry, when all its other sessions are over: RELEASE, or the core stays halted
   and the user hears it (`notes`). A signal that ends tan has no `finish`: `flash_stopped` says it then, and
   the note of `other_core_notes` tells the next command.

A session of these is repeated only when J-Link provably had not reached the board (`flash_read_session`)."""
from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from tan.commands import core_sizes, flash_jlink, flash_stopped, jlink_notes, other_core_notes
from tan.commands import flash_cmd as fc
from tan.commands import flash_read_session as read_session
from tan.commands import jlink_runner as jr
from tan.commands.flash_old_records import Refused
from tan.core import ap_access as ap
from tan.core import core_proof
from tan.core import flow_d_messages as messages
from tan.core import jlink_session as js
from tan.core import other_core as core
from tan.core import other_core_board as board
from tan.core import other_core_messages as words
from tan.core import other_core_plan as plan_
from tan.core import probe_plan as pp
from tan.core.atoc_table import FLAG_BOOT, OK, AtocTable
from tan.core.flash_plan import FlashPlan
from tan.core.jlink_read_script import Only
from tan.core.other_core_plan import Held, Next
from tan.core.ram_run import E8_SILICON, PROVEN_PORTS
from tan.envelope import Issue

NOT_STOPPED = "flash.other-core-not-stopped"
#: The names of the sessions in `data.connection`.
READ, HOLD, RELEASE = "other core check", "other core halt", "other core release"


def port_of(ctx: Any, device: str | None) -> core.Port | None:
    """The debug port of the M55 that `device`, the J-Link flash device, does not halt. `None`: not proven
    on this chip."""
    from tan.commands.flash_sector_guard import size_measured

    halts = core_proof.of_device(device)
    if halts is None or not size_measured(ctx):
        return None
    other = next(name for name in core_proof.CORES if name != halts)
    known = core_sizes.from_sdk(ctx.sdk_root, ctx.sku).get(other)
    size = known or core_proof.size_kb(pp.AEN_DTCMCR[other]) or 0
    return core.Port(other, PROVEN_PORTS[E8_SILICON][other], size)


class OtherCore:
    """For one entry. `guard`: its `SectorGuard`."""

    def __init__(self, guard: Any) -> None:
        self._guard, self._ctx = guard, guard.ctx
        self._port: core.Port | None = None
        self._plan: FlashPlan | None = None
        self._words = messages.FLOW_D
        #: HOLD counts for what tan reads now
        self._holding = False
        #: no HOLD in this entry any more: tan writes with the core as it is
        self._as_it_is = False
        #: HOLD was sent, and nothing shows that the core goes on
        self._may_be_halted = False
        self._halted_before = self._by_tan = False
        #: J-Link reported a good write, and nothing speaks against it
        self.good = False

    # ── before the write ────────────────────────────────────────────────────

    def hold(self, plan: FlashPlan, wording: messages.Wording = messages.FLOW_D) -> None:
        """Before a halt check. Raises `Refused`: then no write session may start."""
        from tan.commands import flash_write_guard as write_guard

        if self._holding or self._as_it_is:
            return
        self._plan, self._words = plan, wording
        self._port = port = port_of(self._ctx, write_guard._device(plan))
        if port is None:
            self._as_it_is = True
            self._show(state=Held.NOT_KNOWN)
            return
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
        port = self._port
        if port is None:
            return
        listed = None if table is None or table.state != OK else [
            entry.core for entry in table.entries if entry.flags & FLAG_BOOT]
        self._show(startedByList=plan_.starts_it(port.core, listed))
        if not self._holding:
            return
        if (self._jlink().get("haltCheck", {}).get("coreProof") or {}).get("core") == port.core:
            # J-Link halts this core itself (`flash.other-core-halted`), so tan has held the wrong one.
            self._holding, self._as_it_is = False, True
            self._show(state=Held.NOT_HELD, reason="jlink-halts-this-core")
            return
        result = self._session(READ, core.read_steps(port), core.judge_held)
        if plan_.after_check(result) is Next.GO_ON:
            self._show(state=Held.HELD)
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
        names = jlink_notes.probe_names(self._guard.probe)
        if not self._may_be_halted:
            self._halted_before = plan_.was_halted(look)
            self._by_tan = any(note.core == port.core and not note.reset_sent
                               for note in other_core_notes.of(names))
        if self._by_tan or not self._halted_before:
            other_core_notes.halted(names, port.core)
        self._may_be_halted = True
        flash_stopped.other_core(port.core, self._earlier_open())

    def _not_stopped(self, result: core.Result, tries: int) -> None:
        """Refuses the write, but not the repair of an earlier one."""
        port, why = self._port, result.reason or "no reason"
        assert port is not None
        self._show(state=Held.NOT_STOPPED, reason=why)
        self._as_it_is = True
        if self._earlier_open():
            return
        self._ctx.sessions.failed()
        self._ctx.stopped_by.append((self._guard.entry_id, messages.STOP_NO_HALT))
        raise Refused(NOT_STOPPED, words.not_stopped(self._words.nothing, port.core, why, tries))

    # ── the end ─────────────────────────────────────────────────────────────

    def let_go(self) -> None:
        """While tan waits for an answer of the user, before anything was written."""
        if not self._may_be_halted or self._as_it_is:
            return
        end, _why = plan_.at_end(self._facts())
        if end is plan_.End.RELEASE:
            self._release()
        self._holding = False

    def finish(self, failed: Any, *_error: Any) -> None:
        """`ExitStack.push`. After an exception no session starts: tan ends."""
        if failed is not None or not self._may_be_halted:
            return
        end, why = plan_.at_end(self._facts())
        if end is plan_.End.RELEASE:
            why = self._release()
        elif end is plan_.End.BY_RESET:
            self._goes_on()
        self._show(released=not self._may_be_halted, stayedHalted=end is plan_.End.STAYS)
        if why is not None:
            self._show(leftHalted=str(why))
            flash_stopped.other_core(self._block()["core"], why not in plan_.RESET_IS_SAFE)

    def _facts(self) -> plan_.Facts:
        from tan.commands.flash_sector_guard import jlink_may_run

        jlink, guard, stops = self._jlink(), self._guard, [why for _e, why in self._ctx.stopped_by]
        wrote = jlink.get("haltBeforeWrite", {"written": "nothing"}).get("written")
        reset = jlink.get("reset")
        return plan_.Facts(
            write=plan_.Write.NOTHING if wrote == "nothing" else (
                plan_.Write.GOOD if self.good else plan_.Write.UNSURE),
            reset=plan_.Reset.SEEN if reset == "pin-reset" or jlink.get("resetConfirmedBy") else (
                plan_.Reset.UNSEEN if reset == "unconfirmed" else plan_.Reset.NONE),
            reachable=not (
                jlink_may_run(self._ctx) or messages.STOP_CHIP in stops or messages.STOP_SIGNAL in stops
                or guard.probe is not None and guard.probe.tripped
                or guard.record is not None and guard.record.jlink_may_run),
            halted_before=self._halted_before, by_tan=self._by_tan, earlier_open=self._earlier_open(),
            runs_from_write=self._runs_from_write(jlink))

    def _runs_from_write(self, jlink: dict[str, Any]) -> bool | None:
        """`--raw` reads no boot list, so tan does not know it there. `flash_watchdog.note_hp` looks only when
        it is proven that J-Link halts the M55-HE."""
        if jlink.get("runsFromTheWrite"):
            return True
        looked = (jlink.get("haltCheck", {}).get("coreProof") or {}).get("core") == core_proof.CORES[0]
        return False if looked and self._block().get("startedByList") is not None else None

    def _release(self) -> plan_.Why | None:
        """`None`: the core goes on. RELEASE writes, so a READ must first prove that this core is held."""
        port = self._port
        assert port is not None
        try:
            held = self._session(READ, core.read_steps(port), core.judge_held)
            if held.state is core.State.HELD:
                held = self._session(RELEASE, core.release_steps(port), core.judge_release, Only.HALTS)
        except Refused:
            return plan_.Why.NO_SESSION
        if held.state is not core.State.FREE:
            self._ctx.sessions.failed()
            return plan_.Why.RELEASE_FAILED
        self._goes_on()
        return None

    def _goes_on(self) -> None:
        self._may_be_halted = self._holding = False
        self._show(released=True)
        other_core_notes.clear(jlink_notes.probe_names(self._guard.probe))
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
    return [words.not_held_line(found["core"])] if (
        _wrote(jlink) and found.get("state") == Held.NOT_HELD and _quiet(found)) else []


def notes(entry: Any) -> list[Issue]:
    jlink = entry.extra.get("jlink", {})
    found, out = jlink.get("otherCore") or {}, []
    state, reason = found.get("state"), found.get("reason")
    if _wrote(jlink):
        said = None
        if state == Held.NOT_STOPPED:
            said = words.went_on(found["core"], reason)
        elif state == Held.NOT_HELD and reason in set(board.Port) and not _quiet(found):
            said = words.not_held(found["core"], board.Port(reason), found.get("startedByList"))
        if said:
            out.append(Issue("flash.other-core-not-held", "warning", f"{entry.id}: {said}"))
    if why := found.get("leftHalted"):
        earlier = any(not r["writeGood"] for r in (jlink.get("openBackups") or {}).get("records", ()))
        out.append(Issue("flash.other-core-left-halted", "warning", f"{entry.id}: " + words.left_halted(
            found["core"], plan_.Why(why), earlier and not (_wrote(jlink) and entry.status == "ok"),
            not _wrote(jlink))))
    return out
