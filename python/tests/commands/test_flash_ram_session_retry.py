# SPDX-License-Identifier: Apache-2.0
"""`tan flash --ram` on the 2026-12-20 E1M-AEN803 M55-HE bench failures:

* tan-cli#1639 -- a JLinkExe crash (rc=139) is repeated a bounded number of times: in the
  DPIDR preflight always, in a session that connects (core check, load, console read) only
  when it ended before the target (tan-cli#1693). Every attempt's transcript is kept.
* tan-cli#1640 -- the preflight refusal says what a RAM-run refused (a RAM load, not an
  MRAM write) and names the probe selector in use.
* tan-cli#1643 -- a `--ram-console` that reports `RESULT FAIL` fails the run.

No hardware: the J-Link is `FakeJlink` from `test_flash_ram`, with scripted answers."""
from __future__ import annotations

import os

import pytest

from tan.commands.jlink_process import Spawned
from tan.core.jlink_probe import JLinkProbe
from tests.core.jlink_crash_transcripts import (
    CONNECTED_BANNER,
    POST_TARGET_CRASH,
    PRE_TARGET_CRASH,
    PRE_TARGET_CRASH_STDERR,
)
from tests.commands.test_flash_ram import (
    DONE,
    SERIAL,
    FakeJlink,
    _codes,
    _manifest,
    _run,
    _setup,
    core_check_out,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

ARMED = _manifest("{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55}")
CRASH = (
    "JLinkExe crashed (rc=139) on attempt 1/3 -- this invocation carries a write operation, "
    "refusing to retry a write, surfacing rc=139\n"
)
BENCH_SERIAL = "000600000000"
UNRECOGNISED = f"S/N: 600000000\nsome unrecognised probe banner\n{DONE}"
#: `(stdout, rc, stderr)` answers built from the bench's own transcripts.
PRE_CRASH = (PRE_TARGET_CRASH, 139, PRE_TARGET_CRASH_STDERR)
POST_CRASH = (POST_TARGET_CRASH, 139, PRE_TARGET_CRASH_STDERR)
REFUSED = ("Processing script file...\nCannot connect to target.\n", 1)
GOOD_ID = (CONNECTED_BANNER + DONE, 0)


class ScriptedJlink(FakeJlink):
    """`FakeJlink` whose preflight and core-check answers are `(stdout, rc)` queues; the
    last answer repeats once the queue runs out."""

    def __init__(self, monkeypatch, *, preflight=(), check=(), halt=(), load=(), read=(),
                 release=(), **kw):
        kw.setdefault("emulators", [BENCH_SERIAL])  # the probe in the recorded transcripts
        super().__init__(monkeypatch, **kw)
        self.preflight, self.check = list(preflight), list(check)
        self.load, self.read = list(load), list(read)
        self.halt, self.release = list(halt), list(release)

    @staticmethod
    def _next(queue):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def _spawn(self, argv, script, timeout, exe, **kw):
        kind = self.kind(script)
        queue = {"preflight": self.preflight, "check": self.check, "load": self.load,
                 "read": self.read, "halt": self.halt, "release": self.release}.get(kind)
        answer = self._next(queue) if queue else None
        if answer is None:  # unscripted, or `None` in the queue: the stock answer
            return super()._spawn(argv, script, timeout, exe, **kw)
        self._record(argv, script, exe)
        out, rc, *err = answer
        return Spawned(stdout=out, stderr="".join(err), returncode=rc)


def _kinds(jl):
    return [jl.kind(s) for s in jl.scripts]


@pytest.fixture(autouse=True)
def _no_wrapper(monkeypatch):
    """A bench shell may carry the board-farm wrapper's variables; these tests set them
    only where they mean to."""
    for key in ("TAN_JLINK_WRAPPER", "JLINK_RUN_PLACE"):
        monkeypatch.delenv(key, raising=False)


HP_CRASH = (
    "AP[2] (APAddr 0x00200000): AHB-AP (IDR: 0x34770008)\nAP[2]: Core found\n" + CRASH
)


# ── tan-cli#1639: retries and kept transcripts ──────────────────────────────


def test_a_crashed_core_check_is_retried_and_its_transcript_kept(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, check=[PRE_CRASH, None])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "check", "check", "halt", "load"]
    jlink = data["entries"][0]["jlink"]
    (failed,) = jlink["failedSessions"]
    assert failed["session"] == "coreCheck" and failed["attempt"] == 1 and failed["rc"] == 139
    assert failed["attempts"] == 2
    with open(failed["transcriptPath"], encoding="utf-8") as fh:
        log = fh.read()
    assert "rc=139" in log and "refusing to retry a write" in log and "mem32 0x58000000" in log
    assert os.path.dirname(failed["transcriptPath"]) == os.path.dirname(jlink["transcriptPath"])
    assert jlink["retriedSessions"] == ["coreCheck"]
    assert "flash.ram-session-retried" in _codes(issues)


def test_a_core_check_that_keeps_crashing_refuses_and_names_the_transcript(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, check=[PRE_CRASH])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-core-unconfirmed"
    assert _kinds(jl) == ["preflight", *["check"] * 3]  # bounded, and nothing was loaded
    entry = data["entries"][0]
    paths = [s["transcriptPath"] for s in entry["jlink"]["failedSessions"]]
    assert len(paths) == 3 and set(paths) == {entry["jlink"]["transcriptPath"]}
    assert os.path.isfile(paths[0])  # one transcript holds every session of the run
    assert f"J-Link transcript: {paths[-1]}" in entry["message"]
    assert "3 failed attempt(s) of 3, last rc=139" in entry["message"]


@pytest.mark.parametrize("place", [None, "e1m-aen-evk-01"])
@pytest.mark.parametrize("crash", [(CRASH, 139), POST_CRASH])
def test_a_core_check_that_crashed_at_the_target_is_not_retried(tmp_path, monkeypatch, crash, place):
    """It holds a `connect`, which can reset the core, so a crash that is not proven to have
    ended before the target is reported (tan-cli#1693)."""
    if place:
        monkeypatch.setenv("JLINK_RUN_PLACE", place)
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, check=[crash, None])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-core-unconfirmed"
    assert _kinds(jl) == ["preflight", "check"]
    assert "1 failed attempt(s) of 1, last rc=139" in data["entries"][0]["message"]


def test_a_core_check_that_did_not_crash_is_not_retried(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, check=[("Cannot connect to target.\nScript processing completed.\n", 1)])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-core-unconfirmed"
    assert _kinds(jl) == ["preflight", "check"]
    assert data["entries"][0]["jlink"]["failedSessions"][0]["rc"] == 1


def test_a_preflight_without_an_id_refuses_with_its_transcript(tmp_path, monkeypatch):
    """J-Link ran to the end and named no SW-DP ID: another try would not change that, so the
    module does not repeat it (tan-cli#1693)."""
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    jl = ScriptedJlink(monkeypatch, preflight=[(UNRECOGNISED, 0), GOOD_ID])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.entry-failed"
    assert _kinds(jl) == ["preflight"]
    entry = data["entries"][0]
    last = entry["jlink"]["failedSessions"][-1]
    with open(last["transcriptPath"], encoding="utf-8") as fh:
        log = fh.read()
    assert "some unrecognised probe banner" in log
    assert "\nSWDReadDP 0\n" in log and "\nconnect\n" not in log  # the saved script
    assert f"J-Link transcript: {last['transcriptPath']}" in entry["message"]


def test_a_preflight_that_reads_another_board_is_refused_at_once(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    jl = ScriptedJlink(monkeypatch, preflight=[("Found SW-DP with ID 0x0BE12477\n", 0)])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.entry-failed"
    assert _kinds(jl) == ["preflight"]
    assert "0x0BE12477" in data["entries"][0]["message"]


def test_another_board_then_a_crash_is_refused_at_once(tmp_path, monkeypatch):
    """The GD32 bridge's 0x0BE12477 shares the AEN probes' serial on the board farm: a
    session that read it and then crashed must not get a second chance to pass."""
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    jl = ScriptedJlink(
        monkeypatch,
        preflight=[("Found SW-DP with ID 0x0BE12477\n" + CRASH, 139),
                   ("Found SW-DP with ID 0x4C013477\n", 0)],
    )
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.entry-failed"
    assert _kinds(jl) == ["preflight"]
    assert "0x0BE12477" in data["entries"][0]["message"]


def test_a_wrapper_refusal_is_not_retried(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    jl = ScriptedJlink(monkeypatch, preflight=[("wrong board: usb path mismatch\n", 96)])
    rc, _data, _issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl) == ["preflight"]


def test_under_the_wrapper_tan_retries_a_preflight_crash(tmp_path, monkeypatch):
    """A wrapper may refuse to retry a script ("refusing to retry a write"); the preflight
    writes nothing and has no `connect`, so tan retries it."""
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-01")
    jl = ScriptedJlink(monkeypatch, preflight=[(CRASH, 139), GOOD_ID])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "preflight", "check", "halt", "load"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["preflightAttempts"] == 2 and jlink["crashRetriesBy"] == "tan"
    assert jlink["wrapperInUse"] is True


def test_the_wrappers_exit_7_in_the_preflight_reads_as_a_crash(tmp_path, monkeypatch):
    """A crash like any other for the module: repeated, because the preflight changes nothing."""
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-01")
    jl = ScriptedJlink(monkeypatch, preflight=[("JLinkExe crashed on every attempt\n", 7)])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl) == ["preflight"] * 3
    assert _codes(issues)[0] == "flash.jlink-crashed"
    assert "wrapper exit 7" in data["entries"][0]["message"]


@pytest.mark.parametrize("label", ["check", "halt", "load"])
def test_the_wrappers_exit_7_in_a_session_that_connects_is_not_retried(tmp_path, monkeypatch, label):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, **{label: [("JLinkExe crashed on every attempt\n", 7), None]})
    rc, _data, _issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl).count(label) == 1


def test_an_unarmed_run_still_reads_the_id_first(tmp_path, monkeypatch):
    """Without a known ID the load must show the ID read here (tan-cli#1693)."""
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "check", "halt", "load"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["preflightAttempts"] == 1
    assert jlink["expectedDpidr"] == "0x4C013477" and jlink["expectedDpidrSource"] == "measured"
    assert "flash.dpidr-preflight-unarmed" in _codes(issues)


# ── tan-cli#1678: a reset during the preflight is reported ──────────────────

# tan sends no `connect` there any more (tan-cli#1693). A reset that J-Link reports
# all the same is still told to the user.

UNDER_RESET = "Attach to CPU failed. Executing connect under reset.\n"


@pytest.mark.parametrize("answers,passes", [
    ([(UNDER_RESET + GOOD_ID[0], 0)], True),
    ([(UNDER_RESET + CRASH, 139), GOOD_ID], False),  # not repeated after a reset
])
def test_a_reset_in_a_preflight_is_reported(tmp_path, monkeypatch, answers, passes):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    ScriptedJlink(monkeypatch, preflight=answers)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert (rc == 0) is passes, (data, issues)
    assert data["entries"][0]["jlink"]["resetFallbacks"] == {
        "resetPin": 0, "connectUnderReset": 1, "sessions": ["preflight"],
    }
    [warn] = [i for i in issues if i.code == "flash.ram-reset-fallback"]
    assert warn.severity == "warning" and "session: preflight" in warn.message


def test_a_reset_in_a_preflight_that_fails_is_reported_after_the_error(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    ScriptedJlink(monkeypatch, preflight=[(UNDER_RESET + "Cannot connect to target.\n", 0)])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[:2] == ["flash.entry-failed", "flash.ram-reset-fallback"]
    assert data["entries"][0]["jlink"]["resetFallbacks"]["sessions"] == ["preflight"]


def test_a_crashed_core_check_that_named_the_hp_is_hp_evidence(tmp_path, monkeypatch):
    for kw in ({}, {"assume_he": True}):
        _setup(tmp_path, monkeypatch)
        jl = ScriptedJlink(monkeypatch, check=[(HP_CRASH, 139), (core_check_out(), 0)])
        rc, data, issues, _l, _s = _run(tmp_path, **kw)
        assert rc == 1 and _codes(issues)[0] == "flash.ram-core-mismatch", kw
        assert _kinds(jl) == ["preflight", "check"]  # not retried, nothing loaded
        check = data["entries"][0]["ram"]["coreCheck"]
        assert check["verdict"] == "hp"
        # The evidence is the attempt that named the HP port.
        assert check["ap"]["apAddr"] == "0x00200000" and check["apVerdict"] == "hp"
        assert data["entries"][0]["jlink"]["attachedCore"]["apAddr"] == "0x00200000"
        assert check["attempts"] == [{
            "attempt": 1, "rc": 139, "verdict": "unreadable", "apAddr": "0x00200000",
            "sessionError": check["attempts"][0]["sessionError"], "crashStage": "after-target",
        }]


def test_every_core_check_attempt_is_reported(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    ScriptedJlink(monkeypatch, check=[PRE_CRASH, PRE_CRASH, None])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    attempts = data["entries"][0]["ram"]["coreCheck"]["attempts"]
    assert [(a["attempt"], a["rc"], a["verdict"]) for a in attempts] == [
        (1, 139, "unreadable"), (2, 139, "unreadable"), (3, 0, "he"),
    ]
    assert attempts[2]["apAddr"] == "0x00300000" and attempts[2]["sessionError"] is None


def test_a_failed_load_is_never_retried(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = FakeJlink(monkeypatch, load_out="J-Link>loadbin x\nSegmentation fault\n")
    rc, _data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert _kinds(jl).count("load") == 1


# ── tan-cli#1639: a crash before any target access (the bench's V9.74 segfault) ──


@pytest.mark.parametrize("place", [None, "e1m-aen-evk-01"])
def test_a_pre_target_preflight_crash_is_retried_and_passes_on_attempt_2(tmp_path, monkeypatch, place):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    if place:
        monkeypatch.setenv("JLINK_RUN_PLACE", place)
    jl = ScriptedJlink(monkeypatch, preflight=[PRE_CRASH, GOOD_ID])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "preflight", "check", "halt", "load"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["preflightAttempts"] == 2
    assert jlink["preTargetCrashRetries"] == [{"session": "preflight", "attempt": 1, "rc": 139}]
    (failed,) = jlink["failedSessions"]
    assert failed["crashStage"] == "before-target"
    with open(failed["transcriptPath"], encoding="utf-8") as fh:
        assert "S/N: 600000000" in fh.read()
    assert "crash" not in jlink
    warning = next(i for i in issues if i.code == "flash.ram-session-retried")
    assert "while opening the emulator" in warning.message


def test_a_pre_target_preflight_crash_on_every_attempt_reports_the_crash(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-01")
    jl = ScriptedJlink(monkeypatch, preflight=[PRE_CRASH])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.jlink-crashed"
    assert _kinds(jl) == ["preflight"] * 3  # bounded; nothing checked or loaded
    entry = data["entries"][0]
    message = entry["message"]
    assert "rc=139" in message and "before any target command ran" in message
    assert "Nothing was loaded" in message
    assert "SW-DP IDR" not in message and "SWD wiring" not in message
    last = entry["jlink"]["failedSessions"][-1]["transcriptPath"]
    assert f"J-Link transcript: {last}" in message
    assert entry["jlink"]["crash"] == {
        "session": "preflight", "rc": 139, "stage": "before-target", "attempts": 3,
        "transcriptPath": last,
    }
    assert len(entry["jlink"]["preTargetCrashRetries"]) == 2


def test_under_the_wrapper_a_post_target_preflight_crash_is_retried_by_tan(tmp_path, monkeypatch):
    """The preflight writes nothing and has no `connect`, so tan repeats it."""
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-01")
    jl = ScriptedJlink(monkeypatch, preflight=[POST_CRASH, GOOD_ID])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "preflight", "check", "halt", "load"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["failedSessions"][0]["crashStage"] == "after-target"
    assert "preTargetCrashRetries" not in jlink


def test_a_post_target_preflight_crash_on_every_attempt_reports_the_crash(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    monkeypatch.setenv("JLINK_RUN_PLACE", "e1m-aen-evk-01")
    jl = ScriptedJlink(monkeypatch, preflight=[POST_CRASH])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl) == ["preflight"] * 3
    assert _codes(issues)[0] == "flash.jlink-crashed"
    entry = data["entries"][0]
    assert "after the session reached the target" in entry["message"]
    assert entry["jlink"]["crash"]["stage"] == "after-target"


def test_a_pre_target_load_crash_is_retried(tmp_path, monkeypatch):
    """Nothing reached the target, so even the load (a write) may run again."""
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, load=[PRE_CRASH, None])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "check", "halt", "load", "load"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["preTargetCrashRetries"] == [{"session": "load", "attempt": 1, "rc": 139}]
    assert jlink["retriedSessions"] == ["load"]
    warning = next(i for i in issues if i.code == "flash.ram-session-retried")
    assert "the failed attempt touched nothing" in warning.message
    assert "cannot change the board" not in warning.message


@pytest.mark.parametrize("place", [None, "e1m-aen-evk-01"])
def test_a_load_that_crashed_after_reaching_the_target_is_never_retried(tmp_path, monkeypatch, place):
    _setup(tmp_path, monkeypatch)
    if place:
        monkeypatch.setenv("JLINK_RUN_PLACE", place)
    jl = ScriptedJlink(monkeypatch, load=[POST_CRASH, None])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert _kinds(jl).count("load") == 1
    assert "preTargetCrashRetries" not in data["entries"][0]["jlink"]


@pytest.mark.parametrize("second", [REFUSED, POST_CRASH])
def test_a_load_retry_that_fails_otherwise_is_not_reported_as_passed(tmp_path, monkeypatch, second):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, load=[PRE_CRASH, second])
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-failed"
    assert _kinds(jl) == ["preflight", "check", "halt", "load", "load"]  # the post-target failure stops it
    jlink = data["entries"][0]["jlink"]
    assert "retriedSessions" not in jlink
    assert "flash.ram-session-retried" not in _codes(issues)
    assert [s["attempt"] for s in jlink["failedSessions"]] == [1, 2]
    assert "(after a retried pre-target JLinkExe crash)" in data["entries"][0]["message"]


def test_a_pre_target_console_read_crash_is_retried(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, read=[PRE_CRASH, None])
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    assert _kinds(jl) == ["preflight", "check", "halt", "load", "read", "read"]
    jlink = data["entries"][0]["jlink"]
    assert jlink["preTargetCrashRetries"] == [{"session": "consoleRead", "attempt": 1, "rc": 139}]
    assert jlink["retriedSessions"] == ["consoleRead"]
    assert data["entries"][0]["ramConsole"]["result"] == "pass"


@pytest.mark.parametrize("second", [REFUSED, POST_CRASH])
def test_a_console_read_retry_that_fails_otherwise_is_not_reported_as_passed(tmp_path, monkeypatch, second):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, read=[PRE_CRASH, second])
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and "RAM console read failed" in data["entries"][0]["message"]
    assert "(after a retried pre-target JLinkExe crash)" in data["entries"][0]["message"]
    assert _kinds(jl) == ["preflight", "check", "halt", "load", "read", "read"]
    jlink = data["entries"][0]["jlink"]
    assert "retriedSessions" not in jlink
    assert "flash.ram-session-retried" not in _codes(issues)


# ── tan-cli#1640: the refusal's wording ─────────────────────────────────────


def test_the_ram_refusal_says_ram_and_names_the_usb_path(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=ARMED)
    unread = f"S/N: {SERIAL.lstrip('0')}\nRead DP register 0 = ERROR\n{DONE}"
    ScriptedJlink(monkeypatch, preflight=[(unread, 0)], emulators=[SERIAL])
    rc, data, _issues, _l, _s = _run(
        tmp_path, probe_usb_path="3-4.3",
        enumerate_probes=lambda: [JLinkProbe("3-4.1", "000603000869"), JLinkProbe("3-4.3", SERIAL)],
    )
    message = data["entries"][0]["message"]
    assert rc == 1
    assert "Refusing to load the image into the RAM of an unidentified board" in message
    assert "MRAM" not in message and "jlink_serial" not in message
    assert "alif_mram_jlink" not in message
    assert "USB port 3-4.3 (--probe-usb-path)" in message


def test_the_ram_refusal_names_the_manifest_serial_when_nothing_else_selects(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, manifest=_manifest(
        "{jlink_flash_device: PART, expect_dpidr: '0x4C013477', jlink_device: Cortex-M55, "
        f"jlink_serial: '{SERIAL}'}}"
    ))
    ScriptedJlink(monkeypatch, preflight=[("Cannot connect to target.\n", 1)], emulators=[SERIAL])
    rc, data, _issues, _l, _s = _run(tmp_path, enumerate_probes=lambda: [JLinkProbe("3-4.1", SERIAL)])
    message = data["entries"][0]["message"]
    assert rc == 1 and "MRAM" not in message
    assert f"serial {SERIAL} (flash_args.jlink_serial)" in message


# ── tan-cli#1643: the console verdict ───────────────────────────────────────


def test_a_result_fail_console_fails_the_run(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, console=b"bench\r\nRESULT FAIL: 1 self-check failure(s)\r\n")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-console-result-fail"
    entry = data["entries"][0]
    assert entry["status"] == "failed"
    assert entry["ramConsole"]["result"] == "fail"
    assert entry["ramConsole"]["resultLine"] == "RESULT FAIL: 1 self-check failure(s)"
    assert "RESULT FAIL: 1 self-check failure(s)" in entry["ramConsole"]["text"]
    assert entry["ram"]["loaded"] is True  # the load itself worked
    # The success path's qualifiers survive the failure (the manifest arms no DPIDR check).
    assert "flash.ram-debugger-detach-clears-trcena" in _codes(issues)
    assert "flash.dpidr-preflight-unarmed" in _codes(issues)


def test_a_tagged_result_fail_line_fails_the_run(tmp_path, monkeypatch):
    """The shapes alp-sdk's own examples print (`[se] RESULT FAIL: ...`)."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, console=b"[se] RESULT FAIL: read_product_info -> -5\r\n")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 1 and _codes(issues)[0] == "flash.ram-console-result-fail"
    assert data["entries"][0]["ramConsole"]["resultLine"] == "[se] RESULT FAIL: read_product_info -> -5"


def test_a_result_pass_console_is_ok_and_says_pass(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch)  # the default console ends `RESULT PASS`
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    assert data["entries"][0]["ramConsole"]["result"] == "pass"


def test_a_console_without_a_verdict_is_ok_and_null(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, console=b"hello\r\n")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    console = data["entries"][0]["ramConsole"]
    assert console["result"] is None and console["resultLine"] is None


@pytest.mark.parametrize("config,named,absent", [
    ("CONFIG_UART_CONSOLE=y\n", "diagnostics.console: ram", "--wait"),
    ("# CONFIG_UART_CONSOLE is not set\n", "--wait", "diagnostics.console"),
    (None, "--wait", "diagnostics.console"),
])
@pytest.mark.parametrize("console", [b"", b"\r\n"])
def test_an_empty_console_warns(tmp_path, monkeypatch, config, named, absent, console):
    """tan-cli#1683: an image that prints to the UART must not look like a pass."""
    _setup(tmp_path, monkeypatch)
    if config is not None:
        (tmp_path / "build" / ".config").write_text(config, encoding="utf-8")
    FakeJlink(monkeypatch, console=console)
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0, (data, issues)
    [warn] = [i for i in issues if i.code == "flash.ram-console-empty"]
    assert warn.severity == "warning" and named in warn.message and absent not in warn.message


def test_no_empty_console_warning_when_text_was_read_or_none_was_asked_for(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, console=b"hello\r\n")
    assert "flash.ram-console-empty" not in _codes(_run(tmp_path, ram_console=True)[2])
    FakeJlink(monkeypatch, console=b"")
    assert "flash.ram-console-empty" not in _codes(_run(tmp_path)[2])


def test_the_model_tier_can_turn_the_gate_off(tmp_path, monkeypatch):
    """`tan model run --device` reads the verdict itself (tan-cli#1387)."""
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, console=b"RESULT FAIL: delta not resolvable\r\n")
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True, ram_result_gate=False)
    assert rc == 0, (data, issues)
    assert data["entries"][0]["ramConsole"]["result"] == "fail"
