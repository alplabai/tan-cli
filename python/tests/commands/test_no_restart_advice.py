# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: after a flash that may be incomplete, the board must stay switched on and must not be
reset. No text of tan may advise a restart then."""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import tan
from tan.commands import flash_ram_halt, probe_cmd
from tan.core import flash_backup as backup
from tan.core.sector_pad import Region
from tan.envelope import Issue
from tests.commands.test_flash_ram import CLEAN_LOAD, SERIAL, FakeJlink, _run, _setup, core_check_out

#: Every way in which tan speaks about a restart, also "do not".
SPEAKS = re.compile(
    r"tan reset|\boff and on\b|power.?cycl|cold cycle|\bswitch (it|(the|that|this) (board|power))\b[^.]{0,30}\boff\b"
    r"|\bre-?(start|boot)\b[^.]{0,20}\b(board|chip|target|SoM|SoC|module)\b|\breboot\b", re.I)

#: Texts that may stay, with the reason: `(module, a part of the text): why`.
_HELP = "the help of an option"
_POWER = "`flow_d_power_advice` takes it out, or it is said only after a good comparison"
_NO = "it says that the board must stay on, or needs no restart"
_FACT = "a fact and no advice"
MAY_STAY = {
    ("commands/flash_cmd.py", "(tan reset first for a clean start)"): _HELP,
    ("commands/flash_options.py", "until you switch the board's power off and on"): _HELP,
    ("commands/flash_options.py", "Weaker than reading after a cold power cycle"): _HELP,
    ("commands/monitor_cmd.py", "Power-cycle the board yourself"): _HELP,
    ("commands/monitor_session.py", "power-cycle the board and retry"):
        "the user asked for the prompt of U-Boot, which comes only after a power cycle",
    ("commands/flash_watchdog.py", "it can crash or restart the chip"): _FACT,
    ("commands/reset_cmd.py", "tan reset"): "the name of the command",
    ("commands/reset_cmd.py", "to watch for the reboot"): _HELP,
    ("commands/reset_cmd.py", "did not visibly reboot"): _FACT,
    ("core/flash_linux_mtd.py", "do a full SoC reboot"): "said after a good write of the xSPI flash",
    ("core/flash_linux_mtd.py", "do not reboot into it"): _NO,
    ("core/flow_d_messages.py", "do not switch it off"): _NO,
    ("core/flow_d_messages.py", "If every earlier flash ended without an error"):
        "`halt_refused` has other words for a board with an open flash",
    ("core/flow_d_messages.py", "When a later flash has ended without an error"): _NO,
    ("core/flow_d_messages.py", "to start the new program"): _POWER,
    ("core/flow_d_messages.py", "to start it with the new contents"): _POWER,
    ("core/flow_d_messages.py", "to start the new one"): _POWER,
    ("core/flow_d_messages.py", "can make the probe restart"): _FACT,
    ("core/flow_d_report.py", "is what proves a write"): _FACT,
    ("core/flow_d_report.py", "cold-power-cycle proof"): _FACT,
    ("core/flow_d_running.py", "; otherwise switch the board's power off and on"): _POWER,
    ("core/jlink_session.py", "The board needs no power cycle."): _NO,
    ("core/jlink_session.py", "The board may still be held in reset"): "only for `tan reset` itself",
    ("core/long_write_messages.py", "Do not reboot the board"): _NO,
    ("core/watchdog.py", "which can restart the chip during"): _FACT,
    ("core/watchdog.py", "Switch the power of the board off and on"):
        "`flow_d_board_messages.watchdog_refused` and `flash_watchdog.ram_stop` ask for an open flash first",
    ("core/watchdog.py", "if the program needs it, run `tan reset`"):
        "`flash_watchdog` says `LEFT_OFF_ONLY` for a board with an open flash",
    ("core/watchdog.py", "To restart the board, run `tan reset`"): _POWER,
}


def _texts(tree):
    """`(line, text)` of each string that is no docstring; `{}` stands for a value of an f-string."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr):
            skip.add(id(node.value))
        if isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in ast.walk(node) if part is not node)
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.JoinedStr):
            yield node.lineno, "".join(
                part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.lineno, node.value


def _left(source, monkeypatch):
    monkeypatch.setattr(flash_ram_halt, "earlier_flash", lambda _probe: " KEEP IT ON.")
    return [(line, text) for line, text in _texts(ast.parse(source))
            if SPEAKS.search(flash_ram_halt.without_restart(None, text))]


def test_every_text_about_a_restart_is_known(monkeypatch):
    """A new one must go into `flash_ram_halt._RESTARTS`, or into `MAY_STAY` with a reason."""
    root, unknown, used = Path(tan.__file__).parent, [], set()
    for path in sorted(root.rglob("*.py")):
        module = path.relative_to(root).as_posix()
        if module.startswith(("planner/", "templates/")):  # they never talk about a board that tan flashes
            continue
        for line, text in _left(path.read_text(encoding="utf-8"), monkeypatch):
            known = [key for key in MAY_STAY if key[0] == module and key[1] in text]
            used.update(known)
            if not known:
                unknown.append(f"{module}:{line}: {text}")
    assert not unknown, "\n".join(unknown)
    assert used == set(MAY_STAY), f"no longer there: {set(MAY_STAY) - used}"


@pytest.mark.parametrize("new", [
    '"It failed. Run `tan reset` and look again."', 'f"{why}. Then restart the board."',
    '"Switch the board " "off and on."', 'f"Power-cycle {what}"', '"Reboot the board"'])
def test_a_new_text_is_found(monkeypatch, new):
    assert len(_left(f"x = {new}\n", monkeypatch)) == 1
    assert not _left(f"def f():\n    {new}\n", monkeypatch)  # a docstring


# ── the runs ────────────────────────────────────────────────────────────────


@pytest.fixture
def open_flash():
    """An earlier flash of the board on this probe that did not end well; returns its folder."""
    def make(serial=SERIAL):
        record = backup.save_record(
            backup.default_store(os.environ), "m55_he", [(Region("atoc", 0x80300A50, 16), b"\1" * 16)],
            {0x80300000: b"\x33" * 0x4000}, probe_serial=serial)
        return str(backup.set_jlink_may_run(record, False).path)  # its J-Link has ended
    return make


def _said(result):
    _rc, data, issues, lines, _s = result
    return [data["entries"][0]["message"], *(i.message for i in issues), *lines]


LOADS = {
    "exception": CLEAN_LOAD.replace("IPSR = 000 (NoException)", "IPSR = 003 (HardFault)"),
    "locked up": CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 05190001"),
    "halted": CLEAN_LOAD.replace("E000EDF0 = 05110001", "E000EDF0 = 01130003"),
    "other core": CLEAN_LOAD.replace("APAddr 0x00300000", "APAddr 0x00200000"),
    "core not proven": CLEAN_LOAD.replace("APAddr 0x00300000", "no address"),
    "cache": CLEAN_LOAD.replace("E000ED14 = 00000201", "E000ED14 = 00010201"),
}


@pytest.mark.parametrize("console", [False, True])
@pytest.mark.parametrize("name", list(LOADS))
def test_a_ram_run_advises_no_restart(tmp_path, monkeypatch, open_flash, name, console):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=LOADS[name], check_out=core_check_out())
    before = _said(_run(tmp_path, ram_console=console, probe_serial=SERIAL, enumerate_probes=lambda: None))
    assert any("tan reset" in text for text in before), before
    folder = open_flash()
    after = _said(_run(tmp_path, ram_console=console, probe_serial=SERIAL, enumerate_probes=lambda: None))
    assert not [text for text in after if SPEAKS.search(text.replace("needs no power cycle", ""))]
    told = [text for text in after if "keep it switched on." in text]
    assert told and all(text.count(folder) == 1 and ".." not in text for text in told)


def test_the_flash_of_another_board_changes_nothing(tmp_path, monkeypatch, open_flash):
    _setup(tmp_path, monkeypatch)
    FakeJlink(monkeypatch, load_out=LOADS["locked up"])
    open_flash("000999000002")
    assert any("run `tan reset`" in text for text in _said(
        _run(tmp_path, probe_serial=SERIAL, enumerate_probes=lambda: None)))


def test_tan_probe_advises_no_restart(tmp_path, monkeypatch, open_flash):
    """`tan probe` is what a user runs on a board whose flash failed."""
    guard = SimpleNamespace(serial_seen=SERIAL, selection=SimpleNamespace(serial=None, usb_path=None))
    issue = Issue("probe.read-failed", "error", probe_cmd.with_stuck_port("The read failed.", {"apAddr": "0x1"}))

    def stop():
        run = SimpleNamespace(verb="read", echo=None, report={}, issues=[], jlink=SimpleNamespace(
            guard=guard, attempts=[]))
        _rc, _data, issues, lines = probe_cmd._stop(run, issue)
        return [issues[0].message, *lines]

    assert all("run `tan reset`; it restarts Linux too." in text for text in stop())
    folder = open_flash()
    for text in stop():
        assert "tan reset" not in text and "The debug port may now be stuck." in text
        assert folder in text and text.endswith("keep it switched on.")
