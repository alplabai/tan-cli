# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: another board or another probe after the checks of `tan flash`, a list of the probes
without a proven end, and what counts for one entry. The board and J-Link are simulated."""
from __future__ import annotations

import os

import pytest

from tan.commands import flash_listing, jlink_notes
from tan.commands.flash_sessions import Judged, Sessions
from tan.core import jlink_session as js
from tan.core.flow_d_messages import session_retried
from tan.core.jlink_probe import JLinkProbe
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED, starts
from tests.commands.test_flash_chip_changed import CHIP, OTHER, _known
from tests.commands.test_flash_old_records import _rerun
from tests.commands.test_flash_read_session import BEFORE
from tests.commands.test_flash_sector_guard import (
    APP, APP_AT, ATOC, ATOC_AT, ON_C, SPAN, JLink, _change_before, _codes, _expected, _flash, _jlink,
    _kind, _message, _records,
)
from tests.commands.test_flash_sessions import O, _lists, _rows, _seen
from tests.commands.test_flash_write_guard import _timed_out, _two_slices

#: As on Windows and macOS: tan cannot see the USB devices.
UNLISTED = {"probe_kwargs": {"enumerate_probes": lambda: None}}
FIRST, SECOND = "000999000001", "000999000002"


def _banner(write=OTHER, check=CHIP, cut=False):
    """`after` for `JLink`: the chip ID that the halt check and the write session show."""
    def after(_n, script, _board, text):
        shown = {"read": check, "write": write}.get(_kind(script))
        text = starts(text, (shown,)) if shown else text
        return text.replace("Script processing completed.", "") if (
            cut and _kind(script) == "write") else text

    return after


# ── another chip in the write session ───────────────────────────────────────


@pytest.mark.parametrize("armed", [True, False])
def test_a_write_that_met_another_chip_is_never_good(tmp_path, monkeypatch, armed):
    if armed:
        _known(monkeypatch)
    fake = JLink(monkeypatch, after=_banner())
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]  # nothing touches that board again
    assert _codes(out) == ["flash.entry-failed"]
    said = _message(out)
    (record,) = _records()
    for part in (CHIP, OTHER, "may have gone to another board", "Do not run the command again yet",
                 "Keep the board switched on", "check which board is connected", str(record.path)):
        assert part in said, said
    assert record.state != "done" and record.chip_id == CHIP
    jlink = _jlink(out)
    assert jlink["haltBeforeWrite"]["written"] == "unknown"
    assert jlink["failedWrite"]["state"] == "not-read"
    assert [r[2] for r in _rows(out) if r[0] == "MRAM write"] != ["ok"]


@pytest.mark.parametrize("seen", [CHIP, CHIP.lower(), None, "0xFFFFFFFF"])
def test_the_same_chip_or_no_readable_id_in_the_write_is_no_other_board(tmp_path, monkeypatch, seen):
    _known(monkeypatch)
    fake = JLink(monkeypatch, after=_banner(write=seen))
    assert _flash(tmp_path, monkeypatch)[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]


def test_a_write_to_another_chip_that_may_still_run_says_both(tmp_path, monkeypatch):
    _known(monkeypatch)
    fake = JLink(monkeypatch, after=_banner(cut=True))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert OTHER in _message(out) and "J-Link may still be writing: wait until" in _message(out)
    assert _records()[0].jlink_may_run


def test_the_next_entry_does_not_start_after_another_chip(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    _known(monkeypatch)
    fake = JLink(monkeypatch, after=_banner())
    out = _flash(tmp_path, monkeypatch)
    assert fake.kinds == ["read", "write"]
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert "tan could not confirm that the expected chip was still connected" in _message(out, 1)


def test_other_data_on_another_board_starts_no_second_round(tmp_path, monkeypatch):
    """The check of the old data fails there, because it is another board."""
    _known(monkeypatch)

    def before(_n, script, board):
        if _kind(script) == "write":
            for at in list(board.sectors):
                board.poke(at, b"\x55" * 0x4000)

    fake = JLink(monkeypatch, before=before, after=_banner())
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write"]
    assert _codes(out) == ["flash.entry-failed"] and OTHER in _message(out)
    assert _records()[0].state != "done"


@pytest.mark.parametrize("armed", [True, False])
def test_the_data_of_the_first_board_is_not_for_the_other(tmp_path, monkeypatch, armed):
    if armed:
        _known(monkeypatch)
    fake = JLink(monkeypatch, after=_banner())
    assert _flash(tmp_path, monkeypatch, probe_kwargs=ON_C)[0] == 1
    (record,) = _records()
    if armed:
        _known(monkeypatch, OTHER)
    board = fake.board  # the other one, which has other data everywhere
    for at in list(board.sectors):
        board.poke(at, b"\x33" * 0x4000)
    before = board.read(*SPAN)
    fake = JLink(monkeypatch, board=board, after=_banner(check=OTHER))
    _fake, out = _rerun(tmp_path, monkeypatch, None, fake=fake)
    assert out[0] == 0 and "old data" not in _message(out).lower(), _message(out)
    assert board.read(*SPAN) == _expected(before, (APP_AT, APP), (ATOC_AT, ATOC))
    assert next(r for r in _records() if r.path == record.path).state != "done"


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_raw_met_another_chip(tmp_path, monkeypatch):
    _known(monkeypatch)
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch, halt_out=starts(HALTED + DONE, (CHIP,)),
                         write_out=starts(HALTED + LOADED + DONE, (OTHER,)))
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    said = data["entries"][0]["message"]
    assert rc == 1 and fake.kinds() == ["write"] and CHIP in said and OTHER in said
    assert "Do not run the command again yet" in said
    assert [i.code for i in issues if i.severity == "error"] == ["flash.entry-failed"]
    assert all(r.state != "done" for r in _records())


# ── without `expect_dpidr`, the first chip ID of the run counts ─────────────


def _from(nth, *ids):
    """`after`: the sessions from the `nth` one on are on another board. `ids`: before, then."""
    return lambda n, _script, _board, text: starts(text, ((ids or (CHIP, OTHER))[n >= nth],))


def test_a_second_round_on_another_board_writes_nothing(tmp_path, monkeypatch):
    """The check of the old data in the first write session fails, and then the board is swapped."""
    fake = JLink(monkeypatch, after=_from(2), before=_change_before(1))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "read"]
    assert f"the first check of this run read {CHIP}, but the halt check after it read {OTHER}" in (
        _message(out))
    assert out[1]["connection"]["cause"] == "wrong-chip"


def test_the_next_entry_on_another_board_writes_nothing(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = JLink(monkeypatch, after=_from(4))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "write", "boot", "compare", "read"]
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "failed"]
    assert "Nothing was written for this entry: the first check of this run read" in _message(out, 1)


def test_entries_of_two_probes_can_have_two_chips():
    seen, good = Sessions(), Judged(js.Outcome.OK, None, None, True)
    for probe, chip in ((FIRST, CHIP), (SECOND, OTHER), (FIRST, OTHER)):
        seen.probe = probe
        seen.add("halt check", js.Kind.READ, O(success=True, returncode=0, stdout=(
            f"Found SW-DP with ID {chip}\n")), good, "exit\n", None)
    assert seen.chips == {FIRST: CHIP, SECOND: OTHER} and seen.chip({}) == CHIP
    assert seen.chip({"idCheck": {"dpidr": OTHER}}) == OTHER  # the project of the entry says so


def test_a_first_session_without_an_id_compares_nothing(tmp_path, monkeypatch):
    fake = JLink(monkeypatch, after=lambda n, _s, _b, text: starts(text, (CHIP,)) if n else None)
    assert _flash(tmp_path, monkeypatch)[0] == 0
    assert fake.kinds == ["read", "write", "boot", "compare"]


@pytest.mark.parametrize("readback", [False, True])
@pytest.mark.parametrize("nth, kinds, left", [
    (2, ["read", "write", "boot"], "did not check whether the new program started on the first one"),
    (3, ["read", "write", "boot", "compare"], "could not compare the first one with the new data")])
def test_another_board_after_a_good_write(tmp_path, monkeypatch, nth, kinds, left, readback):
    fake = JLink(monkeypatch, after=_from(nth))
    out = _flash(tmp_path, monkeypatch, probe_kwargs={"readback": readback})
    assert out[0] == 0 and fake.kinds == kinds
    said = [i.message for i in out[2] if left in i.message and i.severity == "warning"]
    assert len(said) == 1 and CHIP in said[0] and OTHER in said[0]
    assert "no reason to flash the first one again" in said[0]
    assert _jlink(out)["freshReadback"]["state"] != "verified"
    assert not any("sleeps" in i.message for i in out[2])


@pytest.mark.parametrize("nth", [2, 3])
def test_another_board_after_a_failed_write(tmp_path, monkeypatch, nth):
    """`nth` 3: the first read-back finds a core in lockup, and the second one meets the other board."""
    def after(n, script, board, text):
        text = _from(nth)(n, script, board, text)
        return text.replace("E000EDF0 = 0", "E000EDF0 = 000B0001 \nE000EDF0 = 0", 1) if (
            n == 2 and nth == 3) else text

    fake = JLink(monkeypatch, after=after, stop_at=lambda line: line == "RSetType 2")
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds[:2] == ["read", "write"] and len(fake.kinds) == nth + 1
    for part in (CHIP, OTHER, "The write failed on the board", "keep it switched on"):
        assert part in _message(out), _message(out)


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
def test_a_raw_read_back_on_another_board_is_not_compared(tmp_path, monkeypatch):
    blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch, halt_out=starts(HALTED + DONE, (CHIP,)),
                         write_out=starts(HALTED + LOADED + DONE, (CHIP,)))
    fake.blobs = blobs

    def start(argv, script, *a, **k):
        done = fake._spawn(argv, script, *a, **k)
        if "savebin" in script:
            done.stdout = starts(done.stdout, (OTHER,))
        return done

    jlink_double.put(monkeypatch, start)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths), readback=True)
    said = data["entries"][0]["message"]
    assert rc == 1 and CHIP in said and OTHER in said and "could not compare" in said
    assert [i.code for i in issues if i.severity == "error"] == ["flash.readback-failed"]


# ── another probe, where tan cannot see the USB devices ─────────────────────


def _swap(monkeypatch, nth, serials=(FIRST, SECOND)):
    """The lists from the `nth` one on show the second probe."""
    fake = JLink(monkeypatch, emulators=(serials[0],))
    spawn, lists = fake._spawn, []

    def start(argv, script, *a, **k):
        if "ShowEmuList" in script:
            lists.append(script)
            fake.emulators = (serials[len(lists) >= nth],)
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, start)
    return fake


@pytest.mark.parametrize("nth, kinds", [(2, []), (3, ["read"])])
def test_a_probe_swapped_before_the_write_stops_it(tmp_path, monkeypatch, nth, kinds):
    fake = _swap(monkeypatch, nth)
    out = _flash(tmp_path, monkeypatch, **UNLISTED)
    assert out[0] == 1 and fake.kinds == kinds
    assert "flash.probe-verify-failed" in _codes(out)
    assert (f"J-Link now finds another probe (serial {SECOND}) than the one tan checked first (serial "
            f"{FIRST}). Check which board is connected and run the command again.") in _message(out)
    assert out[1]["connection"]["cause"] == "probe-changed"


def test_a_probe_swapped_before_the_next_entry_stops_it(tmp_path, monkeypatch):
    _two_slices(monkeypatch)
    fake = _swap(monkeypatch, 6)  # one entry has five lists
    out = _flash(tmp_path, monkeypatch, **UNLISTED)
    assert out[0] == 1 and fake.kinds == ["read", "write", "boot", "compare"]
    assert [e["status"] for e in out[1]["entries"]] == ["ok", "failed"]
    assert f"another probe (serial {SECOND})" in _message(out, 1)


@pytest.mark.parametrize("listed", [False, True])
@pytest.mark.parametrize("chosen", [None, FIRST])
@pytest.mark.parametrize("nth, left", [
    (4, "did not check whether the new program started on the first one"),
    (5, "could not compare the first one with the new data")])
def test_a_probe_swapped_after_the_write(tmp_path, monkeypatch, nth, left, chosen, listed):
    """`listed`: tan sees the USB devices, so no list of J-Link is needed to notice it."""
    fake = _swap(monkeypatch, nth)
    kwargs = {"readback": True, "probe_serial": chosen, "enumerate_probes": lambda: None}
    if listed:
        done = {4: "write", 5: "boot"}[nth]
        kwargs["enumerate_probes"] = lambda: [JLinkProbe("1-2", FIRST) if (
            done not in fake.kinds) else JLinkProbe("1-3", SECOND)]
    out = _flash(tmp_path, monkeypatch, probe_kwargs=kwargs)
    assert out[0] == 0 and "compare" not in fake.kinds
    assert out[1]["connection"]["cause"] in ("probe-changed", "probe-lost")
    said = [i.message for i in out[2] if left in i.message and i.severity == "warning"]
    assert len(said) == 1 and FIRST in said[0] and SECOND in said[0], out[2]
    assert not any("sleeps" in i.message for i in out[2])


def test_the_same_probe_with_other_zeros_is_no_swap(tmp_path, monkeypatch):
    fake = _swap(monkeypatch, 3, (FIRST, FIRST.lstrip("0")))
    assert _flash(tmp_path, monkeypatch, **UNLISTED)[0] == 0 and "write" in fake.kinds


# ── a list behind a wrapper ─────────────────────────────────────────────────

LOST = O(success=False, stderr="Connection to host closed.", returncode=255)
#: J-Link died in the list, and the wrapper ends with a code of its own.
CUT = "SEGGER J-Link Commander V9.74\nJ-Link Command File read successfully.\nProcessing script file...\n"
SAID = "wrapper: J-Link crashed\n"
STARTS = "TAN_JLINK_STARTS=1\n"


def _wrapped(monkeypatch):
    monkeypatch.setattr(flash_listing, "is_wrapper", lambda _exe: True)


@pytest.mark.parametrize("nth", [1, 3])
@pytest.mark.parametrize("bad", [
    LOST, _timed_out(""), _timed_out(CUT + STARTS),
    O(success=False, stdout=CUT, stderr=SAID, returncode=7),
    O(success=False, stdout=CUT, returncode=255),
    # It shows two starts and counts one, so the count is no proof.
    O(success=False, stdout=CUT * 2, stderr=STARTS, returncode=7),
    # The status of a crash alone: it can be the one of the wrapper.
    BEFORE, O(success=False, returncode=139),
], ids=["lost", "time limit", "time limit with a count", "7 without a count", "cut", "wrong count",
        "139 without a count", "139 without output"])
def test_a_list_behind_a_wrapper_without_an_end_stops_the_run(tmp_path, monkeypatch, bad, nth):
    """J-Link can still run on the other PC, so tan starts no other one."""
    _two_slices(monkeypatch)
    _wrapped(monkeypatch)
    notes = []
    monkeypatch.setattr(jlink_notes, "left_early", lambda _n, ended=True, **_k: notes.append(ended))
    fake = _lists(monkeypatch, [bad], nth)
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and len(fake.lists) == nth and "write" not in fake.kinds
    assert [e["status"] for e in out[1]["entries"]] == ["failed", "skipped"]
    assert "may still be running" in _message(out) and notes == [False]


#: What our own wrapper gives for a crash of J-Link V10.16 in the list (it ends with 7).
OURS = O(
    success=False, returncode=7, stdout=(
        "TAN_PROBE_ISOLATED_USB_PATH=1-2\n"
        "SEGGER J-Link Commander V10.16 (Compiled Dec 22 2026 14:34:55)\n"
        "DLL version V10.16, compiled Dec 22 2026 14:27:13\n\n\n"
        "J-Link Command File read successfully.\nProcessing script file...\n"
        "J-Link>exec DisableAutoUpdateFW\nOK (returned: 0)\n"),
    stderr=(
        "jlink-run: probe firmware   J-Link V13 compiled Aug 26 2026 13:07:02\n"
        "jlink-run: selecting emulator by serial 000999000001 (unambiguous under the mask)\n"
        '--: line 28: 4242 Segmentation fault         (core dumped) "$JLINK_BIN" $JLINK_SEL "$@"\n'
        "jlink-run: JLinkExe crashed (rc=139) on attempt 1/1 -- no write op seen, giving up\n"
        + STARTS))


@pytest.mark.parametrize("bad", [
    OURS, O(success=False, stdout=CUT, stderr=STARTS, returncode=139),
    O(success=False, stdout=CUT, stderr=SAID + STARTS, returncode=7),
    O(success=False, stdout=CUT, stderr=SAID + STARTS, returncode=3),  # the number does not count
], ids=["our wrapper", "139", "7", "3"])
def test_a_crashed_list_behind_a_wrapper_is_read_again(tmp_path, monkeypatch, bad):
    _wrapped(monkeypatch)
    fake = _lists(monkeypatch, [bad])
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 0 and "write" in fake.kinds, _message(out)
    assert _rows(out)[0][2] == "crashed-before-target" and _rows(out)[1][1:] == (2, "ok")


@pytest.mark.parametrize("bad", [
    O(success=False, stderr="wrapper: no such place\nTAN_JLINK_STARTS=0\n", returncode=3),
    O(success=False, stderr=SAID + STARTS, returncode=7),  # it keeps J-Link's output for itself
    O(success=False, stderr=STARTS, returncode=139),
], ids=["refused", "7", "139"])
def test_a_reported_end_without_a_shown_crash_is_not_repeated(tmp_path, monkeypatch, bad):
    _wrapped(monkeypatch)
    fake = _lists(monkeypatch, [bad])
    out = _flash(tmp_path, monkeypatch, **_seen())
    assert out[0] == 1 and len(fake.lists) == 1 and "may still be running" not in _message(out)


# ── what counts for one entry ───────────────────────────────────────────────


def test_tries_and_crashes_count_for_one_entry():
    seen, crash = Sessions(), js.Outcome.CRASHED_BEFORE_TARGET
    bad = Judged(crash, js.cause_of(crash), None, True)
    for _entry in range(2):
        seen.new_entry()
        for number in (1, 2):
            seen.add("halt check", js.Kind.READ, BEFORE, bad, "exit\n", None)
            assert seen.attempts[-1].attempt == number and seen.crashes() == number
    assert len(seen.attempts) == 4


def test_the_warning_names_a_session_once():
    said = session_retried([("read-back", "139"), ("read-back", "139"), ("halt check", "139")])
    assert said.startswith("J-Link crashed in the read-back two times (exit status 139), halt check (exit")
    assert said.count("read-back") == 1
