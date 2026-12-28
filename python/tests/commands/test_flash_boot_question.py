# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: `tan flash` asks one question before a write that can cost a program of the board, and
only then. The real command runs against the simulated J-Link of `test_flash_sector_guard.py`, on a
board with a made-up boot list."""
from __future__ import annotations

import io
import sys
from dataclasses import replace

import pytest

from tan.commands import flash_cmd, flash_options, flash_sector_guard, flash_write_guard, run_cmd
from tan.commands.flash_options import OldDataAnswer, old_data_answer
from tan.core.atoc_decision import NOTHING_LOST
from tests.commands.fake_board import SECTOR
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT, starts
from tests.commands.test_flash_boot_list import (
    CRC, FULL, LOADER, M55_HE, M55_HP, NEW_HP, NOW, NOW_2, ROW, THEN, THEN_2, ZERO, _block, _board,
    _change, _decision, _kinds, _map_text, _metadata, _run,
)
from tests.commands.test_flash_boot_list_rounds import BESIDE, TWO_ROUNDS, _log_once
from tests.commands.test_flash_boot_list_unnamed import BIG_HP
from tests.commands.test_flash_halted_read import _zeros
from tests.commands.test_flash_sector_guard import (
    JLink, Killed, Says, _codes, _issue, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_write_guard import _two_slices
from tests.commands.test_run_command import _stub_build
from tests.core.atoc_bytes import DEVICE, HE, HP, REGION, Prog, package, updated

NO_ANSWER = "flash.atoc-replacement-unacknowledged"
DELISTED = "flash.programs-delisted"
HE_LOST = (DEVICE, NEW_HP)  # flashed on a board with NOW: m55_he is not in the new list
SAID = "After this flash the board no longer starts m55_he."
NEXT = "To flash anyway, add `--atoc-unqueryable`."
#: The first halt check, the one after the answer, and the write.
ASKED = ["read", *FULL]


def _args(then=HE_LOST, more="", app=NEW_HP):
    return (f'{{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x{app.address:x}", '
            f'atoc: pkg.bin, atoc_address: "0x{REGION.end - len(package(*then)[0]):x}", '
            f"confirm: true{more}}}")


def _ask(tmp_path, monkeypatch, then=HE_LOST, typed=None, *, more="", given=None, app=NEW_HP, **kw):
    """`typed`: what the user types at the terminal; `None`: there is no terminal."""
    if typed is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(typed))
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    given = given or OldDataAnswer(may_ask=typed is not None, terminal=typed is not None)
    out = _run(tmp_path, monkeypatch, then, flash_args=_args(then, more, app), app=app,
               probe_kwargs={"old_data": given}, **kw)
    return out, sys.stderr.getvalue()


def _nothing_happened(fake, out, before, kinds=("read",)):
    """No byte of the board changed, and no record says that one could have."""
    assert _kinds(fake) == list(kinds) and out[0] == 1
    assert {a: bytes(d) for a, d in fake.board.sectors.items()} == before and _records() == []
    assert out[1]["entries"][0]["status"] == "failed"
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"


def _bytes(board):
    return {a: bytes(d) for a, d in board.sectors.items()}


# ── when there is a question ────────────────────────────────────────────────


@pytest.mark.parametrize("typed", [None, "no\n"])
def test_nothing_is_lost_so_there_is_no_question(tmp_path, monkeypatch, typed):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, screen = _ask(tmp_path, monkeypatch, THEN, typed)
    assert out[0] == 0 and _kinds(fake) == FULL and _codes(out) == [] and screen == ""
    assert _decision(out)["verdict"] == NOTHING_LOST and _decision(out)["question"] is None


def test_a_yes_goes_on_after_a_second_look(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, screen = _ask(tmp_path, monkeypatch, typed=" YES \n")
    assert out[0] == 0 and _kinds(fake) == ASKED and _codes(out) == [DELISTED]
    assert screen == (
        f"m55_hp: {SAID}\nNothing was written for this entry yet. Continue? Type yes. Anything else, or no "
        "answer in 120 seconds, stops: ")
    warning = f"m55_hp: {SAID.replace('After', 'Since')}"
    assert _issue(out, DELISTED).message == warning
    assert (_decision(out)["question"], _decision(out)["answer"], _decision(out)["answerFrom"]) == (
        SAID, "yes", "terminal")
    assert [line for line in out[3] if "m55_he" in line] == [warning]
    assert "sessionRetries" not in _jlink(out)  # the second look is no repeat of a bad one


@pytest.mark.parametrize("typed", ["no\n", "y\n", "\n", "", "yes please\n", "ja\n", "n"])
def test_everything_but_yes_writes_nothing(tmp_path, monkeypatch, typed):
    fake = JLink(monkeypatch, board=_board(*NOW))
    before = _bytes(fake.board)
    out, _screen = _ask(tmp_path, monkeypatch, typed=typed)
    _nothing_happened(fake, out, before)
    assert _codes(out) == [NO_ANSWER] and _issue(out, NO_ANSWER).severity == "error"
    assert _message(out) == (
        f"alif_mram_jlink[m55_hp]: {SAID} Nothing was written for this entry, because the answer was "
        "not yes. To flash anyway, type yes next time, or add `--atoc-unqueryable`.")
    assert (_decision(out)["answer"], _decision(out)["answerFrom"]) == ("no", "terminal")
    assert not any(line.startswith("m55_hp: ") for line in out[3])  # the refusal says it all


def test_no_answer_in_time_writes_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    before, waited = _bytes(fake.board), []
    monkeypatch.setattr(flash_options, "read_line", waited.append)  # returns None
    given = OldDataAnswer(may_ask=True, terminal=True)
    out, screen = _ask(tmp_path, monkeypatch, given=given)
    _nothing_happened(fake, out, before)
    assert waited == [120] and "No answer in 120 seconds." in screen and _codes(out) == [NO_ANSWER]
    assert "because there was no answer in 120 seconds. To flash" in _message(out)
    assert _decision(out)["answer"] is None
    assert not given.may_ask and not given.terminal  # that read still waits for a line


def test_ctrl_c_at_the_question_writes_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    before = _bytes(fake.board)

    def pressed(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(flash_options, "read_line", pressed)
    with pytest.raises(KeyboardInterrupt):
        _ask(tmp_path, monkeypatch, given=OldDataAnswer(terminal=True))
    assert _kinds(fake) == ["read"] and _bytes(fake.board) == before and _records() == []


# ── without a person ────────────────────────────────────────────────────────


class _Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.mark.parametrize("terminal, flags", [
    (False, (False, False, False)), (True, (True, False, False)), (True, (False, True, False)),
    (True, (False, False, True))], ids=["no terminal", "--non-interactive", "--ci", "json"])
def test_a_run_that_cannot_ask_stops(tmp_path, monkeypatch, terminal, flags):
    for name in ("stdin", "stderr"):
        monkeypatch.setattr(sys, name, _Terminal("yes\n") if terminal else io.StringIO("yes\n"))
    given = old_data_answer(None, *flags, False)
    assert not given.terminal and not given.may_ask
    fake = JLink(monkeypatch, board=_board(*NOW))
    before = _bytes(fake.board)
    out, screen = _ask(tmp_path, monkeypatch, given=given)
    _nothing_happened(fake, out, before)
    assert screen == "" and _codes(out) == [NO_ANSWER]
    assert _message(out) == (
        f"alif_mram_jlink[m55_hp]: {SAID} Nothing was written for this entry. {NEXT}")


def test_a_terminal_can_answer_also_with_an_old_data_option(monkeypatch):
    for name in ("stdin", "stderr"):
        monkeypatch.setattr(sys, name, _Terminal())
    given = old_data_answer(["keep:1a2b3c4d"], False, False, False, False)
    assert given.terminal and not given.may_ask


@pytest.mark.parametrize("how", ["flag", "manifest"])
@pytest.mark.parametrize("typed", [None, "no\n"])
def test_the_flag_and_the_manifest_key_say_yes_and_name_the_program(
        tmp_path, monkeypatch, how, typed):
    """They skip the question, not the read."""
    fake = JLink(monkeypatch, board=_board(*NOW))
    more = {"flag": {"atoc_unqueryable": True}, "manifest": {"more": ", atoc_unqueryable: true"}}
    out, screen = _ask(tmp_path, monkeypatch, typed=typed, **more[how])
    assert out[0] == 0 and _kinds(fake) == FULL and screen == "" and _codes(out) == [DELISTED]
    assert _issue(out, DELISTED).severity == "warning"
    assert (_block(out)["state"], _decision(out)["answerFrom"]) == ("ok", how)


@pytest.mark.parametrize("how", ["flag", "manifest"])
def test_they_also_say_yes_for_a_list_that_cannot_be_read(tmp_path, monkeypatch, how):
    fake = JLink(monkeypatch, board=_board(image=bytes(0x40000)))
    more = {"flag": {"atoc_unqueryable": True}, "manifest": {"more": ", atoc_unqueryable: true"}}
    out, _screen = _ask(tmp_path, monkeypatch, THEN, **more[how])
    assert out[0] == 0 and _kinds(fake) == ["read", "list", *FULL]
    assert DELISTED not in _codes(out)  # nobody knows what was there
    assert sum("reads as empty" in line for line in out[3]) == 1


def test_confirm_does_not_answer(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    monkeypatch.setenv("ALP_FLASH_FORCE", "1")
    before = _bytes(fake.board)
    out, _screen = _ask(tmp_path, monkeypatch)
    _nothing_happened(fake, out, before)


def test_a_dry_run_starts_nothing_and_says_that_the_real_run_reads_first(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, screen = _ask(tmp_path, monkeypatch, typed="no\n", dry_run=True)
    assert out[0] == 0 and fake.scripts == [] and screen == "" and _codes(out) == []
    assert "The real run first reads which programs the board starts, and asks" in _message(out)
    assert "UNKNOWN" not in _message(out) and "maintenance -opt gettoc" not in _message(out)


# ── what cannot be read or judged ───────────────────────────────────────────


COMPRESSED = Prog(b"other", 0x73, b"squeezed " * 30, load=0x98000000)
ENCRYPTED = Prog(b"other", 0xE3, b"secret " * 30, load=0x98000000, encrypted=1)
LINUX = (Prog(b"BOOTLOAD", 0x40, b"a32 loader " * 9, address=HE + 0x8000),
         Prog(b"A32_APP", 0x00, b"linux " * 9, address=HE + 0xC000),
         Prog(b"A32_DTB", 0x00, b"device tree" * 9, address=HP + 0x100))  # under the new program


def _damaged():
    board = _board(*NOW)
    board.poke(CRC, b"\x01\x02\x03\x04")
    return board


@pytest.mark.parametrize("board, then, said", [
    (lambda: _board(image=bytes(0x40000)), THEN,
     "tan cannot read which programs this board starts (its boot list reads as empty, and a failed "
     "read can look the same), so other programs may no longer start after this flash."),
    (_damaged, THEN,
     "tan cannot read which programs this board starts (its boot list is damaged), so other programs "
     "may no longer start after this flash."),
    (lambda: _board(DEVICE, M55_HP, LOADER), HE_LOST,
     "After this flash the board no longer starts the boot loader MCUBOOT-."),
    (lambda: _board(DEVICE, M55_HP, COMPRESSED), HE_LOST,
     "After this flash the board no longer starts other, and it must be flashed again, because this "
     "flash overwrites it."),
    (lambda: _board(DEVICE, M55_HP, ENCRYPTED), HE_LOST,
     "After this flash the board no longer starts other, and it must be flashed again, because this "
     "flash overwrites it."),
    (lambda: _board(DEVICE, *LINUX), HE_LOST,
     "After this flash the board no longer starts the programs of the A32 cores, normally Linux "
     "(BOOTLOAD, A32_APP, A32_DTB), and A32_DTB must be flashed again, because this flash overwrites "
     "it."),
    (lambda: _board(replace(DEVICE, image=b"other settings " * 9), M55_HP), HE_LOST,
     "After this flash the board has another device configuration (DEVICE)."),
    (lambda: _board(DEVICE, M55_HP), (NEW_HP,),
     "After this flash the board has no device configuration (DEVICE) any more."),
    (lambda: _board(M55_HP), HE_LOST,
     "tan cannot tell whether every program of the board still starts after this flash: the board has "
     "no DEVICE configuration now, and this write adds one."),
], ids=["empty", "damaged", "boot loader", "compressed", "encrypted", "Linux", "another DEVICE",
        "no DEVICE", "new DEVICE"])
def test_the_question_names_what_the_flash_can_cost(tmp_path, monkeypatch, board, then, said):
    fake = JLink(monkeypatch, board=board())
    before = _bytes(fake.board)
    kinds = ["read"] if "tan cannot read" not in said else ["read", "list", "read"]
    out, _screen = _ask(tmp_path, monkeypatch, then)
    _nothing_happened(fake, out, before, kinds)
    assert _decision(out)["question"] == said, _decision(out)
    bad = "tan cannot read" in said  # after a power cycle, tan could not reach this board
    assert _message(out) == (
        f"alif_mram_jlink[m55_hp]: {said} Nothing was written for this entry. "
        f"{NEXT.replace('To', 'Keep the board switched on, and to') if bad else NEXT}")
    # And at a terminal, a no.
    out, _screen = _ask(tmp_path, monkeypatch, then, typed="no\n")
    assert out[0] == 1 and "write" not in _kinds(fake) and _bytes(fake.board) == before
    assert ("Keep the board switched on, and to flash anyway, type yes" in _message(out)) == bad


def test_an_unknown_program_that_stays_is_asked_about_only_when_memory_is_in_use(
        tmp_path, monkeypatch):
    """A boot loader can start a program that no entry names."""
    board = _board(DEVICE, LOADER)
    board.poke(HP + 3 * SECTOR - 4, b"used")
    fake = JLink(monkeypatch, board=board)
    before = _bytes(fake.board)
    out, _screen = _ask(tmp_path, monkeypatch, (DEVICE, LOADER, BIG_HP), app=BIG_HP)
    assert out[0] == 1 and _codes(out)[0] == NO_ANSWER and _bytes(fake.board) == before
    assert "tan cannot tell whether every program of the board still starts after this flash: this " \
           "write covers memory that the board's list does not name" in _message(out)


@pytest.mark.parametrize("typed", [None, "yes\n"])
def test_without_metadata_the_list_has_no_known_place(tmp_path, monkeypatch, typed):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, _screen = _ask(tmp_path, monkeypatch, typed=typed, metadata=False)
    assert _kinds(fake) == (["read"] if typed is None else ASKED) and out[0] == (typed is None)
    assert "tan does not know where this board keeps its boot list" in _decision(out)["question"]


def test_a_bad_first_read_is_repeated_before_tan_asks(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    out, screen = _ask(tmp_path, monkeypatch, THEN_2, typed="no\n")
    assert out[0] == 0 and screen == "" and _kinds(fake) == ["read", "list", *FULL]
    assert [r["reason"] for r in _jlink(out)["sessionRetries"]] == [
        "the first read gave no good boot list"]


# ── the time that the user takes ────────────────────────────────────────────


def _while_waiting(fake, change):
    """`change` runs between the first halt check and the next session."""
    seen = []

    def before(_n, _script, board):
        seen.append(1)
        if len(seen) == 2:
            change(board)

    fake.before = before


@pytest.mark.parametrize("at", [CRC, ROW[0] + 0x100])
def test_a_list_that_changes_after_the_answer_stops_the_flash(tmp_path, monkeypatch, at):
    fake = JLink(monkeypatch, board=_board(DEVICE, NOW_2[1], M55_HP))
    _while_waiting(fake, lambda board: board.poke(at, b"new!"))
    out, _screen = _ask(tmp_path, monkeypatch, typed="yes\n")
    assert out[0] == 1 and _kinds(fake) == ["read", "read"] and _records() == []
    assert _codes(out) == ["flash.old-data-changed"]
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: The boot list on the board is not the same any more as when tan "
        "asked, so your answer does not count for it. Nothing was written for this entry. Keep the "
        "board switched on, and run the same command again.")


def test_data_beside_the_program_that_changes_during_the_answer_is_kept(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    _while_waiting(fake, lambda board: board.poke(BESIDE, b"log"))
    out, _screen = _ask(tmp_path, monkeypatch, typed="yes\n")
    assert out[0] == 0 and _kinds(fake) == ASKED and "oldDataRetry" not in _jlink(out)
    assert fake.board.read(BESIDE, 3) == b"log"


def test_the_chip_id_is_checked_again_after_the_answer(tmp_path, monkeypatch):
    fake, checks = JLink(monkeypatch, board=_board(*NOW)), []

    def check_id(*_a, **kw):
        checks.append((len(fake.scripts), kw["head"]))
        return "another board" if len(checks) == 2 else None

    monkeypatch.setattr(flash_write_guard, "check_id", check_id)
    out, _screen = _ask(tmp_path, monkeypatch, typed="yes\n")
    assert checks == [(0, "alif_mram_jlink[m55_hp]: "), (1, "")]
    assert out[0] == 1 and _kinds(fake) == ["read"] and _records() == []
    assert _message(out) == "alif_mram_jlink[m55_hp]: another board"


def _other_chip(monkeypatch, _fake):
    checks = []
    monkeypatch.setattr(flash_write_guard, "check_id", lambda *_a, **_kw: (
        checks.append(1) or "another board" if len(checks) == 1 else checks.append(1)))


def _other_list(_monkeypatch, fake):
    _while_waiting(fake, lambda board: board.poke(CRC, b"new!"))


@pytest.mark.parametrize("change, why", [
    (_other_chip, "tan could not confirm that the expected chip was still connected for"),
    (_other_list, "the boot list on the board changed after your answer for")])
def test_after_a_yes_that_does_not_count_no_other_entry_starts(tmp_path, monkeypatch, change, why):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, board=_board(*NOW))
    change(monkeypatch, fake)
    out, screen = _ask(tmp_path, monkeypatch, typed="yes\nyes\n")
    assert screen.count("Continue?") == 1 and set(_kinds(fake)) == {"read"} and _records() == []
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert f"because {why} m55_h" in _message(out, 1)


def test_another_chip_is_found_without_an_expected_id(tmp_path, monkeypatch):
    """The two halt checks are compared with each other."""
    seen = []

    def after(_n, script, _board_, text):
        seen.append(1)
        return starts(text, ("0x4C013477" if len(seen) == 1 else "0x0BE12477",))

    fake = JLink(monkeypatch, board=_board(*NOW), after=after)
    out, _screen = _ask(tmp_path, monkeypatch, typed="yes\n")
    assert out[0] == 1 and _kinds(fake) == ["read", "read"] and _records() == []
    assert "0x0BE12477" in _message(out) and _message(out).count("Nothing was written") == 1


def test_the_second_round_does_not_ask_again(tmp_path, monkeypatch):
    """Data beside the program changes right before the write. The list is still the same."""
    asked = []
    monkeypatch.setattr(flash_options, "read_line", lambda _s: asked.append(1) or "yes\n")
    fake = JLink(monkeypatch, board=_board(*NOW), before=_log_once())
    out, _screen = _ask(tmp_path, monkeypatch, given=OldDataAnswer(terminal=True))
    assert out[0] == 0 and _kinds(fake) == ["read", *TWO_ROUNDS] and asked == [1]
    assert _codes(out) == [DELISTED] and _decision(out)["answerFrom"] == "terminal"


def _second_round_refuses(tmp_path, monkeypatch, *now, first, after=None):
    """The board gets the list of `now` right before the first write session."""
    asked, other = [], _board(*now)
    monkeypatch.setattr(flash_options, "read_line", lambda _s: asked.append(1) or "yes\n")
    changed = [(at, bytes(other.sectors[at])) for at in ROW]
    fake = JLink(monkeypatch, board=_board(*NOW), before=_log_once(*changed), after=after)
    out, _screen = _ask(tmp_path, monkeypatch, given=OldDataAnswer(terminal=True))
    assert out[0] == 1 and _kinds(fake) == [*first, "read", "write", "read"] and asked == [1]
    assert fake.board.read(HP, len(M55_HP.image)) == M55_HP.image
    assert [r.state for r in _records()] == ["done"]
    # Only the message: no warning about lost programs, because nothing was written.
    assert [c for c in _codes(out) if c != "flash.session-retried"] == ["flash.old-data-changed"]
    assert "so your answer does not count for it. Nothing was written" in _message(out)
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"
    assert not any("programs as before" in line or "no longer" in line for line in out[3])
    assert (_decision(out)["answer"], _decision(out)["answerFrom"]) == ("yes", "terminal")
    return out


@pytest.mark.parametrize("now", [
    (DEVICE, M55_HP, LOADER), (DEVICE, updated(M55_HE), M55_HP)], ids=["question", "bytes"])
def test_the_second_round_refuses_a_list_that_the_answer_was_not_about(tmp_path, monkeypatch, now):
    """Also when tan would ask the same question again, but the list has other bytes."""
    out = _second_round_refuses(tmp_path, monkeypatch, *now, first=["read"])
    assert _decision(out)["question"] == SAID and _decision(out)["verdict"] == "ask"


def test_the_second_round_refuses_a_question_that_nobody_answered(tmp_path, monkeypatch):
    """The yes was about a list that two reads could not settle, so there are no bytes to compare.
    Now the list is good, and tan knows which program it costs."""
    one, two = _change(CRC, ZERO, 0), _change(CRC, b"\x01\x02\x03\x04", 1)

    def after(*args):
        one(*args)
        two(*args)

    # The third read, after the bad ones, gives the bytes beside the program.
    out = _second_round_refuses(
        tmp_path, monkeypatch, *NOW, first=["read", "list", "read"], after=after)
    assert "tan cannot read which programs this board starts" in _decision(out)["question"]
    assert _decision(out)["lost"] == ["m55_he"]


def test_a_failed_write_that_may_have_written_names_the_lost_programs(tmp_path, monkeypatch):
    loads = []

    def crash(line):
        if line.startswith("loadbin"):
            loads.append(line)
        return len(loads) == 2

    fake = JLink(monkeypatch, board=_board(*NOW), stop_at=crash)
    out, _screen = _ask(tmp_path, monkeypatch, atoc_unqueryable=True)
    assert out[0] == 1 and fake.board.read(HP, len(NEW_HP.image)) == NEW_HP.image
    assert _jlink(out)["haltBeforeWrite"]["written"] != "nothing"
    assert _issue(out, DELISTED).message == f"m55_hp: {SAID}"


def test_a_good_write_that_reads_back_other_data_names_the_lost_programs(tmp_path, monkeypatch):
    """J-Link called the write good, so the new list is on the board, although the entry failed."""
    def wrong(_n, script, _board, _text):
        if "compare" in _kind(script):
            _zeros(script, NEW_HP.address)

    JLink(monkeypatch, board=_board(*NOW), after=wrong)
    out, _screen = _ask(tmp_path, monkeypatch, atoc_unqueryable=True)
    assert out[0] == 1 and "written" not in _jlink(out)["haltBeforeWrite"]
    assert _codes(out)[0] == "flash.readback-mismatch" and _codes(out).count(DELISTED) == 1
    assert _issue(out, DELISTED).message == f"m55_hp: {SAID}"


def test_a_flash_that_wrote_nothing_names_no_lost_program(tmp_path, monkeypatch):
    """The core does not halt in the write session."""
    fake = JLink(monkeypatch, board=_board(*NOW), stop_at=lambda line: line == "h", stop_status=1,
                 after=lambda _n, script, _b, _text: STOPPED_AT_HALT if "loadbin" in script else None)
    out, _screen = _ask(tmp_path, monkeypatch, atoc_unqueryable=True)
    assert out[0] == 1 and _kinds(fake) == ["read", "write"]
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"
    assert DELISTED not in _codes(out)


def test_a_question_that_only_the_second_round_has_is_asked_there(tmp_path, monkeypatch):
    lost = _board(DEVICE, M55_HP, LOADER)
    fake = JLink(monkeypatch, board=_board(DEVICE, M55_HP), before=_log_once(
        *[(at, bytes(lost.sectors[at])) for at in ROW]))
    out, screen = _ask(tmp_path, monkeypatch, typed="no\n")
    assert out[0] == 1 and _kinds(fake) == TWO_ROUNDS[:3] and _codes(out) == [NO_ANSWER]
    assert "boot loader MCUBOOT-" in screen
    assert fake.board.read(HP, len(M55_HP.image)) == M55_HP.image


# ── together with the question about lost old data ──────────────────────────


def _interrupted(tmp_path, monkeypatch, board):
    """tan is killed after J-Link erased the last sector, which has the list and data beside it."""
    def before(_n, script, on):
        if "loadbin" in script:
            on.sectors[ROW[1]] = bytearray(b"\xff" * SECTOR)
            raise Killed

    JLink(monkeypatch, board=board, before=before)
    with pytest.raises(Killed):
        _ask(tmp_path, monkeypatch, atoc_unqueryable=True)


@pytest.mark.parametrize("typed, status", [("no\n", 1), ("yes\n", 0)])
def test_after_an_interrupted_flash_the_programs_come_first(tmp_path, monkeypatch, typed, status):
    """Both questions are real: the list is gone, and so is data beside it. A no to the first spares
    the second."""
    monkeypatch.setattr("tan.commands.jlink_running.running", lambda _exe: False)
    board = _board(*NOW)
    _interrupted(tmp_path, monkeypatch, board)
    order = []

    class Order(Says):
        def ask(self, text):
            order.append("programs")
            return super().ask(text)

        def get(self, question):
            order.append("old data")
            return super().get(question)

    given = Order("restore")
    given.terminal = True
    fake = JLink(monkeypatch, board=board)
    out, screen = _ask(tmp_path, monkeypatch, typed=typed, given=given)
    assert out[0] == status, _message(out)
    assert order.count("programs") == 1 and order[0] == "programs"
    assert ("old data" in order) == (status == 0) == ("write" in _kinds(fake))
    assert "its boot list" in screen


# ── several entries, other chips, `tan run` ─────────────────────────────────


def test_after_a_no_no_other_entry_starts(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, screen = _ask(tmp_path, monkeypatch, typed="no\nyes\n")
    assert _kinds(fake) == ["read"] and screen.count("Continue?") == 1
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert "tan needs an answer about the programs on the board for m55_h" in _message(out, 1)


def _two_cores(tmp_path, monkeypatch, core=None, **kw):
    """A project with a program for each M55 core. tan signs those that it flashes."""
    he, hp = updated(M55_HE), NEW_HP
    build = tmp_path / "build"
    build.mkdir()
    _metadata(tmp_path)
    slices = ""
    for p in (he, hp):
        name = p.name.decode()
        (build / f"{name}.bin").write_bytes(p.image)
        slices += (f"- {{core_id: {name}, os: zephyr, output_artefact: {name}.bin, status: ok, "
                   "flash_method: alif_mram_jlink, flash_args: {jlink_flash_device: PART_PROFILE, "
                   f'slot0_load_address: "0x{p.address:x}", confirm: true}}}}\n')
    (build / "system-manifest.yaml").write_text(
        'schema_version: 1\nhw_info: {sku: S, silicon: "alif:ensemble:e8"}\nslices:\n'
        f"{slices}helper_mcus: []\nboot_order: []\n", encoding="utf-8")
    (tmp_path / "sdk" / "scripts").mkdir()
    (tmp_path / "sdk" / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    then = (DEVICE, *(p for p in (he, hp) if core in (None, p.name.decode())))
    data, said = package(*then)

    def sign(flash_args, _shape, _ctx, _entry_id, _confirm, *, report, **_k):
        (build / "AppTocPackage.bin").write_bytes(data)
        (build / "app-package-map.txt").write_text(_map_text(said), encoding="latin-1")
        address = f"0x{REGION.end - len(data):x}"
        report["atoc"] = {"address": address, "size": len(data), "entries": [
            {"name": n, "objAddress": a} for n, a in said.entries]}
        return {**flash_args, "atoc": str(build / "AppTocPackage.bin"),
                "atoc_address": address}, "signed"

    monkeypatch.setattr(flash_cmd, "_resolve_flow_d_atoc_via_setools", sign)
    monkeypatch.setattr(flash_cmd, "venv_bin_dir", lambda *_a, **_k: None)
    monkeypatch.setattr(flash_cmd, "_flow_d_preflight", lambda *_a, **_k: None)  # as `_flow_d_run`
    monkeypatch.delenv("ALP_FLASH_REQUIRE_DPIDR", raising=False)
    tool = tmp_path / "tools" / ("JLinkExe.exe" if sys.platform == "win32" else "JLinkExe")
    tool.parent.mkdir()
    tool.write_text("\x7fELF", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tool.parent))
    return flash_cmd._run(
        app_path=".", build_root_arg=None, sdk_root_arg=str(tmp_path / "sdk"), board_yaml=None,
        core=core, helper=None, dry_run=False, skip_missing_tools=False, capture=True,
        cwd=str(tmp_path), **kw)


def test_two_cores_that_are_both_flashed_need_no_question(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    out = _two_cores(tmp_path, monkeypatch)
    assert out[0] == 0 and _kinds(fake) == FULL and _codes(out) == [], out
    assert _decision(out)["verdict"] == NOTHING_LOST


@pytest.mark.parametrize("signed", [True, False], ids=["tan signs", "supplied package"])
@pytest.mark.parametrize("built", [True, False], ids=["new build", "same build"])
def test_a_program_that_moves_is_asked_about_only_when_it_is_the_same_build(
        tmp_path, monkeypatch, signed, built):
    new, old = (updated(M55_HE), M55_HE) if signed else (NEW_HP, M55_HP)
    here = replace(old if built else new, address=new.address + 0x8000)
    fake = JLink(monkeypatch, board=_board(DEVICE, here, *([M55_HP] if signed else [])))
    before = _bytes(fake.board)
    out = _two_cores(tmp_path, monkeypatch) if signed else _ask(tmp_path, monkeypatch)[0]
    if built:
        assert out[0] == 0 and _kinds(fake) == FULL and _codes(out) == [], out
        assert _decision(out)["verdict"] == NOTHING_LOST
        return
    _nothing_happened(fake, out, before)
    assert _codes(out) == [NO_ANSWER] and _decision(out)["because"] == "not-judged"
    assert "is to run at another address but was not built again for it" in _message(out)


def test_core_leaves_the_other_core_out_and_tan_says_how_to_keep_it(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, board=_board(*NOW))
    before = _bytes(fake.board)
    out = _two_cores(tmp_path, monkeypatch, "m55_he")
    _nothing_happened(fake, out, before)
    assert _message(out) == (
        "alif_mram_jlink[m55_he]: After this flash the board no longer starts m55_hp. Nothing was "
        "written for this entry. To keep m55_hp, run the command without `--core`. " + NEXT)


@pytest.mark.parametrize("then", [THEN, HE_LOST])
def test_a_chip_that_was_not_measured_still_needs_the_flag(tmp_path, monkeypatch, then):
    monkeypatch.setattr(flash_sector_guard, "E8_SILICON", "another chip")
    fake = JLink(monkeypatch, board=_board(*NOW))
    out, screen = _ask(tmp_path, monkeypatch, then, typed="yes\n")
    assert out[0] == 1 and fake.scripts == [] and screen == "" and _codes(out) == [NO_ANSWER]
    assert "this write REPLACES the ENTIRE ATOC" in _message(out)
    out, screen = _ask(tmp_path, monkeypatch, then, typed="no\n", atoc_unqueryable=True)
    assert out[0] == 0 and _kinds(fake) == FULL and screen == "" and DELISTED not in _codes(out)
    assert _decision(out)["question"] is None


@pytest.mark.parametrize("flags, may", [
    ((), True), (("--ci",), False), (("--non-interactive",), False), (("--format", "json"), False)])
def test_tan_run_asks_the_same_question(tmp_path, monkeypatch, flags, may):
    """What it gives to `tan flash`."""
    from typer.testing import CliRunner

    from tan.cli import app

    seen = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("tan.commands.flash_options.can_prompt", lambda **kw: not any(kw.values()))
    monkeypatch.setattr(run_cmd, "_build", _stub_build)
    monkeypatch.setattr(run_cmd, "decide_run_action", lambda *_a, **_k: run_cmd.RunAction.FLASH)
    monkeypatch.setattr(
        flash_cmd, "_run", lambda **kw: seen.append(kw.get("old_data")) or (0, {}, [], [], None))
    CliRunner().invoke(app, ["run", "--flash", *flags])
    assert [a and a.terminal for a in seen] == [may]
