# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: J-Link can answer a read with a 0 that the chip does not have. Such words in the boot
list, or in the old data beside the images, never lead to a write that tan would otherwise refuse or ask
about, and never cost a byte beside the images. No halted read had such a 0 so far; this is about what
happens if one does. The real command runs against the simulated J-Link of `test_flash_sector_guard.py`. As
on a real board, its write session compares the chip with what tan read before it writes.

Every word was tried once, on its own (tan-cli#1693). Here are the header, the entries and the trailer of
the list, a few other words, and some sets."""
from __future__ import annotations

import random
import shutil
import struct

import pytest

from tan.commands import jlink_running
from tests.commands.fake_board import SECTOR
from tests.commands.test_flash_boot_list import NOW, ZERO, _board, _change
from tests.commands.test_flash_boot_question import NO_ANSWER, _ask, _bytes
from tests.commands.test_flash_old_data_answers import _run as _flash_again
from tests.commands.test_flash_old_records import _interrupted
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, APP_SECTOR, ATOC, ATOC_AT, ATOC_SECTOR, JLink, _flash,
)
from tests.core.atoc_bytes import REGION, package

#: One word in so many of the old sectors, and of the certificates in the list.
STEP, LIST_STEP = 1201, 97
LIST = package(*NOW)[0]
START = REGION.end - len(LIST)
HEADER, = struct.unpack_from("<I", LIST, len(LIST) - 12)
#: The sessions with the wrong answer: only the first read, or every one before the write.
SEEN = pytest.mark.parametrize("sessions", [(0,), tuple(range(9))], ids=["first", "all"])
PLACES = APP_SECTOR - SECTOR, ATOC_SECTOR - SECTOR
CHANGED, MISSING = "flash.old-data-changed", "flash.old-data-missing"


@pytest.fixture(autouse=True)
def no_jlink_runs(monkeypatch):
    """Another test can run a J-Link stand-in at the same time, and then tan asks about that one."""
    monkeypatch.setattr(jlink_running, "running", lambda _exe: False)


def _words(data, address, step):
    """The addresses of the words of `data` that are not 0 already."""
    return [address + n for n in range(0, len(data), 4) if data[n : n + 4] != ZERO][::step]


def _cases(words, everything, sets=3):
    """Each of `words` on its own, and some sets of up to 40 words out of `everything`."""
    chance = random.Random(len(words))
    return [(at,) for at in words] + [
        tuple(chance.sample(everything, chance.randint(2, min(40, len(everything))))) for _ in range(sets)]


def _zeros(words, sessions):
    changes = [_change(at, ZERO, *sessions) for at in words]

    def after(*args):
        for change in changes:
            change(*args)

    return after


def _errors(out):
    return [i.code for i in out[2] if i.severity == "error"]


def _near(board):
    """The sectors of the images and those beside them. The whole memory would take much longer to compare."""
    return b"".join(board.read(first, 4 * SECTOR) for first in PLACES)


def _old_words(board):
    """Words of the two sectors that the images cover only partly."""
    every = [at for base in (APP_SECTOR + SECTOR, ATOC_SECTOR)
             for at in _words(board.read(base, SECTOR), base, 1)]
    return _cases(every[::STEP], every)


def _new_state(tmp_path, monkeypatch):
    """A folder of its own for one run, so that no earlier one can be the reason for a stop."""
    shutil.rmtree(tmp_path / "run", ignore_errors=True)
    folder = tmp_path / "run"
    folder.mkdir()
    for variable in ("XDG_STATE_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(variable, str(folder / "state"))
    return folder


@SEEN
def test_the_question_about_a_lost_program_stays(tmp_path, monkeypatch, sessions):
    """The new list does not start m55_he any more, and nobody answers."""
    entries = _words(LIST[HEADER - START :], HEADER, 1)
    assert len(entries) > 20
    others = _words(LIST[: HEADER - START], START, LIST_STEP)
    for words in _cases([*entries, *others], _words(LIST, START, 1), 10):
        fake = JLink(monkeypatch, board=_board(*NOW), after=_zeros(words, sessions))
        before = _bytes(fake.board)
        out, _screen = _ask(_new_state(tmp_path, monkeypatch), monkeypatch)
        assert out[0] == 1 and _bytes(fake.board) == before, words
        assert _errors(out) in ([NO_ANSWER], [CHANGED]), words


@SEEN
def test_no_byte_beside_the_images_becomes_0(tmp_path, monkeypatch, sessions):
    """A wrong word of the first read costs a second round, one of every read the flash."""
    clean = JLink(monkeypatch).board
    before = _near(clean)
    cases = _old_words(clean)
    clean.poke(APP_AT, APP)
    clean.poke(ATOC_AT, ATOC)
    after = _near(clean)
    for words in cases:
        fake = JLink(monkeypatch, after=_zeros(words, sessions))
        out = _flash(_new_state(tmp_path, monkeypatch), monkeypatch)
        good = len(sessions) == 1
        assert out[0] == (0 if good else 1), words
        assert _near(fake.board) == (after if good else before), words
        assert good or _errors(out) == [CHANGED], words


@SEEN
def test_the_question_about_lost_data_stays(tmp_path, monkeypatch, sessions):
    """An interrupted flash left 0xFF beside the images, and nobody says what to do."""
    folder = _new_state(tmp_path, monkeypatch)
    board, _data = _interrupted(folder, monkeypatch)
    before = _near(board)
    for words in _old_words(board):
        JLink(monkeypatch, board=board, after=_zeros(words, sessions))
        out = _flash_again(folder, monkeypatch, board)
        assert out[0] == 1 and _near(board) == before, words
        assert _errors(out) in ([MISSING], [CHANGED]), words
