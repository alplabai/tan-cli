# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1749: a read over the bus can leave the debug port stuck when the core restarts during
it, and the next connection then resets the board. So tan's own checks read nothing in 0x50000000
to 0x5FFFFFFF: the banner of J-Link names the core. No hardware: `ScriptedJlink` answers."""
from __future__ import annotations

import os
import re

import pytest

from tan.commands import flash_ram, jlink_runner, probe_cmd
from tan.commands.jlink_process import Spawned
from tan.core import jlink_session as js
from tan.core.jlink_probe import JLinkProbe
from tests.commands.test_flash_ram import (
    CLEAN_LOAD, DONE, HALT_OUT, RELEASE_OUT, _codes, _run, core_check_out, _setup as setup,
)
from tests.commands.test_flash_ram_halt import CHECKED, FAILS, PROBE, STILL
from tests.commands.test_flash_ram_session_retry import (
    BENCH_SERIAL, PRE_CRASH, ScriptedJlink, _kinds,
)
from tests.core.jlink_pin import ACCEPTED, honour_pin

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

E8 = "alif:ensemble:e8"
PIN = ("exec CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00300000\n"
       "exec CORESIGHT_SetIndexAHBAPToUse = 0\n")
CHECK = PROBE + honour_pin(PIN, core_check_out())
BEFORE = ["preflight", "check"]
#: the issues of every good run here: the SW-DP ID of the E8 is known
USUAL = ["flash.ram-debugger-detach-clears-trcena"]
ANOTHER = STILL.replace("the board", "the core that J-Link attached to")
#: what a wrapper around J-Link writes to stderr
WRAPPER = "wrapper: using install /opt/example\nwrapper: 1 start\n"
OTHER_PORT = ("0x00300000", "0x00400000")
RESET = "Attach to CPU failed. Executing connect under reset.\n"


def _setup(tmp_path, monkeypatch, silicon=E8):
    """`setup` with the part, so that the scripts carry the real pin of the access port."""
    setup(tmp_path, monkeypatch)
    stub = flash_ram._load_apertures

    def apertures(ctx, core, silicon_out):
        silicon_out.append(silicon)
        return stub(ctx, core)

    monkeypatch.setattr(flash_ram, "_load_apertures", apertures)


def _go(tmp_path, monkeypatch, *, assume_he=False, silicon=E8, **kw):
    _setup(tmp_path, monkeypatch, silicon)
    jl = ScriptedJlink(monkeypatch, **kw)
    rc, data, issues, _l, _s = _run(tmp_path, assume_he=assume_he)
    return jl, rc, data["entries"][0], issues, data


def _probe(tmp_path, verb, **kw):
    """`tan probe` without a manifest: the core name alone pins the port of the E8."""
    return probe_cmd._run(
        verb, None, None, "m55_he", str(tmp_path / "none"), None, None, None, str(tmp_path),
        enumerate_probes=lambda: [JLinkProbe("3-4.2", BENCH_SERIAL)], **kw)


def _bus_reads(script):
    return [ln for ln in script.splitlines()
            if re.match(r"(mem\d*|savebin)\b.* 0x5[0-9A-Fa-f]{7}\b", ln)]


def _spawn_with(monkeypatch, jl, at, **fields):
    """The sessions of the kind `at` end with these fields of `Spawned`."""
    def spawn(argv, script, *args, **kw):
        out = jl._spawn(argv, script, *args, **kw)
        if jl.kind(script) == at:
            for name, value in fields.items():
                setattr(out, name, value)
        return out

    monkeypatch.setattr(jlink_runner, "spawn", spawn)


# ── no read, no stuck port ──────────────────────────────────────────────────


class StickyPort(ScriptedJlink):
    """The core restarts during every read in 0x50000000 to 0x5FFFFFFF: the read fails, and the
    next `connect` resets the board."""

    stuck, resets = False, 0

    def _spawn(self, argv, script, *args, **kw):
        out = super()._spawn(argv, script, *args, **kw)
        if "connect" in script.splitlines():
            if self.stuck:
                self.stuck, self.resets = False, self.resets + 1
                return Spawned(f"{PROBE}{RESET}Cannot connect to target.\n\n{DONE}", returncode=1)
            if _bus_reads(script):
                self.stuck = True
                out.stdout = out.stdout.replace(DONE, f"Could not read memory.\n\n{DONE}")
        return out


@pytest.mark.parametrize("identify", [False, True])
def test_a_port_that_sticks_after_a_bus_read_never_sticks(tmp_path, monkeypatch, identify):
    _setup(tmp_path, monkeypatch)
    jl = StickyPort(monkeypatch)
    if identify:
        rc, data, _i, _l = _probe(tmp_path, "identify", attach=True)
        assert rc == 0 and data["identity"]["core"] == "he"
        assert _kinds(jl) == BEFORE  # one connect
        assert data["identity"]["attached"]["apAddrSource"] == "pinned"
    rc, data, issues, _l, _s = _run(tmp_path, ram_console=True)
    assert rc == 0 and data["entries"][0]["ram"]["loaded"] and _codes(issues) == USUAL
    assert jl.resets == 0 and not jl.stuck
    connected = [s for s in jl.scripts if "connect" in s.splitlines()]
    assert connected and all(PIN in s for s in connected)
    assert [r for s in jl.scripts for r in _bus_reads(s)] == []


def test_the_plan_and_regs_have_no_bus_read_either(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)
    _rc, data, _i, _l, _s = _run(tmp_path, dry_run=True)
    plan = "\n".join(data["entries"][0]["plan"]["coreCheckScript"])
    assert PIN.strip() in plan and _bus_reads(plan) == []
    _probe(tmp_path, "regs")
    state = jl.scripts[-1]
    assert PIN in state and state.count("mem32 0xE000EDF0, 0x1") == 2 and _bus_reads(state) == []


# ── what the banner must show ───────────────────────────────────────────────


@pytest.mark.parametrize("change,verdict,why", [
    (("CPUID register: 0x411FD220", "CPUID register: 0x410FD210"), "conflict",
     "the core that J-Link found reports CPUID 0x410FD210 and not 0x411FD220"),
    (("CPUID register: 0x411FD220\n", ""), "unidentified", "J-Link did not report the CPUID"),
    (("Found SW-DP with ID 0x4C013477\n", ""), "unidentified",
     "J-Link did not report the chip ID (SW-DP)"),
    ((ACCEPTED, ""), "unidentified",
     "J-Link did not report that it used the access port that tan gave it"),
    # another CPUID counts first, also when the map line is missing too
    ((f"{ACCEPTED}AP[0]: Core found\nCPUID register: 0x411FD220",
      "AP[0]: Core found\nCPUID register: 0x410FD210"), "conflict",
     "the core that J-Link found reports CPUID 0x410FD210 and not 0x411FD220"),
    ((f"{ACCEPTED}AP[0]:", "AP[3] (APAddr 0x00300000): AHB-AP (IDR: 0x34770008)\nAP[3]:"),
     "unidentified", "J-Link did not report that it used the access port that tan gave it"),
])
@pytest.mark.parametrize("assume_he", [False, True])
def test_the_e8_needs_the_whole_banner(tmp_path, monkeypatch, change, verdict, why, assume_he):
    out = CHECK.replace(*change)
    assert out != CHECK
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, check=[(out, 0)], assume_he=assume_he)
    check = entry["ram"]["coreCheck"]
    assert check["verdict"] == verdict and check.get("problem") == why
    if assume_he and verdict == "unidentified":
        assert check["assumed"] is True and "halt" in _kinds(jl)
        return
    assert rc == 1 and _kinds(jl) == BEFORE
    assert "flash.ram-core-unconfirmed" in _codes(issues) and (why or "") in entry["message"]
    assert ("--assume-he" in entry["message"]) == (verdict == "unidentified")
    assert ("not overridable" in entry["message"]) == (verdict == "conflict")
    assert ("the part in the project" in entry["message"]) == (verdict == "conflict")
    assert ("Another J-Link version" in entry["message"]) == (verdict == "unidentified")
    assert "J-Link named no Core-found" not in entry["message"]


def test_the_basis_names_only_the_port_as_what_tells_the_cores_apart(tmp_path, monkeypatch):
    _jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch)
    check = entry["ram"]["coreCheck"]
    assert rc == 0 and check["verdict"] == "he" and check["itcmVerdict"] == "not-checked"
    assert check["ap"]["apAddrSource"] == "pinned"
    assert "Only the port address tells the HE from the HP" in check["basis"]


@pytest.mark.parametrize("address,code", [
    ("0x00300000", None), ("0x00200000", "flash.ram-core-mismatch"),
    ("0x00400000", "flash.ram-core-unconfirmed")])
def test_a_part_without_a_pin_goes_by_the_port_that_jlink_names(
        tmp_path, monkeypatch, address, code):
    out = core_check_out(address).replace("CPUID register: 0x411FD220\n", "")
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, silicon="alif:ensemble:e7", check=[(PROBE + out, 0)])
    assert "CORESIGHT_AddAP" not in jl.scripts[1]
    assert (rc == 0) == (code is None), entry["message"]
    assert code is None or code in _codes(issues)


# ── the texts ───────────────────────────────────────────────────────────────


def test_a_failed_attach_tells_the_reset_and_no_wrong_advice(tmp_path, monkeypatch):
    out = f"{PROBE}{RESET}Cannot connect to target.\n\n{DONE}"
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, check=[(out, 1)])
    message = entry["message"]
    assert rc == 1 and _kinds(jl) == BEFORE and "flash.ram-core-unconfirmed" in _codes(issues)
    assert message.startswith(
        "ram_run[m55_he]: J-Link reset the board while it connected, and could not connect to the "
        "core. The board was reset, so Linux, if it was running, restarted too. "
        "The board needs no power cycle. Run "
        "the command again.")
    assert "Nothing was loaded." in message
    assert "cable" not in message and "off and on" not in message and "assume-he" not in message


def test_the_session_error_has_the_words_of_jlink_and_not_of_a_wrapper(tmp_path, monkeypatch):
    out = CHECK.replace(DONE, f"Something new.\n\n{DONE}")
    _jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, check=[(out, 1, WRAPPER)])
    said = entry["ram"]["coreCheck"]["attempts"][0]["sessionError"]
    assert rc == 1 and "Something new." in said and "wrapper" not in said


@pytest.mark.parametrize("at,answer", [("check", (CHECK, 1)), ("halt", FAILS["v1016"])])
@pytest.mark.parametrize("timed_out", [False, True])
def test_a_failed_session_tells_once_that_jlink_may_still_run(
        tmp_path, monkeypatch, at, answer, timed_out):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, **{at: [answer]})
    _spawn_with(monkeypatch, jl, at, stopped=False, timed_out=timed_out)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _codes(issues).count("probe.jlink-not-stopped") == 1
    assert data["entries"][0]["message"].count("End the J-Link process") == 1


@pytest.mark.parametrize("assume_he", [False, True])
def test_a_jlink_that_may_still_run_is_the_advice_and_not_the_flag(
        tmp_path, monkeypatch, assume_he):
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, check=[(CHECK.replace(ACCEPTED, ""), 0)])
    _spawn_with(monkeypatch, jl, "check", stopped=False)
    rc, data, _i, _l, _s = _run(tmp_path, assume_he=assume_he)
    message = data["entries"][0]["message"]
    assert rc == 1 and _kinds(jl) == BEFORE and "--assume-he" not in message
    assert message.endswith(f"{js.MAY_STILL_RUN} Then run the command again.")


def test_a_good_halt_beside_a_jlink_that_may_still_run_names_it(tmp_path, monkeypatch):
    """`tan reset` could not open the probe either."""
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch)
    _spawn_with(monkeypatch, jl, "halt", stopped=False)
    rc, data, issues, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl)[-1] == "halt"
    assert _codes(issues).count("probe.jlink-not-stopped") == 1
    assert data["entries"][0]["message"] == (
        "ram_run[m55_he]: nothing was loaded, because tan could not check that the core stays "
        f"halted. {js.MAY_STILL_RUN} Then run the command again.{CHECKED}")


# ── the core that tan may have left halted ──────────────────────────────────


def test_a_halt_check_at_another_access_port_loads_nothing(tmp_path, monkeypatch):
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, halt=[((PROBE + HALT_OUT).replace(*OTHER_PORT), 0)])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt"] and "flash.ram-failed" in _codes(issues)
    assert entry["ram"]["haltCheck"]["halted"] is False
    assert entry["message"].endswith(ANOTHER)


def test_a_failed_halt_at_another_access_port_is_not_tried_again(tmp_path, monkeypatch):
    out, status = FAILS["v974"]
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, halt=[(out.replace(*OTHER_PORT), status)])
    assert OTHER_PORT[0] in out and rc == 1 and _kinds(jl) == [*BEFORE, "halt"]
    assert entry["message"].endswith(ANOTHER)


def test_a_release_at_another_access_port_does_not_count(tmp_path, monkeypatch):
    _jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, load=[PRE_CRASH],
        release=[((PROBE + RELEASE_OUT).replace(*OTHER_PORT), 0)])
    assert rc == 1 and entry["message"].endswith(CHECKED)


def test_an_assumed_core_at_an_unknown_port_is_still_the_checked_one(tmp_path, monkeypatch):
    """The core check did not name the M55-HE, so that port is no other place."""
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, assume_he=True, load=[PRE_CRASH],
        check=[(PROBE + core_check_out(OTHER_PORT[1]), 0)],
        halt=[((PROBE + HALT_OUT).replace(*OTHER_PORT), 0)],
        release=[((PROBE + RELEASE_OUT).replace(*OTHER_PORT), 0)])
    assert rc == 1 and _kinds(jl)[-1] == "release"
    assert "may still be halted" not in entry["message"]


#: V10.16 halted the core and stopped at a later command, so not at `SetRestartOnClose`
STOPPED = HALT_OUT.partition("E000EDF0 = 00130003")[0] + f"Could not read memory.\n\n{DONE}"
#: the start of a session that reached the target, without the echo of `halt`
LOST = PROBE + HALT_OUT.partition("J-Link>halt\n")[0]


@pytest.mark.parametrize("answer", [(PROBE + STOPPED, 1), (LOST, 139), (LOST, 1), ("", 139)])
@pytest.mark.parametrize("runs", [True, False])
def test_a_core_that_a_cut_off_session_may_have_halted_is_let_go(
        tmp_path, monkeypatch, answer, runs):
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, halt=[answer],
        release=[(PROBE + (RELEASE_OUT if runs else HALT_OUT), 0)])
    assert rc == 1 and _kinds(jl) == [*BEFORE, "halt", "release"]
    assert entry["message"].endswith(STILL) != runs


@pytest.mark.parametrize("answer", [PRE_CRASH, FAILS["v1016"]])
def test_no_release_when_the_core_was_provably_not_halted(tmp_path, monkeypatch, answer):
    jl, rc, _e, _i, _d = _go(tmp_path, monkeypatch, halt=[answer])
    assert rc == 1 and "release" not in _kinds(jl)


START = "SEGGER J-Link Commander V10.16 (Compiled Jan  1 2026 00:00:00)\n"
HALTED_ONCE = START + PROBE + HALT_OUT.partition("J-Link>exit")[0]


@pytest.mark.parametrize("first,runs_on", [
    (HALTED_ONCE + START, True),  # a crash behind `exec SetRestartOnClose = 0`
    (HALTED_ONCE, True),  # and the first line of the second start is lost
    (START + LOST + START, True),  # the echo of `halt` is lost
    (START, False),
])
def test_a_second_start_in_one_output_does_not_hide_a_halted_core(
        tmp_path, monkeypatch, first, runs_on):
    out, status = FAILS["v1016"]
    jl, rc, _e, _i, _d = _go(tmp_path, monkeypatch, halt=[(first + out, status)])
    assert rc == 1 and "load" not in _kinds(jl) and ("release" in _kinds(jl)) == runs_on


ENDED = [
    ({"timed_out": True}, True),
    ({"timed_out": True, "hung": True, "idle": False}, True),
    ({"timed_out": True, "hung": True, "idle": True}, False),
]


@pytest.mark.parametrize("ended,runs_on", ENDED)
def test_a_session_that_tan_ended_is_a_proof_only_when_the_probe_was_idle(
        tmp_path, monkeypatch, ended, runs_on):
    """J-Link can go on between tan's last look at the output and the stop."""
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, halt=[PRE_CRASH])
    _spawn_with(monkeypatch, jl, "halt", **ended)
    rc, _d, _i, _l, _s = _run(tmp_path)
    assert rc == 1 and ("release" in _kinds(jl)) == runs_on


@pytest.mark.parametrize("ended,changed", [
    *ENDED, ({}, False),  # J-Link crashed before the target
    ({"started": False, "stdout": "", "stderr": ""}, False),
])
def test_no_go_after_a_load_that_tan_ended_while_the_probe_was_in_use(
        tmp_path, monkeypatch, ended, changed):
    """The output stops before the target, but the load can have gone on: `go` could start a
    program that is only partly in RAM."""
    _setup(tmp_path, monkeypatch)
    jl = ScriptedJlink(monkeypatch, load=[PRE_CRASH])
    _spawn_with(monkeypatch, jl, "load", **ended)
    rc, data, _i, _l, _s = _run(tmp_path)
    assert rc == 1 and _kinds(jl)[:4] == [*BEFORE, "halt", "load"]
    assert _kinds(jl)[-1] == ("load" if changed else "release")
    assert data["entries"][0]["message"].endswith(STILL) == changed


# ── the same proof in every session, from one start of J-Link ───────────────


def _with_pin(text):
    """`CLEAN_LOAD` as the answer to a script with the pin."""
    return PROBE + honour_pin(PIN, text)


LOAD = _with_pin(CLEAN_LOAD)
#: a start that names the M55-HE and dies, in front of one that finds no core
DIED = START + CHECK.partition("Script processing")[0]
NO_CORE = START + PROBE + DONE


@pytest.mark.parametrize("second,code", [
    (NO_CORE, "flash.ram-core-unconfirmed"), (START + CHECK, "flash.ram-core-unconfirmed")])
@pytest.mark.parametrize("assume_he", [False, True])
@pytest.mark.parametrize("silicon", [E8, "alif:ensemble:e7"])
def test_a_core_check_with_two_starts_is_no_proof(
        tmp_path, monkeypatch, second, code, assume_he, silicon):
    """A wrapper started J-Link again: the banner can be from the start that failed."""
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, check=[(DIED + second, 0)], assume_he=assume_he, silicon=silicon)
    assert rc == 1 and _kinds(jl) == BEFORE and code in _codes(issues)
    assert "J-Link was started 2 times in this session" in entry["message"]
    assert "Run the command again." in entry["message"]
    assert "--assume-he" not in entry["message"]


@pytest.mark.parametrize("assume_he", [False, True])
def test_a_halt_check_with_two_starts_is_no_proof(tmp_path, monkeypatch, assume_he):
    """The first start proves the halt and dies, and the core does not halt in the second one."""
    check = [(PROBE + core_check_out(OTHER_PORT[1]), 0)] if assume_he else []
    halted = HALTED_ONCE.replace(*OTHER_PORT) if assume_he else HALTED_ONCE
    out = halted + START + FAILS["v974"][0].replace(*(OTHER_PORT if assume_he else ("", "")))
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, check=check, halt=[(out, 0)], assume_he=assume_he)
    assert rc == 1 and "load" not in _kinds(jl) and _kinds(jl).count("halt") == 1
    assert entry["ram"]["haltCheck"]["halted"] is False


ANOTHER_CPUID = ("0x411FD220", "0x410FD210")


@pytest.mark.parametrize("change,why", [
    (ANOTHER_CPUID, "reports CPUID 0x410FD210"),
    (("CPUID register: 0x411FD220", "CPUID"), "did not report the CPUID"),
    ((ACCEPTED, ""), "did not report that it used the access port"),
])
@pytest.mark.parametrize("assumed", [False, True])
def test_the_halt_check_needs_the_whole_banner_too(tmp_path, monkeypatch, change, why, assumed):
    out = (PROBE + HALT_OUT).replace(*change)
    assert out != PROBE + HALT_OUT
    check = {"check": [(CHECK.replace(ACCEPTED, ""), 0)]} if assumed else {}
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, halt=[(out, 0)], assume_he=assumed, **check)
    if assumed and change is not ANOTHER_CPUID:  # as before: --assume-he covers what is missing
        assert "load" in _kinds(jl)
        return
    assert rc == 1 and "load" not in _kinds(jl) and why in entry["message"]
    assert "flash.ram-failed" in _codes(issues)
    # `go` could reach the other core again
    assert ("release" in _kinds(jl)) == (why == "did not report the CPUID")


@pytest.mark.parametrize("change,code", [
    (ANOTHER_CPUID, "flash.ram-core-mismatch"),
    (("CPUID register: 0x411FD220\n", ""), "flash.ram-core-unconfirmed"),
    ((ACCEPTED, ""), "flash.ram-core-unconfirmed"),
    ((PROBE, START + START + PROBE), "flash.ram-core-unconfirmed"),
])
def test_a_load_session_without_the_whole_banner_is_reported(tmp_path, monkeypatch, change, code):
    """After the load tan can only report it."""
    assert LOAD.replace(*change) != LOAD
    jl, rc, entry, issues, _d = _go(tmp_path, monkeypatch, load=[(LOAD.replace(*change), 0)])
    assert rc == 1 and code in _codes(issues) and _kinds(jl)[-1] == "load"
    assert entry["ram"]["loaded"] is True
    assert "does not prove that this was the M55-HE" in entry["message"]
    assert "Run `tan reset`, then run the command again." in entry["message"]


def test_an_old_log_on_stderr_proves_nothing(tmp_path, monkeypatch):
    """A wrapper can print one. J-Link's own output is on stdout."""
    jl, rc, _e, issues, _d = _go(
        tmp_path, monkeypatch,
        check=[(PROBE + "Found Cortex-M55 r1p0, Little endian.\n" + DONE, 0, CHECK)])
    assert rc == 1 and _kinds(jl) == BEFORE and "flash.ram-core-unconfirmed" in _codes(issues)


#: recorded: J-Link crashed while it opened the probe, before any target command
HARMLESS = START + PRE_CRASH[0].partition(START.partition(" V")[0])[2].partition("\n")[2]
GOOD_AT = {"check": (CHECK, core_check_out()), "halt": (PROBE + HALT_OUT, HALT_OUT),
           "load": (LOAD, CLEAN_LOAD)}


def _repeated(at, silicon, first, good=None):
    """The answer in which a wrapper started J-Link once more after `first`."""
    text = good or GOOD_AT[at][0]
    if silicon != E8:
        text = text.replace(ACCEPTED, "")
        text = PROBE + GOOD_AT[at][1] if good is None else text
    return {at: [(first + START + text, 0)]}


@pytest.mark.parametrize("silicon", [E8, "alif:ensemble:e7"])
@pytest.mark.parametrize("at", ["check", "halt", "load"])
@pytest.mark.parametrize("times", [1, 2])
def test_a_start_that_never_reached_the_target_does_no_harm(
        tmp_path, monkeypatch, silicon, at, times):
    """V9.74 crashes there now and then, and a wrapper starts it again."""
    jl, rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, silicon=silicon, **_repeated(at, silicon, HARMLESS * times))
    assert rc == 0 and entry["ram"]["loaded"], entry["message"]
    assert _kinds(jl) == [*BEFORE, "halt", "load"]
    [note] = [i for i in issues if i.code == "probe.jlink-retried"]
    assert f"started J-Link {times + 1} times" in note.message and note.severity == "info"


@pytest.mark.parametrize("silicon", [E8, "alif:ensemble:e7"])
@pytest.mark.parametrize("at", ["check", "halt", "load"])
@pytest.mark.parametrize("first", [
    DIED,  # it reached the target
    HARMLESS + DIED, DIED + HARMLESS,  # one of two did
    HARMLESS[:-6],  # cut in the middle of a line
    START,  # nothing shows how far it came
])
def test_every_other_earlier_start_is_no_proof(tmp_path, monkeypatch, silicon, at, first):
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, silicon=silicon, **_repeated(at, silicon, first))
    assert rc == 1 and "J-Link was started" in entry["message"]
    assert ("load" in _kinds(jl)) == (at == "load")


@pytest.mark.parametrize("at", ["check", "halt", "load"])
def test_after_a_harmless_start_the_last_one_is_judged_alone(tmp_path, monkeypatch, at):
    """Its CPUID still counts."""
    jl, rc, entry, _i, _d = _go(tmp_path, monkeypatch, **_repeated(
        at, E8, HARMLESS, GOOD_AT[at][0].replace(*ANOTHER_CPUID)))
    assert rc == 1 and "reports CPUID 0x410FD210" in entry["message"]
    assert "J-Link was started" not in entry["message"]


def test_the_halt_proof_must_be_in_the_last_start(tmp_path, monkeypatch):
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, halt=[(HARMLESS + START + PROBE + FAILS["v974"][0], 0)])
    assert rc == 1 and "load" not in _kinds(jl)
    assert entry["ram"]["haltCheck"]["halted"] is False


@pytest.mark.parametrize("assume_he", [False, True])
def test_assume_he_works_after_a_harmless_start(tmp_path, monkeypatch, assume_he):
    missing = CHECK.replace(ACCEPTED, "")
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, assume_he=assume_he, check=[(HARMLESS + START + missing, 0)],
        halt=[((PROBE + HALT_OUT).replace(ACCEPTED, ""), 0)],
        load=[(LOAD.replace(ACCEPTED, ""), 0)])
    assert (rc == 0) == assume_he, entry["message"]
    assert ("load" in _kinds(jl)) == assume_he
    assert entry["ram"]["coreCheck"].get("assumed", False) == assume_he


@pytest.mark.parametrize("change", [ANOTHER_CPUID, OTHER_PORT])
def test_the_watch_samples_of_an_unproven_load_are_kept(tmp_path, monkeypatch, change):
    _setup(tmp_path, monkeypatch, "alif:ensemble:e8" if change is ANOTHER_CPUID else "x:y:z")
    text = LOAD if change is ANOTHER_CPUID else PROBE + CLEAN_LOAD
    text = text.replace(*change) + "J-Link>mem32 0x42002000, 0x1\n42002000 = 00000007\n"
    ScriptedJlink(monkeypatch, load=[(text, 0)])
    rc, data, issues, _l, _s = _run(tmp_path, ram_wait=0.0, ram_watch=("0x42002000",))
    assert rc == 1 and "flash.ram-core-mismatch" in _codes(issues)
    assert [s["values"] for s in data["watch"]] == [["0x00000007"]]


@pytest.mark.parametrize("line,sure", [(RESET, True), ("Using fallback: Reset pin\n", False)])
@pytest.mark.parametrize("at", ["check", "halt"])
def test_only_connect_under_reset_is_a_sure_reset(tmp_path, monkeypatch, line, sure, at):
    good = GOOD_AT[at][0]
    _jl, _rc, entry, issues, _d = _go(
        tmp_path, monkeypatch, **{at: [(good.replace(DONE, line + DONE), 0)]})
    [note] = [i for i in issues if i.code == "flash.ram-reset-fallback"]
    said = [note.message] + ([entry["message"]] if at == "halt" else [])
    for text in said:
        assert ("The board was reset, so Linux, if it was running, restarted too." in text) == sure
        assert ("may have reset the board" in text) == (not sure)
        assert ("The board may have been reset, and Linux with it." in text) == (not sure)
        assert "The board needs no power cycle." in text


def test_the_refusal_comes_first(tmp_path, monkeypatch):
    _jl, _rc, entry, _i, _d = _go(tmp_path, monkeypatch, check=[(NO_CORE, 0)])
    assert entry["message"].startswith(
        "ram_run[m55_he]: Refusing to load. tan cannot confirm that the attached core is the M55-HE")


def test_a_harmless_start_does_not_make_a_failed_halt_look_halted(tmp_path, monkeypatch):
    out, status = FAILS["v1016"]
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, halt=[(HARMLESS + START + PROBE + out, status)])
    assert rc == 1 and "load" not in _kinds(jl) and "release" not in _kinds(jl)
    assert not entry["message"].endswith(STILL)


@pytest.mark.parametrize("at", ["check", "halt", "load"])
def test_a_start_whose_first_line_is_lost_counts_too(tmp_path, monkeypatch, at):
    """What it proved is no proof for the next start, which found no core or did not halt."""
    lost = GOOD_AT[at][0].partition("Script processing")[0]
    jl, rc, entry, _i, _d = _go(
        tmp_path, monkeypatch, **{at: [(lost + START + GOOD_AT[at][0], 0)]})
    assert rc == 1 and "J-Link was started 2 times" in entry["message"]
    assert ("load" in _kinds(jl)) == (at == "load")
    rc, _e, _i, _d = _again(tmp_path, monkeypatch, at, lost + START + PROBE + DONE)
    assert rc == 1


def _again(tmp_path, monkeypatch, at, text):
    ScriptedJlink(monkeypatch, **{at: [(text, 0)]})
    rc, data, issues, _l, _s = _run(tmp_path)
    return rc, data["entries"][0], issues, data
