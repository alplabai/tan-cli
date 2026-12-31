# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1825: what can start the held M55 again, or end tan while it holds it: a reset by J-Link itself, a
J-Link that crashed, signals, a second round, `tan reset` and `tan probe`. The simulated board is that of
`test_flash_other_core.py`."""
from __future__ import annotations

import contextlib
import io
import os
import re
import signal
import sys

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import flash_cmd, flash_sector_guard, flash_stopped, jlink_detached, jlink_lease
from tan.commands import jlink_missing, jlink_notes, other_core_notes
from tan.commands.flash_options import OldDataAnswer
from tan.core import flash_backup as backup
from tan.core.other_core_messages import RESET as ADVICE
from tan.core.ram_run import HE_AP_ADDR, HP_AP_ADDR
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands import test_probe_command as probe
from tests.commands import test_reset_command as reset
from tests.commands.test_flash_boot_list import DEVICE, M55_HE
from tests.commands.test_flash_boot_list_rounds import _log_once
from tests.commands.test_flash_interrupt import _press, default_sigint  # noqa: F401 (autouse)
from tests.commands.test_flash_other_core import (
    HALTED, HP, LEFT, NEW_HE, NOT_HELD, OLD_DATA, PROBE, RESET, RUNS, STOPPED, TwoCores, _he, _notes, _other,
    _raw, _typed,
)
from tests.commands.test_flash_probe_selection import A, C, _probes
from tests.commands.test_flash_reset_fallback import CONNECT, MARK
from tests.commands.test_flash_sector_guard import Says, _codes, _issue, _jlink, _message, _records
from tests.commands.test_flash_write_guard import _two_slices

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

KEEP = "Keep the board switched on and do not reset it; run the same command again."
NOT_SURE = "tan does not know whether that core is still halted or runs again."
EARLIER = "An earlier tan halted the M55-HP of the board on this probe"
KEPT = OldDataAnswer(("keep",))


def _next(monkeypatch, fake, **kw):
    """The next command is another process."""
    other_core_notes._own.clear()
    other_core_notes._told.clear()
    return TwoCores(monkeypatch, chip=fake.chip, board=fake.board, **kw)


# ── J-Link resets the board on its own ──────────────────────────────────────


def _resets_itself(fake, *names):
    """J-Link connects under reset in the first session of each of these names, and both cores run."""
    left, real = list(names), fake._spawn

    def spawn(argv, script, *args, **kw):
        out = real(argv, script, *args, **kw)
        if "ShowEmuList" not in script and fake.log[-1] in left:
            left.remove(fake.log[-1])
            assert CONNECT in out.stdout
            out.stdout = out.stdout.replace(CONNECT, CONNECT + MARK, 1)
            if not fake.pin_reset or "J-Link>RSetType 2" not in out.stdout:
                fake.chip.status[HP.address] = RUNS | RESET
        return out

    jlink_double.put(fake.patch, spawn)


@pytest.mark.parametrize("no_reset", [False, True])
@pytest.mark.parametrize("bad", [False, True])
def test_a_reset_in_the_write_session_is_no_hold(tmp_path, monkeypatch, no_reset, bad):
    """It comes after the last check. tan does not write again, and only looks at the other core."""
    fake = TwoCores(monkeypatch, stop_at=(lambda line: line.startswith("verifybin")) if bad else None)
    fake.patch = monkeypatch
    _resets_itself(fake, "write")
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": no_reset})
    assert out[0] == bad and fake.log.count("write") == 1
    after = fake.log[fake.log.index("write"):]
    assert not {"hold", "release"} & set(after) and after.count("look") == (not bad and not no_reset)
    found = _other(out)
    assert (found["state"], found["reason"]) == ("not-held", "reset-in-the-write-session")
    said = _issue(out, NOT_HELD).message
    assert "J-Link reset the board on its own in the write session" in said and any(said in x for x in out[3])
    assert found["stayedHalted"] is False
    left = _issue(out, LEFT).message
    assert left.endswith(KEEP if bad else ADVICE) and [n.reset_sent for n in _notes()] == [False]
    if not bad and not no_reset:  # the mark can be of that reset, so it does not prove the one of tan
        assert found["leftHalted"] == "runs-without-a-reset"
        return
    assert NOT_SURE in left


@pytest.mark.parametrize("unconfirmed", [False, True])
@pytest.mark.parametrize("leaves, left, released", [
    (HALTED | RESET, "reset-not-seen", False), (RUNS | RESET, "runs-without-a-reset", None)])
def test_the_mark_after_a_reset_in_the_write_session_proves_nothing(
        tmp_path, monkeypatch, leaves, left, released, unconfirmed):
    def after(_n, script, _board, text):
        if unconfirmed and "loadbin" in script:
            return text.replace("J-Link>r\n", "J-Link>r\n****** Error: Failed to halt CPU\n")
        return None

    fake = TwoCores(monkeypatch, pin_reset=leaves, after=after)
    fake.patch = monkeypatch
    _resets_itself(fake, "write")
    out = _he(tmp_path, monkeypatch)
    assert out[0] == 0 and _jlink(out)["reset"] == ("unconfirmed" if unconfirmed else "pin-reset")
    found = _other(out)
    assert (found["leftHalted"], found["released"], found["stayedHalted"]) == (left, released, released is False)
    assert "release" not in fake.log and fake.halted is (released is False)
    assert [n.reset_sent for n in _notes()] == [False]


def _marks(monkeypatch, where):
    """`_raw`: J-Link connects under reset in the sessions whose script `where` accepts."""
    real = raw.FakeJlink._spawn

    def spawn(self, argv, script, *args, **kw):
        out = real(self, argv, script, *args, **kw)
        if where(self, script):
            out.stdout = MARK + out.stdout
        return out

    monkeypatch.setattr(raw.FakeJlink, "_spawn", spawn)


def test_a_reset_in_a_read_after_a_bad_write(tmp_path, monkeypatch):
    """tan had halted the core for the write, but J-Link reset the board after it."""
    _marks(monkeypatch, lambda fake, script: "write" in fake.log and "savebin" in script and (
        "loadbin" not in script))
    fake, out = _raw(tmp_path, monkeypatch, write_rc=1, read_back=OLD_DATA)
    assert out[0] == 1 and fake.log[-1] == "check"
    assert _other(out)["reason"] == "core-of-the-write-not-known"  # and not `RESET_IN_WRITE`
    said = _issue(out, LEFT).message
    assert NOT_SURE in said and said.endswith(KEEP) and "stays halted" not in said


def test_a_crashed_write_can_restart_the_board(tmp_path, monkeypatch):
    """The probe restarts some seconds after a J-Link that crashed, and that can reset the board."""
    TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))  # exit status 139
    out = _he(tmp_path, monkeypatch)
    said = _issue(out, LEFT).message
    assert out[0] == 1 and _other(out)["stayedHalted"] is False
    assert NOT_SURE in said and said.endswith(KEEP)


@pytest.mark.parametrize("name", ["check", "write"])
def test_the_repair_after_a_failed_write_survives_a_reset(tmp_path, monkeypatch, name):
    """The sessions before the halt check send no `connect`. From there on J-Link can reset the board on its
    own. tan repairs the board all the same, and says that the core was perhaps not halted."""
    first = TwoCores(monkeypatch, stop_at=lambda line: line.startswith("loadbin"))
    assert _he(tmp_path, monkeypatch)[0] == 1
    fake = _next(monkeypatch, first)
    fake.patch = monkeypatch
    _resets_itself(fake, name)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": KEPT})
    assert out[0] == 0, _message(out)
    before = fake.log[: fake.log.index("check")]
    assert before and set(before) <= {"look", "hold"}
    assert fake.log.count("write") == 1 and _other(out)["state"] != "held"
    assert NOT_HELD in _codes(out) and STOPPED not in _codes(out)
    # In the write session the reset by J-Link itself hides whether the one of tan has reached the core.
    assert len(_notes()) == (name == "write")


def test_the_first_sessions_of_a_flash_send_no_connect(tmp_path, monkeypatch):
    fake, seen = TwoCores(monkeypatch), []
    real = fake._spawn

    def spawn(argv, script, *args, **kw):
        seen.append((script, "connect" in script.splitlines()))
        return real(argv, script, *args, **kw)

    jlink_double.put(monkeypatch, spawn)
    assert _he(tmp_path, monkeypatch)[0] == 0
    hold = next(n for n, (script, _c) in enumerate(seen) if "0xA05F0003" in script)
    assert not any(connects for _s, connects in seen[: hold + 1]) and any(c for _s, c in seen)


# ── no RELEASE after a write ────────────────────────────────────────────────


@pytest.mark.parametrize("options", [{}, {"readback": True}])
def test_a_bad_read_back_after_the_reset_sends_no_release(tmp_path, monkeypatch, options):
    def after(_n, script, simulated, _text):
        if "loadbin" in script:
            simulated.poke(NEW_HE.address, b"\x55")

    fake = TwoCores(monkeypatch, after=after)
    out = _he(tmp_path, monkeypatch, probe_kwargs=options)
    assert out[0] == 1 and fake.log.count("write") == 1
    assert not {"hold", "release"} & set(fake.log[fake.log.index("write"):])


def test_a_release_waits_for_the_probe(tmp_path, monkeypatch):
    """After a J-Link that was stopped, the probe and the board can restart."""
    fake, order, real = TwoCores(monkeypatch), [], jlink_notes.rest

    def rest(*args):
        order.append("rest")
        return real(*args)

    monkeypatch.setattr(jlink_notes, "rest", rest)
    fake.before = lambda name, *_a: order.append(name)
    assert _typed(tmp_path, monkeypatch, "no\n")[0] == 1
    at = order.index("release")
    assert order[at - 3: at] == ["rest", "look", "rest"]


# ── a second round ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("no_reset", [False, True])
def test_a_second_round_proves_the_hold_again(tmp_path, monkeypatch, no_reset):
    """Another program changes its data right before the first write session, so that one writes nothing."""
    fake, log = TwoCores(monkeypatch), _log_once(at=M55_HE.address + 0x3000)

    def before(name, script, board):
        if not isinstance(name, str):
            log(name, script, board)

    fake.before = before
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": no_reset})
    assert out[0] == 0, _message(out)
    writes = [n for n, name in enumerate(fake.log) if name == "write"]
    assert len(writes) == 2 and all(fake.log[n - 1] == "look" for n in writes)
    assert all(at & 0x20000 for name, at in fake.at if name == "write") and "release" not in fake.log
    assert fake.halted is no_reset and len(_notes()) == no_reset
    assert not {STOPPED, NOT_HELD} & set(_codes(out))


def test_a_second_round_without_a_core_name(tmp_path, monkeypatch):
    """The first two sessions come after the halt check there, but both writes need the check before them, too."""
    fake, log = TwoCores(monkeypatch), _log_once(at=M55_HE.address + 0x3000)
    fake.before = lambda name, script, board: isinstance(name, str) or log(name, script, board)
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE")
    assert out[0] == 0, _message(out)
    writes = [n for n, name in enumerate(fake.log) if name == "write"]
    assert len(writes) == 2 and all(fake.log[n - 1] == "look" for n in writes)
    assert all(at & 0x20000 and not at & RESET for name, at in fake.at if name == "write")
    assert _other(out)["reason"] == "core-of-the-write-not-known" and NOT_HELD in _codes(out)


@pytest.mark.parametrize("halts_again", [False, True])
def test_a_reset_in_the_second_halt_check(tmp_path, monkeypatch, halts_again):
    """J-Link resets the board after the halt of the core, so the last check before the write must see it."""
    fake = TwoCores(monkeypatch)
    real = fake._spawn

    def spawn(argv, script, *args, **kw):
        out = real(argv, script, *args, **kw)
        if fake.log[-1] == "check" and "hold" in fake.log and "ShowEmuList" not in script:
            fake.chip.status[HP.address] = (HALTED if halts_again else RUNS) | RESET
            out.stdout = out.stdout.replace(CONNECT, CONNECT + MARK, 1)
        return out

    jlink_double.put(monkeypatch, spawn)
    out = _he(tmp_path, monkeypatch, device="PART_PROFILE")
    assert out[0] == 1 and "write" not in fake.log and _codes(out)[0] == STOPPED
    assert fake.log[:5] == ["check", "look", "hold", "check", "look"]
    assert "the core was reset" in _message(out)


# ── signals ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [False, True])
def test_sigterm_during_the_write(tmp_path, monkeypatch, capsys, bad):
    """tan waits for the write, and starts nothing after it."""
    press = _press(1, number=signal.SIGTERM)
    fake = TwoCores(monkeypatch, before=press, stop_at=(lambda x: x.startswith("loadbin")) if bad else None)
    out = _he(tmp_path, monkeypatch, probe_kwargs={"no_reset": True})
    assert out[0] == 1 and fake.log[-1] == "write" and out[1]["interrupted"] == "SIGTERM"
    assert fake.halted and len(_notes()) == 1
    said = _issue(out, LEFT).message
    assert said.endswith(KEEP if bad else ADVICE)
    capsys.readouterr()
    _next(monkeypatch, fake)
    _he(tmp_path, monkeypatch, probe_kwargs={"old_data": KEPT})
    assert EARLIER in capsys.readouterr().err


def _refused():
    """Why a `tan probe` that lets J-Link choose the core may not connect now."""
    return other_core_notes.refuses((None, None), None, lambda _core: "core-name")


class _Ended(BaseException):
    pass


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("pipe", ["open", "closed"])
def test_a_signal_during_the_release(tmp_path, monkeypatch, name, pipe):
    """Nothing shows that the core goes on, so the text says it, and the note stays, also when nobody can
    read that text any more."""
    number, fake = getattr(signal, name), TwoCores(monkeypatch)
    fake.before = lambda session, *_a: session == "release" and signal.raise_signal(number)
    said = []

    class Err:
        def write(self, text):
            if pipe == "closed":
                raise BrokenPipeError
            said.append(text)

        def flush(self):
            pass

    def run():
        monkeypatch.setattr(sys, "stderr", Err())
        given = OldDataAnswer(may_ask=True, terminal=True)
        return _he(tmp_path, monkeypatch, (DEVICE, NEW_HE), more="", probe_kwargs={"old_data": given})

    def kill(_pid, sent):
        assert sent == number
        raise _Ended

    monkeypatch.setattr(sys, "stdin", io.StringIO("no\n"))
    monkeypatch.setattr(flash_stopped.os, "kill", kill)
    old = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        with pytest.raises(KeyboardInterrupt if name == "SIGINT" else _Ended):
            flash_stopped.run(run)
    finally:
        signal.signal(signal.SIGTERM, old)
    assert fake.log[-1] == "release" and len(_notes()) == 1
    assert pipe == "closed" or "The M55-HP may still be halted by tan." in "".join(said)


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.parametrize("when, halted_before", [
    ("hold", False), ("look", False), ("write", False), ("hold", True), ("write", True)])
def test_after_sigkill_the_next_command_says_it(tmp_path, monkeypatch, capsys, when, halted_before):
    """The killed tan is a copy of this process, so it has the stand-ins of the fixtures too: a new Python
    program would not, and could start a real J-Link."""
    # The stand-in is a Linux program, so on macOS tan takes it for a wrapper. That is the next test.
    monkeypatch.setattr(jlink_detached, "is_jlink_itself", lambda _exe: True)
    fake = TwoCores(monkeypatch)
    if halted_before:
        fake.chip.status[HP.address] = HALTED

    def before(_n, _script, _board):
        if fake.log[-1] == when and "hold" in fake.log:
            os.kill(os.getpid(), signal.SIGKILL)

    fake.before = before
    if (child := os.fork()) == 0:
        try:
            _he(tmp_path, monkeypatch)
        finally:
            os._exit(3)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == -signal.SIGKILL
    assert [(n.core, n.halted_before, n.reset_sent) for n in _notes()] == [("m55_hp", halted_before, False)]
    assert _refused()
    capsys.readouterr()
    fake = _next(monkeypatch, fake)
    fake.chip.status[HP.address] = 0x00130003
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": KEPT})
    said = capsys.readouterr().err
    assert EARLIER in said, (_codes(out), _message(out))
    assert out[0] == 0, (_codes(out), _message(out), said)
    assert not fake.halted and _notes() == []


def _only_the_fact(said):
    """Once, and with no way out: the refusal beside it has the next step, and a J-Link may still write."""
    (line,) = [line for line in said.splitlines() if EARLIER in line]
    assert line.endswith(") and did not let it go on, so it may still be halted."), line
    assert not re.search(r"tan reset|power off|off and on|tan flash|switched on", said, re.I), said


@pytest.mark.parametrize("case", ["J-Link still runs", "a wrapper", "write good"])
def test_a_flash_that_stops_before_its_first_session_says_it_too(tmp_path, monkeypatch, capsys, case):
    """tan was killed during the write. Its J-Link still runs, or a wrapper had started it, and then tan cannot see
    whether it runs and asks. With the answer, the same command repairs the board and starts the core."""
    runs = case != "a wrapper"
    monkeypatch.setattr(flash_sector_guard, "is_wrapper", lambda _exe: not runs)
    fake = TwoCores(monkeypatch)

    def before(name, *_a):
        if fake.log[-1] == "write":
            raise _Ended

    fake.before = before
    with pytest.raises(_Ended):
        _he(tmp_path, monkeypatch)
    (note,), (record,) = _notes(), _records()
    if case == "write good":
        backup.set_write_good(record, True)
    fake = _next(monkeypatch, fake)
    capsys.readouterr()
    with monkeypatch.context() as patch:
        if runs:
            patch.setattr(jlink_detached, "session_runs", lambda _folder: jlink_detached.Runs.YES)
        out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": KEPT})
    said = capsys.readouterr().err
    assert out[0] == 1 and _codes(out) == ["flash.jlink-still-running"] and fake.log == []
    _only_the_fact(said)
    assert ("was started by a script (JLinkExe), so tan cannot see" in _message(out)) is not runs
    assert _notes() == [note] and _refused()
    fake = _next(monkeypatch, fake)
    fake.chip.status[HP.address] = HALTED
    out = _he(tmp_path, monkeypatch, probe_kwargs={"old_data": Says("keep")})
    assert EARLIER in capsys.readouterr().err  # the next one says it again
    assert out[0] == 0 and not fake.halted and _notes() == [], _message(out)


def _held_no_name(monkeypatch):
    """The note of an earlier command, without a record of a flash: that is not of a failed write."""
    other_core_notes.halted((None, None), "m55_hp")
    return _next(monkeypatch, TwoCores(monkeypatch))


@pytest.mark.parametrize("entries", [1, 2])
def test_a_refused_flash_without_a_record_says_only_the_fact(tmp_path, monkeypatch, capsys, entries):
    """For example, the J-Link of a `west flash` still runs."""
    if entries == 2:
        _two_slices(monkeypatch)
    fake = _held_no_name(monkeypatch)
    monkeypatch.setattr(jlink_notes, "still_run", lambda *_a: "An earlier J-Link still runs.")
    out = _he(tmp_path, monkeypatch)
    assert [e["status"] for e in out[1]["entries"]] == ["failed"] * entries and fake.log == []
    assert _records() == []
    _only_the_fact(capsys.readouterr().err)


def test_a_flash_that_starts_does_not_advise_a_restart(tmp_path, monkeypatch, capsys):
    """A later session of it can hang, and then its J-Link may still run."""
    _held_no_name(monkeypatch)
    assert _he(tmp_path, monkeypatch)[0] == 0
    _only_the_fact(capsys.readouterr().err)


@pytest.mark.parametrize("where, says", [("prepare_store", False), ("read_store", True)])
def test_a_store_that_fails_says_it_only_with_the_lock(tmp_path, monkeypatch, capsys, where, says):
    """`prepare_store` comes before the lock. Another tan can work then, between its HOLD and its record."""
    _held_no_name(monkeypatch)

    def fails(*_a):
        raise backup.StoreError("planted")

    holder = jlink_lease.me(backup.FLASH)
    with backup.probe_lock(backup.default_store(os.environ), None, None, holder) if not says else (
            contextlib.nullcontext()):
        # `chosen` reads the store too, before the entry has a guard.
        monkeypatch.setattr(jlink_missing, "_killed_writes", list)
        monkeypatch.setattr(backup, where, fails)
        out = _he(tmp_path, monkeypatch)
    assert out[0] == 1 and _codes(out) == ["flash.backup-store-unusable"], _message(out)
    said = capsys.readouterr().err
    assert (EARLIER in said) is says
    if says:
        _only_the_fact(said)


def test_a_flash_beside_another_tan_does_not_say_it(tmp_path, monkeypatch, capsys):
    """The note can be of the tan that works now."""
    _held_no_name(monkeypatch)
    with backup.probe_lock(backup.default_store(os.environ), None, None, jlink_lease.me(backup.FLASH)) as held:
        out = _he(tmp_path, monkeypatch)
    assert held and _codes(out) == ["flash.probe-busy"] and EARLIER not in capsys.readouterr().err
    assert len(_notes()) == 1 and _refused()

    def busy(_self):
        """The own lock is there, but another tan has the lock of a record that can be of this probe."""
        raise flash_sector_guard.Refused(flash_sector_guard.PROBE_BUSY, "planted")

    monkeypatch.setattr(flash_sector_guard.OldRecords, "check", busy)
    out = _he(tmp_path, monkeypatch)
    assert _codes(out) == ["flash.probe-busy"] and EARLIER not in capsys.readouterr().err


# ── `tan reset` and `tan probe` ─────────────────────────────────────────────


@pytest.mark.parametrize("locked", [True, False])
@pytest.mark.parametrize("command", ["reset", "probe"])
def test_a_command_that_stops_for_an_earlier_jlink_says_it_too(tools, monkeypatch, capsys, command, locked):
    """Without the lock (a folder that is full, for example) the note can be of a tan that works now."""
    def no_lock(*_a, **_k):
        raise backup.StoreError("planted")

    if not locked:
        monkeypatch.setattr(jlink_lease, "lock", no_lock)
    _held()
    monkeypatch.setattr(jlink_notes, "still_run", lambda *_a: "An earlier J-Link still runs.")
    fake = (reset if command == "reset" else probe).FakeJlink(monkeypatch)
    if command == "reset":
        done = CliRunner().invoke(app, ["reset", "--probe-usb-path", "3-4.2", "--project", str(tools)])
        rc, said = done.exit_code, done.output
    else:
        rc = probe._run(tools, "read", "0x80010000", "4", core="m55_he")[0]
        said = capsys.readouterr().err
    assert rc != 0 and not fake.scripts and (EARLIER in said) is locked
    if locked:
        _only_the_fact(said)
    assert [n.reset_sent for n in _notes()] == [False] and _refused()


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """A J-Link program and the probe of the note, for the real commands."""
    path = tmp_path / "tools" / "JLinkExe"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "tools"))
    monkeypatch.delenv("TAN_JLINK", raising=False)
    monkeypatch.delenv("JLINK_RUN_PLACE", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [reset.PROBE])
    return tmp_path


def _held(core="m55_hp"):
    """An earlier command has left this core halted."""
    other_core_notes.halted(PROBE, core)
    other_core_notes._own.clear()


@pytest.mark.parametrize("seen", [True, False])
def test_the_reset_command_ends_the_note(tools, monkeypatch, capsys, seen):
    _held()
    reset.FakeJlink(monkeypatch)
    args = ["reset", "--probe-usb-path", "3-4.2", "--project", str(tools)]
    if seen:
        reset._confirm(monkeypatch, [b"*** Booting Zephyr OS ***\n"])
        args += ["--confirm-console", "rfc2217://gw:4001", "--expect", "Zephyr"]
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 0, done.output
    assert EARLIER not in done.output  # it does what the note advises
    # The console shows one core, and nobody has measured that a reset starts the halted one.
    assert [n.reset_sent for n in _notes()] == [True]
    other_core_notes.say(PROBE)
    assert capsys.readouterr().err == ""


def _connected(fake):
    return [s for s in fake.scripts if "connect" in s.splitlines()]


@pytest.mark.parametrize("held, args, allowed", [
    ("m55_hp", {}, False), ("m55_hp", {"core": "m55_hp"}, False), ("m55_hp", {"core": "m55_he"}, True),
    ("m55_he", {}, False), ("m55_he", {"core": "m55_he"}, False), ("m55_he", {"core": "m55_hp"}, True)])
@pytest.mark.parametrize("verb", ["read", "dump", "identify"])
def test_a_probe_connects_only_to_the_core_that_writes(tools, monkeypatch, held, args, allowed, verb):
    _held(held)
    free = args.get("core") or "m55_he"
    fake = probe.FakeJlink(monkeypatch, ap=free[-2:])
    call = {"read": ("0x80010000", "4"), "dump": ("0x80010000", "0x10")}.get(verb, ())
    more = {"dump": {"out": str(tools / "x.bin")}, "identify": {"attach": True}}.get(verb, {})
    rc, _data, issues, lines = probe._run(tools, verb, *call, **args, **more)
    codes = [i.code for i in issues]
    assert ("probe.other-core-held" not in codes) is allowed and bool(_connected(fake)) is allowed
    if allowed:
        port = HE_AP_ADDR if free == "m55_he" else HP_AP_ADDR
        assert verb == "dump" or rc == 0  # this stand-in writes no file
        assert all(f"0x{port:08X}" in s for s in _connected(fake))
        return
    names = {"m55_he": "M55-HE", "m55_hp": "M55-HP"}
    assert rc == 1 and codes == ["probe.other-core-held"] and any(issues[0].message in x for x in lines)
    assert f"An earlier tan halted the {names[held]}" in issues[0].message
    other = "m55_he" if held == "m55_hp" else "m55_hp"
    assert f"again with `--core {other}`." in issues[0].message
    (note,) = _notes()
    assert f"this is another board, delete {note.path}." in issues[0].message


def test_a_probe_without_a_known_port_is_refused(tools, monkeypatch):
    """The build names a part that tan does not know, so J-Link would choose the core."""
    _held()
    fake = probe.FakeJlink(monkeypatch)
    build = probe._manifest(tools)
    for core in ("m55_he", None):
        rc, _data, issues, _l = probe._run(tools, "read", "0x80010000", core=core, build_root=build)
        assert rc == 1 and issues[-1].code == "probe.other-core-held" and _connected(fake) == []
        assert "again with `--core m55_he --sdk-root <alp-sdk checkout>`" in issues[-1].message


@pytest.mark.parametrize("why", ["dp level", "another probe", "reset sent", "no note"])
def test_a_probe_that_can_do_no_harm_is_not_refused(tools, monkeypatch, why):
    if why == "another probe":
        other_core_notes.halted(("42", "9-9"), "m55_hp")
    elif why != "no note":
        _held()
    if why == "reset sent":
        other_core_notes.reset_sent(PROBE)
    probe.FakeJlink(monkeypatch)
    verb = ("identify",) if why == "dp level" else ("read", "0x80010000")
    rc, _data, issues, _l = probe._run(tools, *verb)
    assert rc == 0 and "probe.other-core-held" not in [i.code for i in issues]


# ── the texts that name `tan probe` ─────────────────────────────────────────


def test_after_a_write_each_probe_command_names_the_core_that_writes(tmp_path, monkeypatch):
    """The list of the probes fails after the write, so tan cannot compare it."""
    fake = TwoCores(monkeypatch)
    real = fake._spawn

    def spawn(argv, script, *args, **kw):
        if "ShowEmuList" in script and "write" in fake.log:
            return flash_cmd._Outcome(success=False, returncode=1, stdout="no USB access\n")
        return real(argv, script, *args, **kw)

    jlink_double.put(monkeypatch, spawn)
    out = _he(tmp_path, monkeypatch, probe_kwargs={**_probes(A, C), "probe_usb_path": C.usb_path})
    text = "\n".join([*out[3], *(i.message for i in out[2]), _jlink(out)["freshReadback"]["reason"]])
    assert text.count("tan probe dump") >= 1
    assert text.count("`tan probe") == text.count(" --core m55_he`")


def test_a_raw_write_that_nobody_compared_names_the_core(tmp_path, monkeypatch):
    _marks(monkeypatch, lambda _fake, script: "loadbin" in script)
    fake, out = _raw(tmp_path, monkeypatch)
    assert out[0] == 0 and "release" not in fake.log
    said = _issue(out, "flash.reset-fallback").message
    assert "`tan probe dump ADDR LENGTH --out FILE" in said and " --core m55_he`" in said
    assert _other(out)["reason"] == "reset-in-the-write-session" and NOT_HELD in _codes(out)
