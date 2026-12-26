# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: the boot list when the write has a second round, and the halt check after an extra
session. The helpers and the simulated board are those of `test_flash_boot_list.py`."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tan.commands import flash_cmd
from tests.commands.fake_board import SECTOR, parse
from tests.commands.flow_d_transcripts import DONE, NOT_HALTED, STOPPED_AT_HALT
from tests.commands.test_flash_boot_list import (
    CRC, FULL, INSIDE, LIST_AGAIN, LOADER, LONG, M55_HE, M55_HP, NEW_HP, NOW, NOW_2,
    ROW, THEN_2, ZERO, _block, _board, _change, _decision, _kinds, _retries, _run, _spawns,
)
from tests.commands.test_flash_boot_list_unnamed import BIG_HP
from tests.commands.test_flash_read_session import CRASHED
from tests.commands.test_flash_sector_guard import JLink, _codes, _jlink, _message, _records
from tests.core.atoc_bytes import DEVICE, HE, HP, Prog

BESIDE = HP + 0x3000  # in the sector of the new program, which the write keeps
TWO_ROUNDS = ["read", "write", *FULL]
OTHER = Prog(b"other", 0x63, INSIDE.image, load=0x98000000)


def _log_once(*more, at=BESIDE):
    """Another program changes its data at `at` one time, right before the first write session.
    `more`: `(address, data)` that it changes too."""
    wrote = []

    def before(_n, script, board):
        if "loadbin" in script and not wrote:
            wrote.append(1)
            for address, data in ((at, b"log"), *more):
                board.poke(address, data)

    return before


def _is_unknown(out):
    """tan asks (`atoc_unqueryable: true` says yes), and shows nothing of the first list."""
    decision = _decision(out)
    assert (decision["verdict"], decision["because"]) == ("ask", "not-readable")
    assert _block(out)["state"] != "ok" and _block(out)["entries"] == []
    assert any("tan cannot read which programs this board starts" in line for line in out[3])


# ── the second round ────────────────────────────────────────────────────────


def test_a_list_that_changes_before_the_write_is_decided_again(tmp_path, monkeypatch):
    """The check of the old data in the write session fails, because the new list lies in one of the
    sectors that the write keeps. The second round reads the list again."""
    other = _board(DEVICE, M55_HP)

    def before(n, _script, board):
        if n == 1:
            for base in ROW:
                board.sectors[base] = bytearray(other.sectors[base])

    fake = JLink(monkeypatch, board=_board(*NOW), before=before)
    out = _run(tmp_path, monkeypatch, (DEVICE, M55_HE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == TWO_ROUNDS
    assert [e["name"] for e in _block(out)["entries"]] == ["DEVICE", "m55_hp"]


@pytest.mark.parametrize("bad, kinds", [
    ((), TWO_ROUNDS), ((0,), ["read", "list", "read", "write", *FULL])])
def test_the_second_round_has_no_session_for_the_list(tmp_path, monkeypatch, bad, kinds):
    """`bad`: the reads with a wrong word in the list. Only the last one counts."""
    fake = JLink(
        monkeypatch, board=_board(*NOW_2), before=_log_once(), after=_change(CRC, ZERO, *bad))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == kinds and _retries(out) == (LIST_AGAIN if bad else [])
    assert fake.board.read(BESIDE, 3) == b"log"
    assert (_block(out)["state"], _decision(out)["verdict"]) == ("ok", "nothing-lost")


@pytest.mark.parametrize("bad, stops", [((0, 3), False), ((1,), True)])
def test_a_wrong_word_in_the_second_round(tmp_path, monkeypatch, bad, stops):
    """Two different reads in the first round show that such reads happen, so this one is not
    compared. Without that, the write session finds other bytes, and there is no third round."""
    fake = JLink(
        monkeypatch, board=_board(*NOW_2), before=_log_once(), after=_change(CRC, ZERO, *bad))
    out = _run(tmp_path, monkeypatch, THEN_2)
    _is_unknown(out)
    assert "the checksum of the list is wrong" in _block(out)["reason"]
    assert out[0] == stops and ("flash.old-data-changed" in _codes(out)) == stops
    assert _kinds(fake) == (
        TWO_ROUNDS[:2] * 2 if stops else ["read", "list", "read", "write", *FULL])
    assert ("A wrong read by J-Link can also cause this." in _message(out)) == stops


def test_a_list_that_is_damaged_before_the_write_is_no_longer_good(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once((CRC, ZERO)))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == TWO_ROUNDS
    _is_unknown(out)


@pytest.mark.parametrize("now, lost", [
    (LONG, []), ((DEVICE, OTHER, M55_HP), ["other"]), ((DEVICE, M55_HP), [])])
def test_a_long_list_is_read_again_in_the_second_round(tmp_path, monkeypatch, now, lost):
    """The halt check reads all of it, without a session more: the same list, one with another
    program, and one that is short now."""
    new = _board(*now)
    changed = [(at, bytes(data)) for at, data in new.sectors.items() if at >= HP + SECTOR]
    fake = JLink(monkeypatch, board=_board(*LONG), before=_log_once(*changed))
    out = _run(tmp_path, monkeypatch, (DEVICE, INSIDE, NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "list", "read", "write", *FULL]
    assert _block(out)["state"] == "ok" and _decision(out)["lost"] == lost
    assert [e["name"] for e in _block(out)["entries"]] == [p.name.decode() for p in now]


def test_a_list_that_gets_long_is_not_known_in_the_second_round(tmp_path, monkeypatch):
    """Its start was not read in the first round, and the second one starts no session for it."""
    changed = [(at, bytes(data)) for at, data in _board(*LONG).sectors.items() if at >= HP + SECTOR]
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once(*changed))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == TWO_ROUNDS
    _is_unknown(out)
    assert "did not read all of it again right before the write" in _block(out)["reason"]


def test_memory_that_no_entry_names_is_not_known_in_the_second_round(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(DEVICE, LOADER), before=_log_once(at=HP + 3 * SECTOR - 4))
    out = _run(tmp_path, monkeypatch, (DEVICE, LOADER, BIG_HP), app=BIG_HP)
    assert out[0] == 0 and _kinds(fake).count("list") == 1 and "oldDataRetry" in _jlink(out)
    assert (_block(out)["state"], _decision(out)["because"]) == ("ok", "not-judged")


def test_a_sector_of_the_list_that_is_missing_in_the_second_round(tmp_path, monkeypatch):
    def after(n, script, _board, _text):
        for name, path, address, _size in parse(script):
            if n == 2 and name == "savebin" and address == ROW[1]:
                Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once(), after=after)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake)[:3] == ["read", "write", "read"]
    _is_unknown(out)


# ── the halt check after an extra session ───────────────────────────────────


def test_a_program_that_writes_beside_the_new_one_during_the_extra_session(tmp_path, monkeypatch):
    """The old data is read after the sessions for the list, so its change is no failure."""
    def before(_n, script, board):
        if re.search(r"list-\w{8}-", script):
            board.poke(BESIDE, b"log")

    fake = JLink(monkeypatch, board=_board(*NOW_2), before=before, after=_change(CRC, ZERO, 0))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL] and "oldDataRetry" not in _jlink(out)
    assert fake.board.read(BESIDE, 3) == b"log"


@pytest.mark.parametrize("now, then", [(NOW_2, THEN_2), (LONG, (DEVICE, INSIDE, NEW_HP))])
@pytest.mark.parametrize("changes", [False, True])
def test_a_list_that_changes_during_the_extra_session_is_decided_again(
        tmp_path, monkeypatch, now, then, changes):
    """A fourth program is added after the list was judged. The halt check after that reads only a
    part of the list, but the write session compares all of it."""
    four = _board(*now, Prog(b"fourth", 0x63, b"one more " * 20, load=0x98000000))

    def before(n, _script, board):
        if n == 2 and changes:
            for base in [b for b in four.sectors if b >= HP + SECTOR]:
                board.sectors[base] = bytearray(four.sectors[base])

    fake = JLink(monkeypatch, board=_board(*now), before=before,
                 after=_change(CRC, ZERO, 0) if now is NOW_2 else None)
    out = _run(tmp_path, monkeypatch, then)
    assert out[0] == 0
    assert _kinds(fake) == ["read", "list", *(["read", "write"] if changes else []), *FULL]
    if changes:
        assert _decision(out)["lost"] == ["fourth"] and len(_block(out)["entries"]) == 4
    else:
        assert _decision(out)["verdict"] == "nothing-lost" and len(_block(out)["entries"]) == 3


def test_a_change_only_in_the_part_that_was_read_again_is_not_known(tmp_path, monkeypatch):
    """The write session compares that part with the new bytes, so it finds nothing wrong, but tan
    did not decide about them."""
    def before(n, _script, board):
        if n == 2:
            board.poke(CRC, ZERO)

    fake = JLink(monkeypatch, board=_board(*LONG), before=before)
    out = _run(tmp_path, monkeypatch, (DEVICE, Prog(b"m55_he", 0x43, address=HE), NEW_HP))
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    _is_unknown(out)
    assert _block(out)["reason"] == "it changed after tan had read it"
    saved = (_records()[0].path / f"atoc-{ROW[1]:08X}.bin").read_bytes()
    assert saved[CRC - ROW[1]:][:4] == ZERO  # the record has the last read too


def _no_halt(text, version="V10.16"):
    text = f"SEGGER J-Link Commander {version}\n{text}" if version else text
    return flash_cmd._Outcome(success="ERROR" not in text, stdout=text, returncode=int("ERROR" in text))


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])
@pytest.mark.parametrize("late", [False, True])
def test_only_a_failed_halt_after_an_extra_session_does_not_stop_the_flash(
        tmp_path, monkeypatch, text, late):
    """The first check has halted the core. `late`: the data beside the program changes after it, and
    only the compare in the write session sees that."""
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once() if late else None,
                 after=_change(CRC, ZERO, 0))
    fake.board.poke(BESIDE, b"old")
    seen = _spawns(monkeypatch, fake, lambda kind, n, _s: (
        _no_halt(text) if kind == "read" and 1 <= n <= 3 else None))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 0, _message(out)
    assert seen == ["read", "list", "read", "read", "read", *(["write"] if late else FULL[1:]),
                    *(FULL if late else [])]
    assert fake.board.read(BESIDE, 3) == (b"log" if late else b"old")
    assert _records()[-1].state == "done" and _codes(out) == ["flash.session-retried"]
    check = _jlink(out)["haltCheck"]
    assert check["halted"] and check["ended"] and "reason" not in check
    if not late:  # the second round has a check of its own
        assert check["failedAgain"]["tries"] == 3 and check["tries"] == 1


@pytest.mark.parametrize("answer, said", [
    (CRASHED, "J-Link crashed"),
    (flash_cmd._Outcome(success=False, stdout="S/N: 1\n", returncode=255), "did not finish"),
    # V9.74 writes after a failed halt, and it is not known what others do.
    *((_no_halt(NOT_HALTED + DONE, version), "did not halt in 3 tries")
      for version in ("V9.74", "V10.18", "V11.16", None)),
])
def test_other_failures_there_still_stop_the_flash(tmp_path, monkeypatch, answer, said):
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    seen = _spawns(monkeypatch, fake, lambda kind, n, _s: answer if kind == "read" and n else None)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and "write" not in seen and _records() == []
    assert said in _message(out) and "failedAgain" not in _jlink(out)["haltCheck"]


def test_a_failed_halt_in_the_second_round_still_stops_the_flash(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW_2), before=_log_once())
    seen = _spawns(monkeypatch, fake, lambda kind, n, _s: (
        _no_halt(STOPPED_AT_HALT) if kind == "read" and n else None))
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and seen == ["read", "write", "read", "read", "read"]


def test_a_missing_sector_there_still_stops_the_flash(tmp_path, monkeypatch):
    spoil = _change(CRC, ZERO, 0)

    def after(n, script, board, text):
        spoil(n, script, board, text)
        for name, path, address, _size in parse(script):
            if n == 2 and name == "savebin" and address == HP:
                Path(path).unlink()

    fake = JLink(monkeypatch, board=_board(*NOW_2), after=after)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and _kinds(fake) == ["read", "list", "read"]
    assert "flash.sector-read-failed" in _codes(out) and _records() == []
