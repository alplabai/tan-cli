# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: memory that no entry of the boot list names, and the pure part of the reads. The
helpers and the simulated board are those of `test_flash_boot_list.py`."""
from __future__ import annotations

from dataclasses import replace

import pytest

from tan.core import flash_boot_list as core
from tan.core.atoc_region import AtocRegion
from tests.commands.fake_board import SECTOR
from tests.commands.test_flash_boot_list import (
    FULL, LOADER, NEW_HP, ROW, _block, _board, _change, _decision, _kinds, _reads, _retries, _run,
    _spawns,
)
from tests.commands.test_flash_read_session import CRASHED
from tests.commands.test_flash_sector_guard import JLink
from tests.core.atoc_bytes import DEVICE, HP

BIG_HP = replace(NEW_HP, image=b"larger build" * 3000)  # three sectors, the last one in part
WITH_LOADER = (DEVICE, LOADER, BIG_HP)


def _loader_board(*pokes):
    board = _board(DEVICE, LOADER)
    for address, data in pokes:
        board.poke(address, data)
    return board


def test_blank_memory_that_no_entry_names_is_no_question(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_loader_board())
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL] and _retries(out) == []
    # The halt check had the last sector. The sector of the list shows that this session can read.
    assert _reads(fake.scripts[1]) == [(HP, 2 * SECTOR), (ROW[1], SECTOR)]
    decision = _decision(out)
    assert (decision["verdict"], decision["because"], decision["unnamed"]) == ("nothing-lost", None, [])
    assert "0x80020000-0x8002C000" in decision["sentence"] and "it is blank" in decision["sentence"]


@pytest.mark.parametrize("at, sessions", [
    (HP + 5, 1), (HP + 2 * SECTOR - 1, 1),
    (HP + 3 * SECTOR - 1, 0),  # the halt check has read it: no need to look at the rest
])
def test_one_byte_in_that_memory_keeps_the_question(tmp_path, monkeypatch, at, sessions):
    fake = JLink(monkeypatch, board=_loader_board((at, b"\x01")))
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert out[0] == 0 and _kinds(fake).count("list") == sessions
    decision = _decision(out)
    assert (decision["verdict"], decision["because"]) == ("ask", "not-judged")
    assert decision["unnamed"] == [{"address": "0x80020000", "end": "0x8002C000"}]


@pytest.mark.parametrize("data", [b"\x00" * SECTOR, b"\xff" * 4])
def test_zeros_from_a_session_that_cannot_read_prove_nothing(tmp_path, monkeypatch, data):
    fake = JLink(monkeypatch, board=_loader_board(), after=_change(ROW[1], data, 1))
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert out[0] == 0 and _kinds(fake).count("list") == 1 and _decision(out)["verdict"] == "ask"


def test_zeros_from_a_session_with_a_bad_list_prove_nothing(tmp_path, monkeypatch):
    """All of the first read is wrong, also the sector beside the program, which is not blank."""
    last = HP + 2 * SECTOR
    zeros = [_change(base, bytes(SECTOR), 0) for base in (last, *ROW)]
    fake = JLink(monkeypatch, board=_loader_board((last + 0x3000, b"\x01")),
                 after=lambda *a: [z(*a) for z in zeros] and None)
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert _reads(fake.scripts[2])[0] == (HP, 3 * SECTOR)
    assert _block(out)["state"] == "ok" and _decision(out)["verdict"] == "ask"


def test_a_failed_read_of_such_memory_proves_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_loader_board())
    seen = _spawns(monkeypatch, fake, lambda kind, _n, _s: CRASHED if kind == "list" else None)
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert out[0] == 0 and seen == ["read", "list", "list", *FULL]
    assert _block(out)["state"] == "ok" and _decision(out)["because"] == "not-judged"


def test_too_much_such_memory_is_not_read(tmp_path, monkeypatch):
    seconds = 3 * SECTOR * 8 / 4_000_000  # with the sector of the list
    monkeypatch.setattr(core, "READ_LIMIT_S", seconds)
    fake = JLink(monkeypatch, board=_loader_board())
    out = _run(tmp_path, monkeypatch, WITH_LOADER, app=BIG_HP)
    assert _kinds(fake).count("list") == 1 and _decision(out)["verdict"] == "nothing-lost"
    monkeypatch.setattr(core, "READ_LIMIT_S", seconds - 0.001)
    (tmp_path / "two").mkdir()
    fake = JLink(monkeypatch, board=_loader_board())
    out = _run(tmp_path / "two", monkeypatch, WITH_LOADER, app=BIG_HP)
    assert _kinds(fake) == FULL and _decision(out)["verdict"] == "ask"


# ── the pure part ───────────────────────────────────────────────────────────


def test_the_ranges_of_a_read():
    assert core.ranges_of([0x8000, 0x4000, 0x10000]) == [(0x4000, 0x8000), (0x10000, 0x4000)]
    assert core.sectors_in([(0x4001, 0x8001), (0x7000, 0x7001)]) == [0x4000, 0x8000]
    assert core.list_sectors(AtocRegion(0, 0x5000, 0x8000)) == [0x4000]


def test_only_the_bytes_of_the_range_count():
    data = {0x4000: b"\x01" * 0x100 + bytes(SECTOR - 0x100)}
    assert core.in_use([(0x40FF, 0x8000)], data) and not core.in_use([(0x4100, 0x8000)], data)
    assert not core.in_use([(0x8000, 0xC000)], data)  # not read
