# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1761: the halt check refuses when it does not see the chip that the wrong-board check read.
The simulated J-Link is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from tan.commands import flash_write_guard
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import DONE, HALTED, STOPPED_AT_HALT
from tests.commands.test_flash_boot_list import (
    CRC, NOW_2, THEN_2, ZERO, _board, _broken_at_the_list, _change, _kinds, _run, _spawns,
)
from tests.commands.test_flash_read_session import CRASHED
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _jlink, _kind, _message, _records,
)

CHIP, OTHER = "0x4C013477", "0x0BE12477"


def _known(monkeypatch, value=CHIP):
    def check_id(_inputs, _ctx, _guard, _exe, _facts, report, *_a, **_k):
        report.setdefault("jlink", {})["idCheck"] = {"dpidr": value}

    monkeypatch.setattr(flash_write_guard, "check_id", check_id)


def _seen(value, only=None):
    """`after` for `JLink`: the banner of the halt checks (`only`: the one with this number)."""
    count = []

    def after(_n, script, _board, text):
        if _kind(script) != "read":
            return None
        count.append(1)
        shown = CHIP if only is not None and len(count) - 1 != only else value
        return f"Found SW-DP with ID {shown}\nDPIDR: {shown}\n{text}" if shown else None

    return after


@pytest.mark.parametrize("seen", [OTHER, None, "0xFFFFFFFF", "0x00000000"])
def test_another_chip_or_none_is_refused_before_the_write(tmp_path, monkeypatch, seen):
    _known(monkeypatch)
    fake = JLink(monkeypatch, after=_seen(seen))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] and _records() == []
    assert _codes(out) == ["flash.entry-failed"]  # as the chip ID check
    read = f"read {OTHER}" if seen == OTHER else "read no chip ID"
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: Nothing was written for this entry: the chip ID check read "
        f"{CHIP}, but the halt check after it {read}. The board or its connection changed in "
        "between. Check that the right board is connected and that its cable sits firmly, and run "
        "the same command again; if several boards are connected, choose the probe with "
        "--probe-serial, or on Linux with --probe-usb-path.")
    check = _jlink(out)["haltCheck"]
    assert check["dpidr"] == (OTHER if seen == OTHER else None) and check["chipChanged"] is True
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing" and check["transcriptTail"]


@pytest.mark.parametrize("known, seen", [
    (CHIP, CHIP), (CHIP, CHIP.lower()), (None, OTHER), (None, None)])
def test_the_same_chip_or_no_known_id_goes_on(tmp_path, monkeypatch, known, seen):
    _known(monkeypatch, known)
    fake = JLink(monkeypatch, after=_seen(seen))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read", "write", "boot", "compare"]
    assert "chipChanged" not in _jlink(out)["haltCheck"]


def test_a_failed_halt_on_another_chip_names_the_chip(tmp_path, monkeypatch):
    _known(monkeypatch)
    fake = JLink(monkeypatch, after=lambda *_a: f"DPIDR: {OTHER}\n{STOPPED_AT_HALT}")
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"]
    assert OTHER in _message(out) and "did not halt" not in _message(out)


@pytest.mark.parametrize("answer, said", [
    (CRASHED, "J-Link crashed"),
    (raw.flash_cmd._Outcome(success=False, stdout="S/N: 1\n", returncode=255), "did not finish"),
    (raw.flash_cmd._Outcome(success=False, stdout="", returncode=1, started=False), "did not start"),
])
def test_a_session_that_did_not_get_that_far_keeps_its_own_message(
        tmp_path, monkeypatch, answer, said):
    _known(monkeypatch)
    fake = JLink(monkeypatch)
    monkeypatch.setattr(raw.flash_cmd, "_spawn_jlink", lambda argv, script, *a, **k: (
        fake._spawn(argv, script, *a, **k) if "ShowEmuList" in script else answer))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and said in _message(out) and "chip ID check read" not in _message(out)


def test_a_board_that_changes_in_the_session_for_the_list_is_found_after_it(tmp_path, monkeypatch):
    """The halt check after an extra session sees it too, also when the halt fails there."""
    _known(monkeypatch)
    spoil, banner = _change(CRC, ZERO, 0), _seen(OTHER, only=2)  # after the list

    def after(n, script, board, text):
        spoil(n, script, board, text)
        return banner(n, script, board, text)

    fake = JLink(monkeypatch, board=_board(*NOW_2), after=after)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and _kinds(fake) == ["read", "list", "read"] and _records() == []
    assert f"check after it read {OTHER}" in _message(out)


def test_no_id_after_an_extra_session_is_no_failed_halt(tmp_path, monkeypatch):
    """With V10.16, a failed halt there lets the flash go on. A missing ID does not."""
    _known(monkeypatch)
    spoil = _change(CRC, ZERO, 0)

    def after(n, script, board, text):
        spoil(n, script, board, text)
        return _seen(CHIP)(n, script, board, text) if n < 2 else (
            f"SEGGER J-Link Commander V10.16\n{STOPPED_AT_HALT}" if _kind(script) == "read" else None)

    fake = JLink(monkeypatch, board=_board(*NOW_2), after=after)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and "write" not in _kinds(fake) and "read no chip ID" in _message(out)


def test_no_later_entry_starts_on_that_board():
    from types import SimpleNamespace

    from tan.commands.flash_cmd import _Outcome
    from tan.core import flow_d_messages as messages

    ctx = SimpleNamespace(stopped_by=[], ctrl_c_in=[])
    block = {"idCheck": {"dpidr": CHIP}}
    outcome = _Outcome(success=True, stdout=f"DPIDR: {OTHER}\n{HALTED}{DONE}", returncode=0)
    text = flash_write_guard._halt_result(
        outcome, ctx, "e", messages.RAW, block, (), 1, {"tries": 1})
    assert text.startswith("No --raw region was written: the chip ID check read")
    assert ctx.stopped_by == [("e", messages.STOP_CHIP)]
    assert messages.not_started("f", *ctx.stopped_by[0]) == (
        f"f{messages.NOT_STARTED}the connected chip was not the same any more for e. First do what "
        "the message for e says.")


def test_with_an_open_flash_the_board_must_stay_on(monkeypatch):
    from types import SimpleNamespace

    from tan.commands.flash_cmd import _Outcome
    from tan.core import flow_d_messages as messages

    row = {"path": "kept", "writeGood": False, "onlyErased": False}
    for seen, said in ((None, "kept"), (OTHER, OTHER)):
        block = {"idCheck": {"dpidr": CHIP}, "openBackups": {"records": [row]}}
        text = f"DPIDR: {seen}\n" if seen else ""
        assert said in flash_write_guard._halt_result(
            _Outcome(success=True, stdout=f"{text}{HALTED}{DONE}", returncode=0),
            SimpleNamespace(stopped_by=[], ctrl_c_in=[]), "e", messages.FLOW_D, block, (), 1,
            {"tries": 1})


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@pytest.mark.parametrize("seen, rc", [(CHIP, 0), (OTHER, 1), (None, 1)])
def test_raw(tmp_path, monkeypatch, seen, rc):
    _known(monkeypatch)
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(
        monkeypatch, halt_out=(f"DPIDR: {seen}\n" if seen else "") + HALTED + DONE)
    got, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    assert got == rc and ("write" in fake.kinds()) == (rc == 0)
    if rc:
        assert "No --raw region was written: the chip ID check read" in data["entries"][0]["message"]
        assert "flash.entry-failed" in [i.code for i in issues]


def test_no_second_session_on_another_board_for_the_list(tmp_path, monkeypatch):
    """Without this, a failed read of the list would halt that board once more."""
    _known(monkeypatch)
    fake = JLink(monkeypatch, board=_board(*NOW_2))

    def answer(_kind, _n, script):
        out = _broken_at_the_list(fake, script, 1) if "list-" in script else None
        return out and replace(out, stdout=f"DPIDR: {OTHER}\n{out.stdout}")

    seen = _spawns(monkeypatch, fake, answer)
    out = _run(tmp_path, monkeypatch, THEN_2)
    assert out[0] == 1 and seen == ["read"] and f"read {OTHER}" in _message(out)
