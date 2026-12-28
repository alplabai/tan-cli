# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: the two repeats around a write that only halt and read: the read after it with the core
halted (`flash_halted_read`), and the halt check before it, once more without the boot list
(`flash_write_guard.check_halt`). How often they start J-Link, what they report, and when they stop.

These tests were written before both moved to `jlink_runner.tried`, and say what must stay the same. Every
J-Link here is a function in this process. The order of all possible answers is in
`test_jlink_repeat_decisions.py`."""
from __future__ import annotations

import signal

import pytest

from tan.commands import flash_write_guard
from tan.core import flash_boot_list as core
from tests.commands import test_flash_boot_list as boot_list
from tests.commands import test_flash_boot_list_rounds as rounds
from tests.commands import test_flash_boot_question as question
from tests.commands.flow_d_transcripts import DONE, NOT_HALTED, STOPPED_AT_HALT, starts
from tests.commands.test_flash_halted_read import (
    AGAIN, LOCKUP, RUNS, _not_halted, _reads, _sessions, _zeros,
)
from tests.commands.test_flash_interrupt import default_sigint  # noqa: F401 -- a fixture
from tests.commands.test_flash_read_session import BEFORE, CRASHED
from tests.commands.test_flash_sector_guard import (
    APP_AT, JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)

NO_HALT, READ_BACK, CHECK = "the core could not be halted", "read-back", "halt check"


def _rows(out, session):
    """`data.connection`, only this session."""
    return [(r["attempt"], r["outcome"]) for r in out[1]["connection"]["attempts"] if r["session"] == session]


def _retries(out):
    return [(r["session"], r.get("reason"), r["exitStatus"]) for r in _jlink(out).get("sessionRetries", ())]


def _answers(monkeypatch, kind, answers, **kw):
    """The sessions of `kind` get `answers` in order, then good ones. An answer is the text of J-Link, an
    outcome, or `None` for a good session."""
    left, fake = list(answers), JLink(monkeypatch, **kw)
    ran = boot_list._spawns(monkeypatch, fake, lambda now, _n, script: (
        _outcome(fake, script, left.pop(0)) if now == kind and left else None))
    return fake, ran


def _outcome(fake, script, answer):
    if not isinstance(answer, str):
        return answer
    return boot_list.flash_cmd._Outcome(
        success="ERROR" not in answer, stdout=answer, returncode=1 if "ERROR" in answer else 0)


# ── the read after a write, with the core halted ────────────────────────────


def _lockup_first(monkeypatch, *answers):
    """The first read shows a core in lockup, and right data. `answers`: of the halted reads."""
    fake, _ran = _answers(monkeypatch, "halted compare", answers, after=lambda _n, script, _b, text: (
        text.replace(RUNS, LOCKUP) if _kind(script) == "compare" else None))
    return fake


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])  # V10.16, V9.74 (exit status 0)
@pytest.mark.parametrize("failed", [0, 1, 2, 3])
def test_every_start_of_the_halted_read_is_reported(tmp_path, monkeypatch, failed, text):
    fake = _lockup_first(monkeypatch, *[text] * failed)
    out = _flash(tmp_path, monkeypatch)
    ran = min(failed + 1, 3)
    assert out[0] == 0 and _sessions(fake) == AGAIN[:3] + ["halted compare"] * ran
    fresh = _jlink(out)["freshReadback"]
    assert fresh["state"] == ("unreachable" if failed == 3 else "verified")
    read = fresh["haltedRead"]
    assert (read["because"], read["tries"], read["halted"], read["haltFailed"]) == (
        "lockup", ran, failed < 3, failed == 3)
    assert _retries(out) == [(READ_BACK, NO_HALT, None)] * (ran - 1)
    # The first row is the read without a halt. A failed halt that another try follows is a failed session,
    # also when J-Link ends with 0. The last try keeps what J-Link said.
    assert _rows(out, READ_BACK) == [(1, "ok")] + [(n + 1, "failed") for n in range(ran - 1)] + [
        (ran, "failed" if failed == 3 and text is STOPPED_AT_HALT else "ok")]
    assert ("flash.session-retried" in _codes(out)) is (failed > 0)
    assert ("flash.readback-fresh-unconfirmed" in _codes(out)) is (failed == 3)


def test_a_crash_and_a_failed_halt_have_their_own_numbers(tmp_path, monkeypatch):
    """Each try of the halt has all the tries after a crash that never reached the board."""
    fake = _lockup_first(monkeypatch, BEFORE, STOPPED_AT_HALT, BEFORE, BEFORE, STOPPED_AT_HALT, BEFORE)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _sessions(fake) == AGAIN[:3] + ["halted compare"] * 7
    assert _jlink(out)["freshReadback"]["haltedRead"]["tries"] == 3
    crash, halt = (READ_BACK, None), (READ_BACK, NO_HALT)
    assert [r[:2] for r in _retries(out)] == [crash, halt, crash, crash, halt, crash]
    assert _jlink(out)["freshReadback"]["state"] == "verified"


@pytest.mark.parametrize("answer", [CRASHED, STOPPED_AT_HALT.replace("Script processing completed.\n", "")])
def test_no_other_try_without_a_proven_end(tmp_path, monkeypatch, answer):
    """A crash that may have reached the board, and a J-Link that may still run."""
    fake = _lockup_first(monkeypatch, answer)
    out = _flash(tmp_path, monkeypatch)
    assert _sessions(fake) == AGAIN and _retries(out) == []
    assert _jlink(out)["freshReadback"]["haltedRead"]["tries"] == 1
    assert _records()[0].jlink_may_run is (answer is not CRASHED)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_in_a_halted_read_that_fails(tmp_path, monkeypatch, number):
    """After Ctrl-C tan still tries again: there is a write before this read, and only the read can say what
    is on the board. After SIGTERM no session follows. The halt check before a write stops after both
    (`test_a_signal_in_the_halt_check`)."""
    def halted(script, text):
        if len(ran) == 0:
            signal.raise_signal(number)
        ran.append(script)
        return _not_halted(script, text) if len(ran) == 1 else None

    ran = []
    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    again = number == signal.SIGINT
    assert _sessions(fake) == AGAIN + ["halted compare"] * again
    assert _retries(out) == [(READ_BACK, NO_HALT, None)] * again
    fresh = _jlink(out)["freshReadback"]
    assert fresh["state"] == ("verified" if again else "unreachable")
    assert fresh["haltedRead"]["tries"] == 1 + again


def test_no_other_try_on_another_chip(tmp_path, monkeypatch):
    def halted(script, text):
        return starts(_not_halted(script, text), ("0x0BE12477",))

    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    real = fake.after
    fake.after = lambda n, script, board, text: real(n, script, board, text) if (
        _kind(script) == "halted compare") else starts(real(n, script, board, text) or text, ("0x4C013477",))
    out = _flash(tmp_path, monkeypatch)
    assert _sessions(fake) == AGAIN and _retries(out) == []
    assert out[1]["connection"]["cause"] == "wrong-chip"
    assert _records()[0].state == "open"


def test_other_data_in_an_early_try_is_never_forgotten(tmp_path, monkeypatch):
    """Tries 2 and 3 found the right data, but without a proven halt they prove nothing."""
    ran = []

    def halted(script, text):
        ran.append(script)
        if len(ran) == 1:
            _zeros(script, APP_AT)
        return _not_halted(script, text)

    fake = _reads(monkeypatch, dhcsr=LOCKUP, halted=halted)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and _sessions(fake) == AGAIN + ["halted compare"] * 2
    fresh = _jlink(out)["freshReadback"]
    assert fresh["state"] == "unconfirmed" and fresh["haltedRead"]["unconfirmed"] == ["0x80010000"]
    assert "a read found other data at 0x80010000" in _message(out) and _records()[0].state == "open"


# ── the halt check before a write, once more without the boot list ──────────


LIST_FAILS = "the read of the boot list fails"


def _checks(monkeypatch, *answers):
    """The halt checks of a flash on a board with a boot list. `LIST_FAILS`: J-Link stops there, behind the
    proof of the halt for all that the write needs."""
    left, fake = list(answers), JLink(monkeypatch, board=boot_list._board(*boot_list.NOW))

    def answer(kind, _n, script):
        if kind != "read" or not left:
            return None
        now = left.pop(0)
        return boot_list._broken_at_the_list(fake, script, 1) if now is LIST_FAILS else _outcome(
            fake, script, now)

    return fake, boot_list._spawns(monkeypatch, fake, answer)


LIST_AGAIN = (CHECK, core.READ_FAILED, None)
HALT_AGAIN = (CHECK, NO_HALT, None)


def _of_the_check(out):
    return [r for r in _retries(out) if r[0] == CHECK]


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])  # V10.16, V9.74
@pytest.mark.parametrize("before, after", [(0, 0), (0, 1), (0, 2), (2, 0), (2, 2)])
def test_both_rounds_have_their_own_tries_for_the_halt(tmp_path, monkeypatch, before, after, text):
    """At most six halt checks: three until the read of the list fails, and three without it."""
    fake, ran = _checks(monkeypatch, *[text] * before, LIST_FAILS, *[text] * after)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    checks = before + 1 + after + 1
    assert out[0] == 0 and ran == ["read"] * checks + ["list", *boot_list.FULL]
    assert ["list-" in s for s in fake.scripts[:checks]] == [True] * (before + 1) + [False] * (after + 1)
    assert _of_the_check(out) == [HALT_AGAIN] * before + [LIST_AGAIN] + [HALT_AGAIN] * after
    check = _jlink(out)["haltCheck"]
    # The old data is read once more right before the write, by a check of its own.
    assert check["halted"] is True and check["tries"] == 1
    assert _rows(out, CHECK) == [
        (n + 1, "failed") for n in range(checks - 1)] + [(checks, "ok"), (1, "ok")]
    logs = {r["transcript"] for r in _jlink(out)["sessionRetries"]} | {check["transcriptPath"]}
    assert len(logs) == checks + 1  # those that failed, the read of the list, and the last check
    assert out[1]["entries"][0]["bootList"]["decision"]["verdict"] == "nothing-lost"


def test_when_the_core_never_halts_without_the_list_nothing_is_written(tmp_path, monkeypatch):
    fake, ran = _checks(monkeypatch, LIST_FAILS, *[STOPPED_AT_HALT] * 3)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] == 1 and ran == ["read"] * 4 and _records() == []
    assert "The core did not halt in 3 tries, so tan wrote nothing for this entry." in _message(out)
    assert _retries(out) == [LIST_AGAIN, HALT_AGAIN, HALT_AGAIN]
    assert _jlink(out)["haltCheck"]["tries"] == 3
    assert _issue(out, "flash.session-retried").severity == "warning"


def test_a_crash_in_the_round_without_the_list(tmp_path, monkeypatch):
    fake, ran = _checks(monkeypatch, BEFORE, LIST_FAILS, BEFORE, BEFORE)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] == 0 and ran == ["read"] * 5 + ["list", *boot_list.FULL]
    assert [r[1] for r in _of_the_check(out)] == [None, core.READ_FAILED, None, None]
    assert _jlink(out)["haltCheck"]["tries"] == 1


@pytest.mark.parametrize("fails", [LIST_FAILS, STOPPED_AT_HALT])
@pytest.mark.parametrize("told", ["ctrl_c_in", "stopped_by"])
def test_a_signal_in_the_halt_check(tmp_path, monkeypatch, told, fails):
    """tan waited for this J-Link, and got a signal meanwhile. Unlike the read after a write
    (`test_a_signal_in_a_halted_read_that_fails`), neither round has another try, not even after Ctrl-C:
    nothing is written yet, so there is nothing to find out."""
    fake, ran = _checks(monkeypatch, fails)
    seen, real = [], flash_write_guard.read_session.execute

    def execute(plan, script, session, ctx, *a, **k):
        out = real(plan, script, session, ctx, *a, **k)
        getattr(ctx, told).append("m55_hp" if told == "ctrl_c_in" else ("m55_hp", "signal"))
        seen.append(session)
        return out

    monkeypatch.setattr(flash_write_guard.read_session, "execute", execute)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] != 0 and ran == ["read"] and seen == [CHECK]
    assert _retries(out) == [] and _records() == []


def test_a_list_that_was_read_without_a_proven_halt_is_thrown_away(tmp_path, monkeypatch):
    """J-Link read all of it, but the core ran at the end. So the list is read again, in a session of its
    own, and nothing of the first read is used."""
    wrong = boot_list._change(boot_list.CRC, boot_list.ZERO, 0)

    def after(n, script, board, text):
        wrong(n, script, board, text)
        if n == 0:
            head, _, tail = text.rpartition("E000EDF0 = 00130003")
            return f"{head}E000EDF0 = 01010001{tail}"
        return None

    fake = JLink(monkeypatch, board=boot_list._board(*boot_list.NOW), after=after)
    out = boot_list._run(tmp_path, monkeypatch, boot_list.THEN)
    assert out[0] == 0 and boot_list._kinds(fake) == ["read", "read", "list", *boot_list.FULL]
    assert _of_the_check(out) == [LIST_AGAIN]
    # J-Link ended the first check with 0, but it did not do what tan needs.
    assert _rows(out, CHECK) == [(1, "failed"), (2, "ok"), (1, "ok")]
    assert out[1]["entries"][0]["bootList"]["decision"]["verdict"] == "nothing-lost"


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])
def test_a_good_check_before_a_question_does_not_count_for_the_round_without_the_list(
        tmp_path, monkeypatch, text):
    """The first check was good, and the user typed yes. In the check after that the read of the list fails,
    and in the round without the list no halt is good. A failed halt may count as good only when it is the
    first round that fails like that."""
    fake = JLink(monkeypatch, board=boot_list._board(*boot_list.NOW))
    ran = boot_list._spawns(monkeypatch, fake, lambda kind, n, script: None if kind != "read" or n == 0 else (
        boot_list._broken_at_the_list(fake, script, 1) if n == 1 else rounds._no_halt(text)))
    out, _screen = question._ask(tmp_path, monkeypatch, typed="yes\n")
    assert out[0] == 1 and ran == ["read"] * 5 and _records() == []
    assert ["list-" in s for s in fake.scripts] == [True, True, False, False, False]
    assert _retries(out) == [LIST_AGAIN, HALT_AGAIN, HALT_AGAIN]
    check = _jlink(out)["haltCheck"]
    assert check["halted"] is False and check["tries"] == 3 and "failedAgain" not in check
    assert "did not halt in 3 tries" in _message(out) and "wrote nothing" in _message(out)
