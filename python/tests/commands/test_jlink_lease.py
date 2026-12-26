# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: no tan command starts J-Link while a write runs on the same probe, and two commands
never use one probe at the same time. `test_other_commands_random.py` has the same with real
programs."""
from __future__ import annotations

import contextlib
import json
import os

import pytest

from tan.commands import (
    doctor_cmd, doctor_jlink, flash_cmd, jlink_lease, jlink_notes, jlink_running, probe_boot_list,
    probe_cmd, reset_cmd,
)
from tan.commands import jlink_detached as jd
from tan.commands import jlink_runner as jr
from tan.commands.jlink_process import Spawned
from tan.core import flash_backup as backup
from tan.core import jlink_lease_messages as messages
from tan.core.jlink_binary import JlinkBinary
from tan.core.jlink_probe import JLinkProbe, ProbeSelection, probe_set
from tan.core.jlink_session import Kind
from tests.commands import test_flash_ram as ram
from tests.commands.test_flash_sector_guard import _store
from tests.commands.test_probe_boot_list import REGION

SERIAL, PORT = "000999000001", "3-4.2"
PROBE = JLinkProbe(PORT, SERIAL)
DONE = "Script processing completed.\n"
LIST = f"J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link\n{DONE}"
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The waits take no time. `clock.at(seconds, what)`: `what()` is called then."""
    class Clock:
        now, slept, todo = 0.0, [], []

        def at(self, when, what):
            self.todo.append((when, what))

        def sleep(self, seconds):
            self.now += seconds
            self.slept.append(seconds)
            for item in [i for i in self.todo if i[0] <= self.now]:
                self.todo.remove(item)
                item[1]()

    it = Clock()
    it.slept, it.todo = [], []
    monkeypatch.setattr(jlink_lease, "_sleep", it.sleep)
    monkeypatch.setattr(jlink_lease, "_clock", lambda: it.now)
    monkeypatch.setattr(backup, "_LOOK_S", 0.0)
    monkeypatch.setattr(jr, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_notes, "_sleep", lambda _s: None)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    return it


@pytest.fixture
def started(monkeypatch):
    """The scripts of all J-Link starts."""
    seen = []

    def spawn(_argv, script, *_a, **_k):
        seen.append(script)
        return Spawned(LIST if script == jr.LISTING else f"S/N: {SERIAL}\n{DONE}", returncode=0)

    monkeypatch.setattr(jr, "spawn", spawn)
    return seen


def _guard(serial=SERIAL, path=PORT, seen=True):
    selection = ProbeSelection(serial=serial, usb_path=path, source="flag", visible=1 if seen else None)
    probes = (lambda: [PROBE]) if seen else (lambda: None)
    return flash_cmd._ProbeGuard(selection, probe_set(probes()) if seen else None, probes, {})


UNSEEN = {"serial": None, "path": None, "seen": False}


def _runner(tmp_path, title="tan probe dump", **guard):
    return jr.JlinkRunner(JlinkBinary("JLinkExe", "test"), title, str(tmp_path / "log" / "p.log"),
                          _guard(**guard))


READ = jr.Job(Kind.READ, "dump", "connect\nexit\n", repeat=False)


@contextlib.contextmanager
def _other(command, serial=SERIAL, path=PORT, **more):
    holder = jlink_lease.me(command)
    with backup.probe_lock(_store(), serial, path, backup.Holder(
            holder.command, holder.pid, holder.start, **more)) as held:
        assert held
        yield


# ── every command ───────────────────────────────────────────────────────────


@pytest.fixture
def host(tmp_path, monkeypatch):
    ram._setup(tmp_path, monkeypatch)
    monkeypatch.setattr(flash_cmd, "enumerate_jlinks", lambda: [PROBE])
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv(reset_cmd.PLACE_ENV, raising=False)
    monkeypatch.setattr(probe_boot_list, "_region", lambda _run: REGION)
    return tmp_path


def _probe(verb, *args, **kw):
    def run(host):
        _rc, data, issues, _ = probe_cmd._run(
            verb, *args, None, str(host / "build"), SERIAL, None, None, str(host),
            enumerate_probes=lambda: [PROBE], **kw)
        return data["connection"], [(i.code, i.message) for i in issues if i.severity == "error"]
    return run


def _reset(host):
    _rc, data, issues, _ = reset_cmd._run(
        100, SERIAL, None, None, str(host), enumerate_probes=lambda: [PROBE])
    return data["connection"], [(i.code, i.message) for i in issues if i.severity == "error"]


def _ram(host):
    _rc, data, issues, *_ = ram._run(host, probe_serial=SERIAL)
    return data["connection"], [(i.code, i.message) for i in issues if i.severity == "error"]


def _regs(host):
    """With no build: the one in `host` names no part, and then `regs` starts nothing anyway."""
    _rc, data, issues, _ = probe_cmd._run(
        "regs", None, None, "m55_he", str(host / "none"), SERIAL, None, None, str(host),
        enumerate_probes=lambda: [PROBE])
    return data["connection"], [(i.code, i.message) for i in issues if i.severity == "error"]


COMMANDS = {
    "identify": _probe("identify", None, None), "read": _probe("read", "0x0", "4"),
    "dump": _probe("dump", "0x0", "16", out="x.bin"), "boot-list": _probe("boot-list", None, None),
    "regs": _regs, "reset": _reset, "flash --ram": _ram}




@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_starts_j_link_during_a_write(host, monkeypatch, started, command):
    monkeypatch.chdir(host)
    with _other("tan flash"):
        connection, ((code, said),) = COMMANDS[command](host)
    assert started == [] and code == "flash.probe-busy" and connection["cause"] == "probe-busy"
    assert f"`tan flash` (PID {os.getpid()})" in said and "Wait until it has ended" in said
    assert "Ctrl-C" not in said and "tan started no J-Link" in said


@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_starts_j_link_while_an_orphan_writes(host, monkeypatch, started, command):
    monkeypatch.chdir(host)
    _record(host, monkeypatch, jd.Runs.YES)
    connection, ((code, said),) = COMMANDS[command](host)
    assert started == [] and code == "flash.jlink-still-running"
    assert connection["cause"] == "jlink-not-stopped" and "do not end it" in said


@posix
@pytest.mark.parametrize("command", COMMANDS)
def test_each_command_lets_the_probe_go(host, monkeypatch, started, command):
    monkeypatch.chdir(host)
    kept, real = [], jr.JlinkRunner._leased  # else the garbage collector would free the lock
    monkeypatch.setattr(jr.JlinkRunner, "_leased", lambda self, *a: kept.append(self) or real(self, *a))
    COMMANDS[command](host)
    assert started and kept
    with backup.probe_lock(_store(), SERIAL, PORT) as free:
        assert free


@posix
def test_the_connection_test_of_doctor(host, started):
    with _other("tan flash"):
        status, said, _fix = doctor_jlink.connection_verdict(
            doctor_jlink.Commander(str(host / "tools" / "JLinkExe")), str(host), SERIAL)
    assert started == [] and status == "warn" and "`tan flash`" in said


# ── the wait ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("after, said", [(0.5, 0), (5.0, 1)])
def test_tan_waits_for_a_short_command(tmp_path, started, clock, capsys, after, said):
    with contextlib.ExitStack() as other:
        other.enter_context(_other("tan probe identify"))
        clock.at(after, other.close)
        runner = _runner(tmp_path)
        assert runner.run(READ).ok
    assert len(started) == 2 and after <= clock.now < after + 1
    assert capsys.readouterr().err.count("tan waits up to 10 s for its end") == said


def test_after_ten_seconds_tan_refuses(tmp_path, started, clock):
    runner = _runner(tmp_path)
    with _other("tan probe dump"):
        res = runner.run(READ)
    assert res.refused and started == [] and 10 <= clock.now < 11
    assert res.message() == (
        f"Another tan command, `tan probe dump` (PID {os.getpid()}), uses the same J-Link probe, so tan "
        "started no J-Link. Wait until it has ended and run the same command again.")
    assert runner.run(READ).ok  # and the next session of this command may try again


def test_a_flash_does_not_wait_for_another_flash(clock):
    """It would write a second program over the first one without a word."""
    for command, waits in (("tan flash", False), ("tan reset", True)):
        clock.slept.clear()
        with _other(command), contextlib.ExitStack() as locks, pytest.raises(jlink_lease.Busy):
            jlink_lease.lock(locks, _store(), (SERIAL, PORT), jlink_lease.me(backup.FLASH))
        assert bool(clock.slept) is waits


def test_a_name_of_a_tan_that_has_ended_is_not_told(tmp_path, started):
    with backup.probe_lock(_store(), SERIAL, PORT, backup.Holder("tan flash", os.getpid(), "old")):
        said = _runner(tmp_path).run(READ).message()
    assert said.startswith("Another tan command uses the same J-Link probe")


@pytest.mark.parametrize("theirs, ours, how", [
    ((None, None), {}, messages.UNNAMED_PROBE),
    ((SERIAL, None), {}, messages.SAME_SERIAL),
    ((SERIAL, PORT), {"path": None, "seen": False}, messages.SAME_SERIAL),
    ((SERIAL, PORT), UNSEEN, messages.WE_UNNAMED),
    ((None, None), UNSEEN, messages.SAME_PROBE),
    (("7", None), UNSEEN, messages.WE_UNNAMED),
    ((SERIAL, "3-4.9"), {}, None), (("7", None), {}, None), (("7", PORT), {}, None),
    (("7", None), {"path": None, "seen": False}, None)])
def test_which_probes_can_be_the_same(tmp_path, started, theirs, ours, how):
    with _other("tan probe dump", *theirs):
        res = _runner(tmp_path, **ours).run(READ)
    assert res.refused is (how is not None) and bool(started) is (how is None)
    assert how is None or how in res.message()
    assert ("--probe-serial" in (res.message() or "")) is (how == messages.WE_UNNAMED)


def test_a_command_that_learned_its_probe_lets_the_others_go_on(tmp_path, started):
    runner = _runner(tmp_path, **UNSEEN)
    assert runner.run(READ).ok
    with backup.probe_lock(_store(), None, None) as unnamed:
        assert unnamed
    with backup.probe_lock(_store(), SERIAL, None) as named:
        assert not named


def test_a_name_whose_lock_cannot_be_made_does_not_cost_the_lock_before(tmp_path, monkeypatch, started):
    """For example a lock file of root: the unnamed lock still keeps the others away."""
    real = backup.probe_lock

    def lock(store, serial, *a):
        if serial:
            raise backup.StoreError("a file of root")
        return real(store, serial, *a)

    monkeypatch.setattr(backup, "probe_lock", lock)
    runner = _runner(tmp_path, **UNSEEN)
    assert runner.run(READ).ok and len(started) == 2
    path = backup.lock_path(_store(), None, None)
    with real(_store(), None, None) as unnamed:
        assert not unnamed
    runner.lease.only_reads()
    assert backup.holder_of(path).only_reads
    runner.close()
    with real(_store(), None, None) as unnamed:
        assert unnamed


def test_another_command_takes_the_probe_that_the_list_tells(tmp_path, monkeypatch, started):
    """It has started before this one, so only its own lock shows it."""
    other = contextlib.ExitStack()
    real = jr.JlinkRunner._check_probe

    def check(self, *a):
        done = real(self, *a)
        other.enter_context(_other("tan reset", path=None))
        return done

    monkeypatch.setattr(jr.JlinkRunner, "_check_probe", check)
    with other:
        res = _runner(tmp_path, **UNSEEN).run(READ)
    assert res.refused and started == [jr.LISTING]


# ── what an earlier tan left ────────────────────────────────────────────────


def _record(tmp_path, monkeypatch, runs, *, wrapper=True, session=True, write_ended=False, **names):
    """The record of a write whose tan was killed."""
    probe = {"probe_serial": SERIAL, "usb_path": PORT, **names}
    record = backup.save_record(
        _store(), "m55_hp", [], {}, chip_id=None, wrapper=wrapper, jlink_may_run=True, **probe)
    if session:
        (folder := tmp_path / "session").mkdir()
        record = backup.set_session(record, str(folder))
    if write_ended:
        record = backup.set_session(record, None)
    monkeypatch.setattr(jd, "session_runs", lambda _folder: runs)
    return record


@pytest.mark.parametrize("runs, listed, more, refused", [
    (jd.Runs.YES, False, {}, True), (jd.Runs.UNKNOWN, False, {}, True),
    (jd.Runs.NO, True, {}, False),
    (jd.Runs.YES, False, {"probe_serial": "7"}, False),
    (jd.Runs.YES, False, {"probe_serial": None, "usb_path": None}, True),
    (None, False, {"session": False, "wrapper": False}, False),
    (None, True, {"session": False, "wrapper": False}, True),
    (None, False, {"session": False, "wrapper": True}, True)])
def test_the_write_of_a_killed_tan(
        tmp_path, monkeypatch, started, runs, listed, more, refused):
    record = _record(tmp_path, monkeypatch, runs, **more)
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: listed)
    res = _runner(tmp_path).run(READ)
    assert res.refused is refused and bool(started) is not refused
    if refused:
        assert "eep the board" in res.message()
        assert ("--jlink-ended" in res.message()) is (runs is not jd.Runs.YES and not listed)
    # Only `tan flash` changes a record.
    (now,) = backup.read_store(_store())[0]
    assert now == record


@pytest.mark.parametrize("programs, end", [
    (["ssh (PID 12)"], "end that program if no other work needs it"),
    (["JLinkExe (PID 12)"], "you may end that program")])
def test_a_write_that_is_over_is_not_called_running(tmp_path, monkeypatch, started, programs, end):
    """The wrapper has left a helper that keeps the session, perhaps for hours."""
    _record(tmp_path, monkeypatch, jd.Runs.YES)
    monkeypatch.setattr(jd, "left_by", lambda _folder: (programs, "/x/stdout.log", True))
    res = _runner(tmp_path).run(READ)
    assert res.refused and started == []
    said = res.message()
    assert "The write is over" in said and end in said and programs[0] in said
    assert "do not end it" not in said and "may be writing" not in said
    assert "tan started no J-Link" in said and "wrote nothing" not in said


@pytest.mark.parametrize("runs, over", [
    (jd.Runs.YES, False), (jd.Runs.YES, True), (jd.Runs.UNKNOWN, False)])
def test_another_board_has_a_way_out(tmp_path, monkeypatch, started, runs, over):
    """As on Windows and macOS: tan does not see the probes."""
    _record(tmp_path, monkeypatch, runs, probe_serial="7", usb_path=None)
    monkeypatch.setattr(jd, "left_by", lambda _folder: ([], "x.log", over))
    res = _runner(tmp_path, **UNSEEN).run(READ)
    assert res.refused and started == []
    assert "serial number 7. With `--probe-serial`, tan can tell them apart" in res.message()
    assert _runner(tmp_path, path=None, seen=False).run(READ).ok and started
    res = _runner(tmp_path, serial="7", path=None, seen=False).run(READ)
    assert res.refused and "With `--probe-serial`" not in res.message()


def _no_lock(monkeypatch):
    def no_lock(*_a, **_k):
        raise backup.StoreError("the folder is read-only")

    monkeypatch.setattr(backup, "probe_lock", no_lock)


@pytest.mark.parametrize("runs, refused", [
    (jd.Runs.YES, True), (jd.Runs.UNKNOWN, True), (jd.Runs.NO, False)])
def test_a_write_that_tan_sees_counts_without_the_lock(
        tmp_path, monkeypatch, started, capsys, runs, refused):
    _record(tmp_path, monkeypatch, runs)
    _no_lock(monkeypatch)
    res = _runner(tmp_path).run(READ)
    assert res.refused is refused and bool(started) is not refused
    assert ("the folder is read-only" in capsys.readouterr().err) is not refused


@pytest.mark.parametrize("serial, path, refused", [
    (SERIAL, PORT, True), (SERIAL, None, True), (None, None, True), ("7", None, False)])
def test_a_flash_that_works_counts_without_the_lock(
        tmp_path, monkeypatch, started, serial, path, refused):
    with _other("tan flash", serial, path):
        _no_lock(monkeypatch)
        res = _runner(tmp_path).run(READ)
    assert res.refused is refused and bool(started) is not refused
    assert not refused or f"`tan flash` (PID {os.getpid()})" in res.message()


@posix
def test_a_state_folder_that_is_read_only(tmp_path, monkeypatch, started):
    """The lock file of the probe cannot be made, and the orphan is there to see."""
    _record(tmp_path, monkeypatch, jd.Runs.YES)
    monkeypatch.setattr(backup, "exclusive_lock", lambda path: (_ for _ in ()).throw(
        PermissionError(13, "Permission denied", str(path))))
    assert _runner(tmp_path).run(READ).refused and started == []


def _damage(record, how):
    path = record.path / backup.MANIFEST
    raw = json.loads(path.read_text(encoding="utf-8"))
    if how == "newer":
        raw["formatVersion"] = 99
    elif how == "checksum":
        raw["entry"] = "x"
    path.write_text("{" if how == "cut off" else json.dumps(raw), encoding="utf-8")


@pytest.mark.parametrize("how", ["newer", "checksum", "cut off"])
@pytest.mark.parametrize("runs", [jd.Runs.YES, jd.Runs.UNKNOWN, jd.Runs.NO])
def test_a_record_that_tan_cannot_read(tmp_path, monkeypatch, started, capsys, how, runs):
    record = _record(tmp_path, monkeypatch, runs, session=False)
    session = _store().parent / "jlink-sessions" / "jlink-1"
    session.mkdir(parents=True)
    _damage(backup.set_session(record, str(session)), how)
    skipped = jlink_lease.write_runs()
    assert (skipped == messages.EARLIER_RUNS) is (runs is jd.Runs.YES)
    runner = _runner(tmp_path)
    res = runner.run(READ)
    assert res.refused is (runs is jd.Runs.YES) and bool(started) is not res.refused
    if not res.refused:
        assert runner.run(READ).ok
    assert capsys.readouterr().err.count(str(record.path)) == (0 if res.refused else 1)


def test_all_records_that_tan_cannot_read_are_one_line(tmp_path, monkeypatch, started, capsys):
    records = [_record(tmp_path, monkeypatch, jd.Runs.NO, session=False) for _ in range(3)]
    for record in records:
        _damage(record, "checksum")
    runner = _runner(tmp_path)
    assert runner.run(READ).ok and runner.run(READ).ok
    (line,) = capsys.readouterr().err.splitlines()
    assert all(str(record.path) in line for record in records)
    assert "If no flash was interrupted, move these folders to another place." in line


@pytest.mark.parametrize("how, refused", [("newer", False), ("cut off", True)])
def test_a_record_of_another_probe_that_tan_cannot_read(tmp_path, monkeypatch, started, how, refused):
    record = _record(tmp_path, monkeypatch, jd.Runs.YES, session=False, probe_serial="7")
    session = _store().parent / "jlink-sessions" / "jlink-1"
    session.mkdir(parents=True)
    _damage(backup.set_session(record, str(session)), how)
    assert _runner(tmp_path).run(READ).refused is refused


def test_a_session_whose_tan_was_killed_leaves_its_note(tmp_path, monkeypatch, started):
    """SIGKILL: nothing of tan runs after it."""
    kept = []

    def spawn(_argv, script, *_a, listener, extra_env, **_k):
        listener.started(os.getpid())
        kept[:] = [(p, p.read_text(encoding="utf-8")) for p in jlink_notes._store().glob("*.json")]
        ((path, text),) = kept
        assert json.loads(text)["pid"] == os.getpid() and path.stem in extra_env.values()
        return Spawned(LIST if script == jr.LISTING else f"S/N: {SERIAL}\n{DONE}", returncode=0)

    good = jr.spawn
    monkeypatch.setattr(jr, "spawn", spawn)
    runner = _runner(tmp_path)
    assert runner.run(READ).ok and not [*jlink_notes._store().glob("*.json")]
    runner.close()
    ((path, text),) = kept
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(jr, "spawn", good)
    res = _runner(tmp_path).run(READ)  # "its J-Link" is this very process, so it still runs
    assert res.refused and started == [] and "tan started no J-Link" in res.message()


def test_a_probe_that_does_not_come_back(tmp_path, monkeypatch, started):
    jlink_notes.left_early((SERIAL, PORT))
    monkeypatch.setattr(jr, "wait_until_stable", lambda *_a: False)
    runner = _runner(tmp_path)
    res = runner.run(READ)
    assert res.refused and started == [] and jr.refusal(runner.guard) == "verify-failed"


def test_without_a_state_folder_a_command_still_works(tmp_path, monkeypatch, started, capsys):
    def no_folder(*_a, **_k):
        raise backup.StoreError("the disk is full")

    monkeypatch.setattr(backup, "probe_lock", no_folder)
    runner = _runner(tmp_path)
    assert runner.run(READ).ok and runner.run(READ).ok
    assert capsys.readouterr().err.count("the disk is full") == 1


# ── a RAM run that only reads by now ────────────────────────────────────────


@pytest.mark.parametrize("stdout, reads", [
    ("J-Link>loadbin x 0x0, noreset\n", False), ("J-Link>loadbin x\nJ-Link>go\n", True)])
def test_a_ram_run_past_its_load_says_so(tmp_path, monkeypatch, stdout, reads):
    said = []

    def spawn(_argv, script, *_a, listener, **_k):
        if script == jr.LISTING:
            assert listener.heard is None
            return Spawned(LIST, returncode=0)
        assert listener.heard(stdout) is reads
        said.append(_runner(tmp_path).run(READ).message())
        return Spawned(f"S/N: {SERIAL}\nFound SW-DP with ID 0x4C013477\n{DONE}", returncode=0)

    monkeypatch.setattr(jr, "spawn", spawn)
    _runner(tmp_path, "tan flash --ram [m55_he]").run(jr.Job(
        Kind.RAM_LOAD, "ram-load", "loadbin x\ngo\n", expected_dpidr="0x4C013477",
        check=lambda _f: None, identify=lambda: True))
    assert "`tan flash --ram [m55_he]` (PID" in said[0]
    assert ("you can also end it with Ctrl-C" in said[0]) is reads


# ── doctor ──────────────────────────────────────────────────────────────────


@pytest.fixture
def no_wait(clock, monkeypatch):
    def fail(*_a):
        pytest.fail("doctor must not wait")

    for module in (jlink_lease, jlink_notes, jr):
        monkeypatch.setattr(module, "_sleep", fail)


@pytest.mark.parametrize("who, skipped", [
    ("tan flash", True), ("tan probe dump", False), ("orphan", True), ("unknown", True), ("over", False),
    (None, False)])
def test_doctor_reads_no_version_during_a_write(
        tmp_path, monkeypatch, started, no_wait, who, skipped):
    """Any probe counts, and the lock itself is not touched: that could stop a `tan flash`."""
    monkeypatch.setattr(backup, "exclusive_lock", backup.exclusive_lock)
    with contextlib.ExitStack() as other:
        if who in ("orphan", "unknown", "over"):
            _record(tmp_path, monkeypatch, jd.Runs.UNKNOWN if who == "unknown" else jd.Runs.YES,
                    probe_serial="7", usb_path=None)
            monkeypatch.setattr(jd, "left_by", lambda _folder: ([], "x.log", who == "over"))
        elif who:
            other.enter_context(_other(who, "7", None))
        monkeypatch.setattr(backup, "exclusive_lock", lambda *_a: pytest.fail("a lock"))
        banner = doctor_jlink.jlink_banner("JLinkExe")
        monkeypatch.undo()
    assert bool(started) is not skipped and doctor_jlink.banner_version(banner) is None
    check = doctor_jlink.skipped_check("/x/JLinkExe", banner)
    assert (check is not None) is skipped
    if skipped:
        (issue,) = doctor_cmd.checks_to_issues([check])
        assert (issue.code, issue.severity) == ("doctor.jlink-version-skipped", "info")
        assert "not on PATH" not in issue.message and check.status == "unknown" and check.fix is None
        assert doctor_cmd.exit_code_for([check]) == 0


def test_nobody_else_has_the_name_of_a_lock_that_is_free():
    with _other("tan flash"):
        assert jlink_lease.write_runs() == f"`tan flash` (PID {os.getpid()}) works now"
    assert jlink_lease.write_runs() is None
