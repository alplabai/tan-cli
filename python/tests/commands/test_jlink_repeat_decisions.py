# SPDX-License-Identifier: Apache-2.0
"""When tan repeats a J-Link session, for every answer that the rules can get (tan-cli#1693).

`fixtures/jlink_repeat_decisions.json` was recorded before the numbers of tries moved to
`core/jlink_session.py`. It has all that is repeated; what is not in it is not repeated. Nothing writes that
file. A difference here means that tan repeats a session that it did not repeat before, or the other way
round. A change like that is a decision, with its own review: change the file by hand then.

What this does not cover, and which tests do:
* the loop in `JlinkRunner.run`, with the time limit of the command: `test_jlink_time_limit.py` and
  `test_jlink_runner.py`;
* how J-Link's output becomes one of these outcomes: `core/test_jlink_session.py` and
  `core/test_jlink_crash.py`;
* the halt check that may fail because the one before it was good (`was_good`):
  `test_flash_boot_list_rounds.py`, and that no other one may fail: `test_flash_boot_list.py`."""
from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from tan.commands import flash_cmd as fc
from tan.commands import (
    flash_halted_read, flash_listing, flash_ram_halt, flash_sector_guard, flash_write_guard,
)
from tan.commands import flash_read_session as reads
from tan.commands import jlink_runner as jr
from tan.commands.flash_sessions import Judged
from tan.core import jlink_session as js

RECORDED = json.loads((Path(__file__).parents[1] / "fixtures/jlink_repeat_decisions.json").read_text(
    encoding="utf-8"))
Out = js.Outcome
SESSIONS = (reads.CHIP_ID, reads.HALT, reads.READ_BACK, reads.BOOT, reads.BOOT_LIST)
#: Whether this run has written: `in_doubt`, `wrote_well`.
WRITES = {"no write": (False, False), "a write in doubt": (True, False), "a good write": (False, True)}
ENDED = "SEGGER J-Link Commander V9.74\nS/N: 1\n"


def _names(chosen: dict[str, bool]) -> str:
    return "".join(f", {name}" for name, there in chosen.items() if there)


def _tries(decide: Callable[[int], bool]) -> int:
    """How often the session runs in all. The answer may not come back after a no."""
    answers = [decide(n) for n in range(1, 9)]
    assert answers == sorted(answers, reverse=True)
    return answers.index(False) + 1


def _flags(*names: str):
    return (dict(zip(names, one)) for one in itertools.product((False, True), repeat=len(names)))


def _put_write(monkeypatch, state: str) -> None:
    doubt, well = WRITES[state]
    monkeypatch.setattr(reads.flash_stopped, "in_doubt", lambda: doubt)
    monkeypatch.setattr(reads.flash_stopped, "wrote_well", lambda: well)


def policy(_monkeypatch) -> dict[str, int]:
    """`jlink_session.next_step`."""
    found = {}
    for kind, outcome, identity in itertools.product(js.Kind, Out, (None, *js.Identity)):
        for f in _flags("connects", "J-Link reset the board", "J-Link may still run"):
            connects, reset, runs = f.values()
            tries = _tries(lambda n: js.next_step(
                kind, outcome, n, identity=identity, connects=connects, reset_seen=reset,
                stopped=not runs) is js.Step.RETRY)
            if tries > 1:
                found[f"{kind}, {outcome}{f', {identity}' if identity else ''}{_names(f)}"] = tries
    return found


def read_sessions(monkeypatch) -> dict[str, int]:
    """`flash_read_session._repeats`."""
    found = {}
    for state, session, outcome in itertools.product(WRITES, SESSIONS, Out):
        _put_write(monkeypatch, state)
        for f in _flags("exit status of a crash", "J-Link reset the board", "another chip",
                        "J-Link may still run", "tan was told to end"):
            crash, reset, chip, runs, told = f.values()
            text = ENDED + ("Executing connect under reset\n" if reset else "")
            out = fc._Outcome(success=False, stdout=text, returncode=139 if crash else 1)
            out.signals = (15,) if told else ()
            judged = Judged(outcome, None, js.Identity.WRONG_CHIP if chip else None, not runs)
            tries = _tries(lambda n: reads._repeats(session, out, judged, n))
            if tries > 1:
                found[f"{state}, {session}, {outcome}{_names(f)}"] = tries
    return found


# ── the loops ───────────────────────────────────────────────────────────────


def _runs(
    monkeypatch, answers: Sequence[str], most: int, loop: Callable[[Callable[[], str], list], str],
) -> list[str]:
    """Every way through `loop`: the answers of its sessions in order, its waits, and what it returns."""
    found = set()
    for plan in itertools.product(answers, repeat=most):
        trace, left = [], list(plan)

        def answer() -> str:
            trace.append(left.pop(0))
            return trace[-1]

        monkeypatch.setattr(jr, "_sleep", lambda s: trace.append(f"wait {s}"))
        monkeypatch.setattr(jr, "wait_until_stable", lambda _g, s=0.0: trace.append(f"USB {s}") or True)
        end = loop(answer, trace)
        found.add(" > ".join([*trace, end]))
    return sorted(found)


def loop_of_the_list(monkeypatch) -> list[str]:
    """`flash_listing.check`."""
    def loop(answer, _trace):
        def once(*_a):
            outcome = Out(answer())
            verdict = (None if outcome is Out.OK else "code", None, None)
            return verdict, Judged(outcome, None, None, True), SimpleNamespace(
                timed_out=outcome is Out.TIMED_OUT, signals=(), returncode=1)

        monkeypatch.setattr(flash_listing, "_once", once)
        guard = SimpleNamespace(before="x", ctx=None, block=None, entry_id="e")
        return "good" if flash_listing.check(guard, "", "", None)[0] is None else "refused"

    return _runs(monkeypatch, [Out.OK, Out.CRASHED_BEFORE_TARGET, Out.TIMED_OUT, Out.PROBE_LOST, Out.FAILED],
                 4, loop)


def loop_of_the_reads(monkeypatch) -> dict[str, list[str]]:
    """`flash_read_session.repeated`: crashes and hangs share one count."""
    monkeypatch.setattr(reads.jlink_notes, "rest", lambda _g: True)
    monkeypatch.setattr(reads, "refuse_others", lambda *_a: None)
    monkeypatch.setattr(reads, "_runs_again", lambda *_a: None)
    found = {}
    for state, session in itertools.product(WRITES, SESSIONS):
        _put_write(monkeypatch, state)

        def loop(answer, _trace):
            def run():
                outcome = Out(answer())
                out = fc._Outcome(success=outcome is Out.OK, stdout=ENDED,
                                  returncode=139 if outcome in js._CRASHES else 1)
                monkeypatch.setattr(reads, "judge", lambda *_a: Judged(outcome, None, None, True))
                return out

            ctx = SimpleNamespace(sessions=SimpleNamespace(chip=lambda _b: None, add=lambda *_a: None),
                                  build_root=None, ctrl_c_in=[], stopped_by=[])
            return "good" if reads.repeated(run, session, "", ctx, "e", {}).success else "bad"

        found[f"{state}, {session}"] = _runs(
            monkeypatch, [Out.OK, Out.CRASHED_BEFORE_TARGET, Out.CRASHED_AFTER_TARGET,
                          Out.HUNG_BEFORE_TARGET, Out.FAILED], 4, loop)
    return found


def loop_of_the_halt_check(monkeypatch) -> list[str]:
    """`flash_write_guard.check_halt`. `boot list`: only the read of the boot list failed."""
    guard, block = flash_write_guard, {}

    def loop(answer, trace):
        def execute(*_a, **_k):
            return answer()

        monkeypatch.setattr(reads, "execute", execute)
        block.clear()
        ctx = SimpleNamespace(sessions=SimpleNamespace(failed=lambda *_a: None))
        refusal = guard.check_halt(None, ctx, None, "x", "e", {"jlink": block}, None, (), [(0, "/none/x")])
        trace.append(f"{len(block.get('sessionRetries', ()))} in sessionRetries")
        return refusal

    for name, value in {
            "halted_script": lambda *_a, **_k: "", "_another_chip": lambda *_a: False,
            "_old_loader": lambda *_a: None, "_device": lambda *_a: None,
            "_only_the_halt_failed": lambda out, *_a: out == "no halt",
            "_only_extra_failed": lambda out, *_a: out == "boot list",
            "_halt_result": lambda out, *a: f"{a[6]['tries']} tries, {out}"}.items():
        monkeypatch.setattr(guard, name, value)
    monkeypatch.setattr(fc, "_save_session_log", lambda *_a: {})
    return _runs(monkeypatch, ["good", "no halt", "boot list", "failed"], 6, loop)


def loop_of_the_halted_read(monkeypatch) -> list[str]:
    """`flash_halted_read._read_halted`. After `, stop` no session may follow: J-Link may still run, or tan
    was told to end."""
    def loop(answer, trace):
        jlink = {}

        def once(halted, out):
            assert halted
            found, _, stop = answer().partition(", ")
            out["haltFailed"] = found == "no halt"
            if stop:
                ctx.stopped_by.append(("e", stop))

        ctx = SimpleNamespace(stopped_by=[], sessions=SimpleNamespace(failed=lambda: None))
        done = flash_halted_read._read_halted(once, ctx, jlink)
        trace.append(f"{len(jlink.get('sessionRetries', ()))} in sessionRetries")
        return f"{len(done)} reads"

    return _runs(monkeypatch, ["read", "no halt", "no halt, stop"], 4, loop)


def loop_of_the_ram_halt(monkeypatch) -> list[str]:
    """`flash_ram_halt.halt_core`."""
    halt = flash_ram_halt

    def loop(answer, trace):
        def check_halt():
            now = answer()
            return SimpleNamespace(ok=now == "halted", stopped=True, now=now, outputs=["x"],
                                   facts=SimpleNamespace(text=""))

        sessions = SimpleNamespace(
            report={"jlink": {}, "ram": {}}, check_halt=check_halt, astray=False, dtcm_kb={},
            unproven=lambda _r: None, retried=lambda name: trace.append(f"retried {name}"),
            probe_refusal=lambda _r: None, runner=SimpleNamespace(transcript_path=None))
        refusal = halt.halt_core(sessions)
        trace.append(f"{len(sessions.report['jlink'].get('sessionRetries', ()))} in sessionRetries")
        return "load" if refusal is None else refusal if isinstance(refusal, str) else refusal.text

    monkeypatch.setattr(halt, "_reset", lambda _r: False)
    monkeypatch.setattr(halt, "judged", lambda _o: SimpleNamespace(stdout=""))
    monkeypatch.setattr(halt.core_proof, "other_core", lambda *_a: None)
    monkeypatch.setattr(halt, "_only_the_halt_failed", lambda _s, res: res.now == "no halt")
    monkeypatch.setattr(halt, "_unusable", lambda _s, res: f"unusable, {res.now}")
    return _runs(monkeypatch, ["halted", "no halt", "failed"], 4, loop)


def loop_of_the_write(monkeypatch) -> list[str]:
    """`SectorGuard.write`: the only second write session of tan. Not after a signal, nor when another
    J-Link may still run."""
    guard = flash_sector_guard

    def loop(answer, trace):
        ctx = SimpleNamespace(ctrl_c_in=[], stopped_by=[])

        def attempt(_plan, _writes, _inline, first=None):
            found, _, then = answer().partition(", ")
            assert (first is None) == (len(trace) == 1)
            if then:
                (ctx.ctrl_c_in if then == "Ctrl-C" else ctx.stopped_by).append(then)
            return SimpleNamespace(name=found, verdict=SimpleNamespace(old_data_changed=found == "changed"))

        sectors = SimpleNamespace(ctx=ctx, probe=None, _attempt=attempt, _block=dict,
                                  _first_failed=lambda _a: trace.append("first one kept"))
        return guard.SectorGuard.write(sectors, None, [], None).name

    monkeypatch.setattr(guard.flash_watchdog, "refusal_told", lambda *_a: contextlib.nullcontext())
    monkeypatch.setattr(guard.write_guard, "_earlier_open", lambda _b: None)
    return _runs(monkeypatch, ["other end", "changed", "changed, Ctrl-C", "changed, stop"], 3, loop)


ALL = {f.__name__: f for f in (
    policy, read_sessions, loop_of_the_list, loop_of_the_reads, loop_of_the_halt_check,
    loop_of_the_halted_read, loop_of_the_ram_halt, loop_of_the_write)}


@pytest.mark.parametrize("name", ALL)
def test_the_decisions_are_those_that_were_recorded(monkeypatch, name):
    assert ALL[name](monkeypatch) == RECORDED[name]


def test_the_recording_has_all_of_them_and_repeats_no_write():
    assert set(RECORDED) == set(ALL)
    assert all(RECORDED.values())
    assert not [row for row in RECORDED["policy"] if row.startswith(("mram-write", "reset,"))]
