# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1755: `tan probe dump --halt`: the core stands still during the read and runs on
afterwards. No hardware: `jlink_runner.spawn` is a stub that echoes each script line and answers it."""
from __future__ import annotations

import json
import os

import pytest
from typer.testing import CliRunner

from tan.cli import app
from tan.commands import jlink_process, jlink_runner
from tan.commands.jlink_runner import Spawned
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    HEALTHY, LOCKUP, PROBE, RESTARTED, _banner, _manifest, _run, assert_inhibit_order, codes, dp_transcript,
    env,
)
from tests.commands.test_probe_dump import SECTOR, _files, content

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

HALTED, READ = 0x00130003, "mem32 0xE000EDF0, 0x1"
DONE = "Script processing completed.\n"
LEFT = "the core may be left halted"


class HaltJlink:
    """`before`: DHCSR in the session without a halt. `held`: behind `h` and behind the read. `after`:
    behind `go`. `None` prints no word. `ends`: the script line at which J-Link ends with `rc`, or at its
    time limit with `late`. `said`: J-Link's word for the `savebin`."""

    def __init__(self, monkeypatch, *, before=(HEALTHY, HEALTHY), held=(HALTED, HALTED), after=HEALTHY,
                 ap="he", dpidr="0x4C013477", short=0, extra="", ends=None, rc=1, late=False,
                 said="O.K."):
        self.before, self.held, self.after = before, held, after
        self.ap, self.dpidr, self.short, self.extra = ap, dpidr, short, extra
        self.ends, self.rc, self.late, self.said = ends, rc, late, said
        self.scripts: list[str] = []
        self.argvs: list[list[str]] = []
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)

    def _spawn(self, argv, script, *_a, **_kw):
        if "ShowEmuList" in script:
            return Spawned(f"J-Link[0]: Connection: USB, Serial number: {PROBE.serial}\n", returncode=0)
        # `jlink_process.spawn`, which this one replaces, would not start J-Link then
        assert jlink_process.refused_here(script) is None, jlink_process.refused_here(script)
        self.scripts.append(script)
        self.argvs.append(list(argv))
        if "SWDReadDP" in script:
            return Spawned(dp_transcript(self.dpidr) + DONE, returncode=0)
        lines = script.splitlines()
        states = [*self.held, self.after] if "h" in lines else list(self.before)
        out = ""
        for line in lines:
            out += f"J-Link>{line}\n"
            if line == "connect":
                out += _banner(self.ap, self.dpidr, script)
            elif line == READ:
                state = states.pop(0) if states else None
                out += "Could not read memory.\n" if state is None else f"E000EDF0 = {state:08X}\n"
            elif line.startswith("savebin"):
                _verb, path, address, size = line.split()
                with open(path, "wb") as fh:
                    fh.write(content(int(address, 16), int(size, 16))[: int(size, 16) - self.short])
                out += (f"Reading {int(size, 16)} bytes from addr 0x{int(address, 16):08X} into file..."
                        f"{self.said}\n{self.extra}")
            if self.ends and line.startswith(self.ends):
                return Spawned(out, returncode=self.rc, timed_out=self.late, killed=self.late)
        return Spawned(out + DONE, returncode=0)

    def halts(self):
        return [s for s in self.scripts if "h" in s.splitlines()]


def _dump(env, core="m55_he", **kw):
    return _run(env, "dump", "0x80010000", hex(SECTOR), out=str(env / "x.bin"), core=core, halt=True, **kw)


def refused(result, env, *want):
    """No file, exit 1; the messages."""
    rc, data, issues, _ = result
    assert rc == 1 and codes(issues) == list(want), issues
    assert "dump" not in data and _files(env) == []
    return [i.message for i in issues]


@pytest.mark.parametrize("before", [
    (HEALTHY, HEALTHY), (LOCKUP, LOCKUP), (RESTARTED, RESTARTED), (HEALTHY, LOCKUP)])
@pytest.mark.parametrize("held", [(HALTED, HALTED), (HALTED | 1 << 25, HALTED)])
def test_the_core_is_halted_for_the_read_and_runs_on(env, monkeypatch, before, held):
    jl = HaltJlink(monkeypatch, before=before, held=held, after=before[1])
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and issues == [], issues
    assert (env / "x.bin").read_bytes() == content(0x80010000, SECTOR)
    assert data["halt"] == {"halted": True, "dhcsr": f"0x{held[1]:08X}", "resume": True}
    dp, state, dump = jl.scripts
    assert "connect" not in dp.split() and data["dpGate"]["match"] is True
    assert state.splitlines()[-4:] == ["connect", READ, READ, "exit"]
    lines = dump.splitlines()
    assert lines[-8:-5] == ["connect", "h", READ] and lines[-5].startswith("savebin ")
    assert lines[-4:] == [READ, "go", READ, "exit"]
    assert_inhibit_order(dump)
    # With it J-Link would end at a failed read, in front of `go`.
    assert "-ExitOnError" not in jl.argvs[-1]
    assert list(data["scripts"]) == ["dpGate", "state", "dump"]


def test_a_core_that_was_halted_gets_no_go(env, monkeypatch):
    jl = HaltJlink(monkeypatch, before=(HALTED, HALTED))
    rc, data, issues, _ = _dump(env)
    assert rc == 0 and codes(issues) == ["probe.left-halted"] and _files(env) == ["x.bin"]
    assert data["halt"]["resume"] is False and "go" not in jl.halts()[0].splitlines()
    assert issues[0].message == (
        "the core was already halted, so tan sent no `go`. J-Link may let it run when its session ends")


@pytest.mark.parametrize("held", [(HEALTHY, HEALTHY), (HALTED, HEALTHY), (HEALTHY, HALTED)])
def test_a_core_that_was_halted_needs_the_same_proof(env, monkeypatch, held):
    """J-Link can have let it run at the end of the first session, so tan halts it again."""
    jl = HaltJlink(monkeypatch, before=(HALTED, HALTED), held=held)
    refused(_dump(env), env, "probe.halt-failed", "probe.left-halted")
    lines = jl.halts()[0].splitlines()
    assert lines[-5:-3] == ["h", READ] and lines[-3].startswith("savebin ") and lines[-2:] == [READ, "exit"]


@pytest.mark.parametrize("held", [
    (HEALTHY, HEALTHY), (HEALTHY, HALTED), (HALTED, HEALTHY), (HALTED, LOCKUP), (HALTED, 0xFFFFFFFF)])
def test_a_halt_that_is_not_proven_writes_no_file(env, monkeypatch, held):
    HaltJlink(monkeypatch, held=held)
    [said] = refused(_dump(env), env, "probe.halt-failed")
    assert "did not stay halted during the read" in said and "Run the command again." in said


def test_a_missing_proof_writes_no_file(env, monkeypatch):
    """The word behind `go` does not count as the second one."""
    HaltJlink(monkeypatch, held=(HALTED, None))
    refused(_dump(env), env, "probe.halt-failed", "probe.resume-unconfirmed")


def test_a_reset_of_the_halted_core_writes_no_file(env, monkeypatch):
    HaltJlink(monkeypatch, held=(HALTED, HALTED | 1 << 25))
    [said] = refused(_dump(env), env, "probe.dump-unreliable")
    assert "(DHCSR 0x02130003)" in said


@pytest.mark.parametrize("kw", [
    {"short": 4}, {"said": "Could not read memory."}, {"said": "A new error."}, {"said": ""}])
def test_a_failed_read_still_lets_the_core_run(env, monkeypatch, kw):
    jl = HaltJlink(monkeypatch, **kw)
    refused(_dump(env), env, "probe.read-failed")
    assert "go" in jl.halts()[0].splitlines()


@pytest.mark.parametrize("after", [HALTED, None])
def test_a_release_that_is_not_proven_is_told_and_keeps_the_good_file(env, monkeypatch, after):
    HaltJlink(monkeypatch, after=after)
    result = _dump(env)
    if after is None:  # J-Link reported a failed read, and tan cannot tell which one
        _first, said = refused(result, env, "probe.read-failed", "probe.resume-unconfirmed")
    else:
        rc, _d, issues, _ = result
        assert rc == 0 and codes(issues) == ["probe.resume-unconfirmed"] and _files(env) == ["x.bin"]
        said = issues[0].message
    assert LEFT in said and "tan reset" in said


@pytest.mark.parametrize("ends", ["h", "savebin"])
def test_a_session_that_ends_in_the_halt_says_so(env, monkeypatch, ends):
    HaltJlink(monkeypatch, ends=ends)
    messages = refused(_dump(env), env, "probe.read-failed", "probe.resume-unconfirmed")
    assert LEFT in messages[1]


@pytest.mark.parametrize("ends", ["h", "savebin"])
def test_a_time_limit_during_the_halt_says_so(env, monkeypatch, ends):
    """tan stopped J-Link in front of `go`, and does not start the session again."""
    jl = HaltJlink(monkeypatch, ends=ends, rc=-9, late=True)
    messages = refused(_dump(env), env, "probe.read-failed", "probe.resume-unconfirmed")
    assert LEFT in messages[1] and "tan reset" in messages[1] and len(jl.halts()) == 1


def test_ctrl_c_during_the_halt_says_so(env, monkeypatch, capsys):
    jl = HaltJlink(monkeypatch)

    def spawn(argv, script, *a, **kw):
        if "savebin" in script:
            raise KeyboardInterrupt
        return jl._spawn(argv, script, *a, **kw)

    monkeypatch.setattr(jlink_runner, "spawn", spawn)
    with pytest.raises(KeyboardInterrupt):
        _dump(env)
    assert "The core may still be halted" in capsys.readouterr().err and _files(env) == []


# ── nothing is halted ───────────────────────────────────────────────────────


@pytest.mark.parametrize("before", [(HEALTHY,), (), (0xFFFFFFFF, 0xFFFFFFFF), (HEALTHY, 0)])
def test_a_core_whose_state_is_not_known_is_not_halted(env, monkeypatch, before):
    jl = HaltJlink(monkeypatch, before=before)
    [said] = refused(_dump(env), env, "probe.read-failed")
    assert "tan did not halt it" in said and jl.halts() == []


@pytest.mark.parametrize("kw,code", [
    ({"dpidr": "0x0BE12477"}, "probe.dpidr-mismatch"), ({"ap": "hp"}, "probe.core-mismatch"),
    ({"ap": "unidentified"}, "probe.core-mismatch")])
def test_another_board_or_core_is_not_halted(env, monkeypatch, kw, code):
    jl = HaltJlink(monkeypatch, **kw)
    refused(_dump(env), env, code)
    assert jl.halts() == []


def test_a_halt_needs_a_core(env, monkeypatch):
    jl = HaltJlink(monkeypatch)
    rc, _d, issues, _ = _dump(env, core=None)
    assert rc == 2 and codes(issues) == ["probe.bad-argument"] and jl.scripts == []
    assert issues[0].message == (
        "`tan probe dump --halt` halts a core, and without a build tan does not know which one. Give "
        "the build folder with --build-root, or choose --core m55_he (--core m55_hp needs the build).")
    rc, _d, issues, _ = _dump(env, core="m55_hp")
    assert rc == 2 and "`tan probe dump --halt --core m55_hp` needs a system manifest" in issues[0].message


def test_the_only_core_of_the_build_is_taken_and_named(env, monkeypatch, capsys):
    HaltJlink(monkeypatch)
    build = _manifest(env)
    path = os.path.join(build, "system-manifest.yaml")
    with open(path, encoding="utf-8") as fh:
        text = fh.read().replace("hw_info: {sku: S}", "hw_info: {sku: S, silicon: 'alif:ensemble:e8'}")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    rc, data, issues, _ = _dump(env, core=None, build_root=build)
    assert rc == 0 and data["core"] == "m55_he", issues
    assert "probe dump: --core was not given, so tan takes m55_he" in capsys.readouterr().err


def test_the_cli_and_its_help(env, monkeypatch):
    HaltJlink(monkeypatch)
    done = CliRunner().invoke(app, [
        "probe", "dump", "0x80010000", "0x4000", "--out", str(env / "x.bin"), "--halt", "--core", "m55_he",
        "--project", str(env), "--format", "json"])
    doc = json.loads(done.stdout)
    assert doc["ok"] is True and doc["data"]["halt"]["halted"] is True
    text = CliRunner().invoke(app, ["probe", "--help"], env={"COLUMNS": "200"}).stdout.replace("│", " ")
    assert "THE PROGRAM ON THE BOARD STOPS FOR THAT TIME" in " ".join(text.split())
