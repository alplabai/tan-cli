# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1755: no `tan probe` command changes whether the core runs. No hardware: `Core` is a core that
J-Link starts again when a session closes, as measured with V10.16, unless the session has
`exec SetRestartOnClose = 0`."""
from __future__ import annotations

import os
import re
import struct
from pathlib import Path

import pytest

from tan.commands import jlink_runner
from tan.commands.jlink_runner import Spawned
from tan.core import probe_plan as pp
from tan.core.ram_run import KEEP_HALTED
from tests.commands.test_probe_boot_list import board  # noqa: F401 -- fixture
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    PROBE, _banner, _run, codes, dp_transcript, env)
from tests.commands.test_probe_regs import REG_DUMP, SCB

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

RUNNING, HALTED, DHCSR = 0x01010001, 0x00130003, 0xE000EDF0
DONE = "Script processing completed.\n"
REFUSED = "ERROR: Command not found.\n"
#: Every `exec` that `tan probe` may send.
EXEC = (r"exec (?:SetRestartOnClose = 0|InhibitConnectRetries = 1|CORESIGHT_SetIndexAHBAPToUse = 0"
        r"|CORESIGHT_AddAP = Index=0 Type=AHB-AP Addr=0x00[23]00000)")


class Core:
    """`refuses`: J-Link does not know the command. `ends`: `(line, how)`; at the first line that starts
    so, J-Link ends itself (`error`) or is stopped at its time limit (`late`). `bad`: the `savebin` fails."""

    def __init__(self, monkeypatch, halted, *, refuses=False, ends=None, bad=False, read=None):
        self.halted, self.refuses, self.ends, self.bad = halted, refuses, ends, bad
        self.read = read or (lambda _at, size: bytes(size))
        self.scripts: list[str] = []
        self.after: list[bool] = []  # whether the core was halted after each session
        monkeypatch.setattr(jlink_runner, "spawn", self._spawn)

    def _words(self, at, count):
        if at == DHCSR:
            return (HALTED if self.halted else RUNNING,)
        return SCB.get(at) or struct.unpack(f"<{count}I", self.read(at, 4 * count))

    def _line(self, line):
        if line in ("h", "halt"):
            self.halted = True
            return REG_DUMP
        if line == "go":
            self.halted = False
        if line.startswith("mem32"):
            at, count = (int(x.rstrip(","), 16) for x in line.split()[1:])
            return f"{at:08X} = " + " ".join(f"{w:08X}" for w in self._words(at, count)) + "\n"
        if line.startswith("savebin"):
            path, at, size = re.fullmatch(r'savebin "?(.+?)"? 0x(\w+) 0x(\w+)', line).groups()
            Path(path).write_bytes(self.read(int(at, 16), int(size, 16)))
            said = "Could not read memory." if self.bad else "O.K."
            return f"Reading {int(size, 16)} bytes from addr 0x{int(at, 16):08X} into file...{said}\n"
        return ""

    def _spawn(self, argv, script, *_a, **_kw):
        if "ShowEmuList" in script:
            return Spawned(f"J-Link[0]: Connection: USB, Serial number: {PROBE.serial}\n", returncode=0)
        self.scripts.append(script)
        if "SWDReadDP" in script:
            return Spawned(dp_transcript() + DONE, returncode=0)
        out, restarts, how = "", True, ""
        for line in script.splitlines():
            out += f"J-Link>{line}\n" + (_banner("he", "0x4C013477", script) if line == "connect" else "")
            out += self._line(line)
            if line == KEEP_HALTED:
                restarts = self.refuses
                out += REFUSED if self.refuses else "OK (returned: 1)\n"
                how = "error" if self.refuses and "-ExitOnError" in argv else ""
            if self.ends and line.startswith(self.ends[0]):
                how = self.ends[1]
            if how:
                break
        self.halted &= not restarts or how == "late"  # a J-Link that was stopped closes nothing
        self.after.append(self.halted)
        if how:
            return Spawned(out, returncode=-9 if how == "late" else 1, timed_out=how == "late",
                           killed=how == "late")
        return Spawned(out + DONE, returncode=0)

    def attached(self):
        return [s for s in self.scripts if "connect" in s.splitlines()]


COMMANDS = {
    "identify": ("identify", 0, {"attach": True}), "read": ("read", 0, {}), "dump": ("dump", 0, {}),
    "dump --halt": ("dump", 1, {"halt": True}), "regs": ("regs", 1, {}), "boot-list": ("boot-list", 0, {})}


@pytest.fixture
def probe(env, board, monkeypatch):  # noqa: F811
    """`probe(command, halted, ...)` -> the core and the result of the command."""
    board.probes = [PROBE]

    def run(command, halted, **kw):
        verb, _halts, options = COMMANDS[command]
        core = Core(monkeypatch, halted, read=board.read if verb == "boot-list" else None, **kw)
        if verb == "boot-list":
            return core, board.run()
        place = {"read": ("0x80010000", "4"), "dump": ("0x80010000", "0x4000")}.get(verb, (None, None))
        out = {"out": str(env / "x.bin")} if verb == "dump" else {}
        return core, _run(env, verb, *place, core="m55_he", **options, **out)
    return run


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("halted", [True, False])
def test_the_core_is_afterwards_as_it_was_before(probe, command, halted):
    core, (rc, _data, issues, _lines) = probe(command, halted)
    assert rc == 0, issues
    assert core.after and set(core.after) == {halted}  # after every single session
    left = halted and COMMANDS[command][1]
    assert [c for c in codes(issues) if "halted" in c] == (["probe.left-halted"] if left else [])


@pytest.mark.parametrize("command", COMMANDS)
def test_without_the_line_a_halted_core_would_run_on(probe, monkeypatch, command):
    """What was measured before: the first session that attaches starts the core."""
    monkeypatch.setattr(pp, "keep_halted", lambda script: script)
    core, _result = probe(command, True)
    assert core.after[0] is False


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("halted", [True, False])
def test_the_line_is_directly_behind_connect_and_not_in_a_session_with_go(probe, command, halted):
    core, _result = probe(command, halted)
    for script in core.scripts:
        lines = script.splitlines()
        wanted = "connect" in lines and "go" not in lines
        assert [i for i, line in enumerate(lines) if "RestartOnClose" in line] == (
            [lines.index("connect") + 1] if wanted else [])
        assert not wanted or lines[lines.index("connect") + 1] == "exec SetRestartOnClose = 0"
        assert all(re.fullmatch(EXEC, line) for line in lines if line.lower().startswith("exec"))
    resumes = COMMANDS[command][1] and not halted
    assert sum("go" in s.splitlines() for s in core.scripts) == resumes


@pytest.mark.parametrize("command, ends", [
    ("dump --halt", "savebin"), ("dump --halt", "h"), ("regs", "mem32 0xE000ED04"), ("regs", "halt")])
def test_a_session_that_ends_before_go_lets_the_core_run(probe, command, ends):
    """J-Link starts the core when it closes. tan has no proof of it, so it says that too."""
    core, (rc, _data, issues, _lines) = probe(command, False, ends=(ends, "error"))
    assert rc == 1 and "probe.resume-unconfirmed" in codes(issues)
    assert core.after == [False, False]


def test_a_failed_read_in_front_of_go_lets_the_core_run(probe):
    core, (rc, _data, issues, _lines) = probe("dump --halt", False, bad=True)
    assert rc == 1 and codes(issues) == ["probe.read-failed"] and core.after == [False, False]


def test_a_j_link_that_tan_had_to_stop_leaves_the_core_halted_and_tan_says_so(probe):
    core, (rc, _data, issues, _lines) = probe("dump --halt", False, ends=("savebin", "late"))
    assert rc == 1 and core.after == [False, True] and "probe.resume-unconfirmed" in codes(issues)


@pytest.mark.parametrize("command", ["dump", "read"])
def test_a_failed_read_does_not_start_a_halted_core(probe, command):
    line = {"dump": "savebin", "read": "mem32 0x80010000"}[command]
    core, (rc, _data, _issues, _lines) = probe(command, True, ends=(line, "error"))
    assert rc == 1 and core.after == [True]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("halted", [True, False])
def test_a_j_link_that_does_not_know_the_line_still_reads(probe, command, halted):
    core, (rc, data, issues, _lines) = probe(command, halted, refuses=True)
    assert rc == 0, issues
    assert core.halted is False
    if command == "dump":  # `-ExitOnError 1` ended the first try at the line
        first, second = core.attached()
        assert first.replace(KEEP_HALTED + "\n", "") == second
        assert "\n".join(data["scripts"]["dump"]).endswith(second.rstrip())
    said = [i.message for i in issues if i.code == "probe.left-halted"]
    assert all("this J-Link version may let it run on" in text for text in said)


def test_which_scripts_get_the_line():
    pre = pp.make_preamble("1", 4000)
    assert pp.keep_halted(pp.dp_script(pre)) == pp.dp_script(pre)
    assert pp.keep_halted("connect\nh\ngo\nexit\n") == "connect\nh\ngo\nexit\n"
    assert pp.keep_halted("connect\nexit\n") == f"connect\n{KEEP_HALTED}\nexit\n"


@pytest.mark.parametrize("said, refused", [
    ("", False), ("OK (returned: 1)\n", False), ("OK (returned: 0)\n", False), (REFUSED, True)])
def test_what_counts_as_a_refusal(said, refused):
    """V9.50 and V9.74 say nothing, V10.16 says `OK (returned: 1)` (recorded)."""
    assert pp.keep_refused(f"J-Link>{KEEP_HALTED}\n{said}J-Link>exit\n") is refused
