# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1698: `tan flash --ram` brings the caches to their reset state before the load. No
hardware: `FakeJlink` answers."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tan.commands import flash_ram_halt
from tan.commands.flash_options import OldDataAnswer
from tan.commands.flash_ram_sessions import with_cache_reset
from tan.commands.jlink_process import Spawned
from tan.core import ram_cache
from tan.core.ram_run import RamImage
from tests.commands.test_flash_ram import CLEAN_LOAD, HALT_OUT, SERIAL, _codes, core_check_out
from tests.commands.test_flash_ram_a32 import GOOD, Board, run, setup
from tests.commands.test_open_flash import record
from tests.core.ram_cache_transcripts import CCR_ON, GEOMETRY, WRITES, ccr, ran
from tests.core.ram_elf import elf

CODE = "flash.ram-caches-not-reset"
CLEAN = "w4 0x0000005C 0x1274F8C7"
NONE = {"ccrBefore": None, "ccrBeforeLoad": None, "ccrBeforeStart": None}


def without(text):
    """The session as it was before tan-cli#1698."""
    out = text.replace(WRITES + ran(), "").replace(ccr(CCR_ON), "").replace(ccr(0x201), "")
    assert "0xE000ED14" not in out
    return out


def test_a_load_with_the_caches_reset(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, elf())
    board = Board(monkeypatch, GOOD)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and CLEAN in board.scripts[-1] and CODE not in _codes(issues)
    assert entry["ram"]["caches"] == {
        "ccrBefore": "0x000B0201", "ccrBeforeLoad": "0x00000201", "ccrBeforeStart": "0x00000201"}
    assert CLEAN in entry["plan"]["jlinkScript"]


@pytest.mark.parametrize("line,why,todo", [
    ("", "J-Link did not report the size of the data cache",
     "Update the J-Link software and try again, and until then do not trust data that the image "
     "receives by DMA."),
    (GEOMETRY.replace("256 Sets", "512 Sets"),
     "J-Link reported the data cache `32 KB, 512 Sets, 32 Bytes/Line, 4-Way`, and tan supports only "
     "256 sets, 4 ways and 32 bytes per line",
     "Do not trust data that the image receives by DMA, and report this cache size to Alp Lab."),
])
def test_another_cache_loads_as_before_and_warns(tmp_path, monkeypatch, line, why, todo):
    setup(tmp_path, monkeypatch, elf())
    board = Board(monkeypatch, GOOD, load_out=without(CLEAN_LOAD),
                  check_out=core_check_out().replace(GEOMETRY, line))
    board.tricks["halt"] = Spawned(
        f"S/N: {SERIAL.lstrip('0')}\n{HALT_OUT.replace(GEOMETRY, line)}", returncode=0)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0 and entry["ram"]["loaded"] and entry["ram"]["caches"] == NONE
    assert "0xE000E" in board.scripts[-1] and "cache-routine" not in board.scripts[-1]
    assert "0xE000ED14" not in "\n".join(entry["plan"]["jlinkScript"])
    [found] = [i for i in issues if i.code == CODE]
    assert found.severity == "warning" and found.message == (
        f"tan did not reset the caches before the load, because {why}, so the image starts with the "
        f"caches as the previous program left them. {todo}")


@pytest.mark.parametrize("check,halt,known", [
    (GEOMETRY, GEOMETRY, True), ("", GEOMETRY, True), (GEOMETRY, "", True), ("", "", False)])
def test_one_right_answer_about_the_caches_is_enough(tmp_path, monkeypatch, check, halt, known):
    """J-Link misread the sizes of a core whose program crashes all the time (tan-cli#1749)."""
    setup(tmp_path, monkeypatch, elf())
    board = Board(monkeypatch, GOOD, check_out=core_check_out().replace(GEOMETRY, check),
                  load_out=CLEAN_LOAD if known else without(CLEAN_LOAD))
    text = HALT_OUT.replace(GEOMETRY, halt)
    assert GEOMETRY in HALT_OUT
    board.tricks["halt"] = Spawned(f"S/N: {SERIAL.lstrip('0')}\n{text}", returncode=0)
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 0, entry["message"]
    assert (CODE not in _codes(issues)) == known == (CLEAN in board.scripts[-1])
    assert _codes(issues).count(CODE) == (not known)
    assert (CLEAN in entry["plan"]["jlinkScript"]) == known


def test_a_wrong_ccr_fails_the_run(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, elf())
    Board(monkeypatch, GOOD, load_out=CLEAN_LOAD.replace(ccr(0x201), ccr(CCR_ON), 1))
    rc, entry, issues, _l, _d = run(tmp_path)
    assert rc == 1 and "flash.ram-failed" in _codes(issues) and "loaded" not in entry["ram"]
    assert entry["message"] == (
        "ram_run[m55_he]: the load session failed: the caches were not reset: CCR (0xE000ED14) is "
        "0x000B0201 and not 0x00000201 before the load. Run `tan reset`, then try again; the image is "
        "running in an untrusted state")
    assert entry["ram"]["caches"]["ccrBeforeLoad"] == "0x000B0201"


def test_a_failed_cache_write_ends_before_loadbin(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, elf())
    board = Board(monkeypatch, GOOD)
    cut = CLEAN_LOAD.partition(f"J-Link>{CLEAN}\n")[0]
    board.tricks["load"] = Spawned(
        f"S/N: {SERIAL.lstrip('0')}\n{cut}J-Link>{CLEAN}\nCould not write memory.\n", returncode=1)
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and f"J-Link did not confirm `{CLEAN}`: Could not write memory." in entry["message"]
    assert "partly written" not in entry["message"] and "started" not in entry["ram"]


@pytest.mark.parametrize("kw", [{"dry_run": True}, {"confirm_flag": False}])
def test_a_preview_shows_the_script_and_no_values(tmp_path, monkeypatch, kw):
    setup(tmp_path, monkeypatch, elf())
    monkeypatch.delenv("ALP_FLASH_FORCE", raising=False)
    board = Board(monkeypatch, GOOD)
    _rc, entry, issues, _l, _d = run(tmp_path, **kw)
    assert board.order == [] and CODE not in _codes(issues)
    assert entry["ram"]["caches"] == NONE and CLEAN in entry["plan"]["jlinkScript"]


def test_the_files_of_the_gates_are_in_the_folder_of_the_staged_image(tmp_path):
    staged = tmp_path / "image.bin"
    image = with_cache_reset(RamImage(0, 0x100, 0x20003000, 0x101, 8, None), str(staged))
    assert image.reset_caches and image.cache_folder == str(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == ram_cache.FILES


@pytest.mark.parametrize("earlier", ["", " An earlier flash did not end well: keep the board switched on."])
def test_no_reset_is_advised_while_an_earlier_flash_may_be_incomplete(monkeypatch, earlier):
    """A `tan reset` could start the incomplete program."""
    monkeypatch.setattr(flash_ram_halt, "earlier_flash", lambda _guard: earlier)
    text = ram_cache.problem(dict.fromkeys(ram_cache.FIELDS))
    said = flash_ram_halt._without_restart(SimpleNamespace(runner=SimpleNamespace(guard=None)), text)
    assert text.endswith(". Run `tan reset`, then try again")
    assert said == (f"{text.partition(' Run `tan')[0]} Try again.{earlier}" if earlier else text)


def _routine_fails(board):
    """J-Link ends the script at the word that the routine did not write."""
    cut = CLEAN_LOAD.replace(ran(), ran(valid=5)).partition("J-Link>verifybin cache-result.bin")[0]
    board.tricks["load"] = Spawned(
        f"S/N: {SERIAL.lstrip('0')}\n{cut}J-Link>verifybin cache-result.bin 0xD8\n"
        "ERROR: Verify failed.\n\nScript processing completed.\n", returncode=1)


def test_a_routine_that_failed_loads_nothing(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, elf())
    board = Board(monkeypatch, GOOD)
    _routine_fails(board)
    rc, entry, _i, _l, _d = run(tmp_path)
    assert rc == 1 and "5 lines of the data cache still have data" in entry["message"]
    assert "loaded" not in entry["ram"] and "started" not in entry["ram"]
    assert "the core should stay halted" in entry["message"]
    assert board.order[-1] == "load"  # no `go` afterwards: the old program cannot go on


@pytest.mark.parametrize("fails", [False, True])
def test_the_question_about_an_earlier_flash_comes_before_the_routine(tmp_path, monkeypatch, fails):
    """tan-cli#1731: the routine changes the core, so not one command of it is sent before a yes. When it fails
    then, the core stays halted, and tan must not advise a plain reset of that board."""
    setup(tmp_path, monkeypatch, elf())
    board, made = Board(monkeypatch, GOOD), record(SERIAL)
    if fails:
        _routine_fails(board)
    rc, entry, issues, _l, _d = run(tmp_path, old_data=OldDataAnswer(incomplete=False))
    assert rc == 1 and "flash.earlier-flash-open" in _codes(issues) and board.scripts == []
    assert str(made.path) in entry["message"] and "caches" not in entry["message"]

    rc, entry, issues, _l, _d = run(tmp_path, old_data=OldDataAnswer(incomplete=True))
    assert rc == fails and CLEAN in board.scripts[-1] and entry["earlierFlash"]["answer"] == "yes"
    if fails:
        assert "5 lines of the data cache still have data" in entry["message"]
        assert "the core should stay halted" in entry["message"] and "`tan reset`" not in entry["message"]
        assert entry["message"].count("An earlier flash") == entry["message"].count("keep it switched on") == 1
