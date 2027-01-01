# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: the question about an earlier flash must not come back for ever. A good repeat closes the
record only with the same probe at the same USB port and the same chip, because two probes can have one
serial number. So the question says how to end it. It never says that a later flash was good: the record of a
flash that wrote nothing is `done`, too. The flashes are those of `test_flash_old_records.py`, with the real
`tan flash`."""
from __future__ import annotations

import os
import shutil

import pytest

from tan.commands import flash_cmd, flash_old_records, flash_sector_guard, jlink_running
from tan.core import flash_backup as backup
from tan.core import open_flash_question as words
from tan.core.jlink_probe import JLinkProbe
from tan.core.open_flash_record import find
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT
from tests.commands.test_flash_old_records import _interrupted, _rerun
from tests.commands.test_flash_sector_guard import C_SERIAL, ON_C, SPAN, JLink, _message, _records

MOVED = {"enumerate_probes": lambda: [JLinkProbe("7-7", C_SERIAL)], "probe_serial": C_SERIAL}
PORTS = pytest.mark.parametrize("probe,port", [(ON_C, "3-4.3"), (MOVED, "7-7")])
COMMANDS = pytest.mark.parametrize("command", [words.RESET, words.RAM])


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    """`(board, record)` after a flash that was cut off. Its J-Link has ended."""
    board, _data = _interrupted(tmp_path, monkeypatch, erase=())
    (old,) = _records()
    return board, backup.set_jlink_may_run(old, False)


def _asked(command=words.RESET, port="7-7"):
    found = find(command, C_SERIAL, port)
    return found and found[0]


def _is_normal(said, old, port):
    """The whole text from the port on."""
    ports = "" if port == "3-4.3" else (
        f" That flash used J-Link {C_SERIAL} at USB port 3-4.3, and this run uses USB port {port}.")
    return said.endswith(
        f"{ports} Keep the board switched on, and run that `tan flash` again first: that usually repairs it. If you "
        f"have already repeated it without an error, do not need that program any more, or that was another board, move {old.path} to another place."
    ) and "good" not in said and "later" not in said and ("That flash used" in said) is bool(ports)


@COMMANDS
def test_a_good_repeat_with_the_probe_at_another_port(tmp_path, monkeypatch, interrupted, command):
    board, old = interrupted
    _fake, out = _rerun(tmp_path, monkeypatch, board, probe=MOVED)
    assert out[0] == 0, out
    assert [r.state for r in _records()] == ["open", "done"]  # nobody knows that it was the same board
    assert _is_normal(_asked(command), old, "7-7")
    shutil.move(old.path, tmp_path / "kept")  # the way out ends it
    assert _asked(command) is None


def test_a_good_repeat_on_a_module_with_another_chip_id(tmp_path, monkeypatch, interrupted):
    board, old = interrupted
    other = backup.set_jlink_may_run(backup.save_record(
        backup.default_store(os.environ), "m55_he", [(i, b"\1" * i.size) for i in old.images],
        {s.address: s.old for s in old.sectors}, probe_serial=C_SERIAL, usb_path="3-4.3",
        chip_id="0x2BA01477"), False)
    for module in (flash_old_records, flash_sector_guard):
        monkeypatch.setattr(module, "known_chip", lambda _block: "0x4C013477")
    _fake, out = _rerun(tmp_path, monkeypatch, board)
    assert out[0] == 0, out
    states = {r.path: r.state for r in _records()}
    assert states[old.path] == "done" and states[other.path] == "open"
    assert _is_normal(_asked(port="3-4.3"), other, "3-4.3")


# ── a repeat that wrote nothing ─────────────────────────────────────────────


class NoHalt(JLink):
    """The core halts in the check, and not any more in the write session."""

    def _spawn(self, argv, script, *args, **kw):
        if "loadbin" not in script:
            return super()._spawn(argv, script, *args, **kw)
        self.scripts.append(script)
        return flash_cmd._Outcome(success=False, stdout=STOPPED_AT_HALT, returncode=1)


def _still_asks(board, before, old, port):
    """That flash changed nothing, so it also closed nothing (`OldRecords.close`)."""
    assert board.read(*SPAN) == before
    first, second = _records()
    assert first == old and second.state == "done"  # this state does not mean "written"
    for command in (words.RESET, words.RAM):
        assert _is_normal(_asked(command, port), old, port)


@PORTS
def test_a_repeat_whose_core_does_not_halt_in_the_write_session(
        tmp_path, monkeypatch, interrupted, probe, port):
    board, old = interrupted
    before = board.read(*SPAN)
    fake, out = _rerun(tmp_path, monkeypatch, board, probe=probe, fake=NoHalt(monkeypatch, board=board))
    assert out[0] == 1 and "wrote nothing" in _message(out) and "write" in fake.kinds
    _still_asks(board, before, old, port)


@PORTS
def test_a_repeat_whose_write_session_never_starts(tmp_path, monkeypatch, interrupted, probe, port):
    """Another probe is there when tan looks again before the write."""
    board, old = interrupted
    before = board.read(*SPAN)
    fake = JLink(monkeypatch, board=board)
    real = flash_sector_guard.flash_detached.execute

    def execute(plan, guard, *args):
        fake.emulators = ("000999000777",)
        return real(plan, guard, *args)

    monkeypatch.setattr(flash_sector_guard.flash_detached, "execute", execute)
    _fake, out = _rerun(tmp_path, monkeypatch, board, probe=probe, fake=fake)
    assert out[0] == 1 and "write" not in fake.kinds and fake.kinds
    _still_asks(board, before, old, port)
