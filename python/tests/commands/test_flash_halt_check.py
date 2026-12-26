# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the halt check before a write runs again when only the halt failed. Measured on an
E1M-AEN803: a program in lockup made 1 of 4 flashes stop there, because the core restarted while
J-Link tried to halt it. The harness is that of `test_flash_sector_guard.py`."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.fake_board import SECTOR, parse
from tests.commands.flow_d_transcripts import DONE, NOT_HALTED, STOPPED_AT_HALT
from tests.commands.test_flash_sector_guard import (
    JLink, _codes, _flash, _issue, _jlink, _kind, _message, _records,
)

NO_HALT = "the core could not be halted"


def _checks(monkeypatch, *answers, spoil=None, **kw):
    """`answers`: what the first halt checks print; the next ones are good."""
    left = list(answers)

    def after(_n, script, _board, text):
        if _kind(script) != "read" or not left:
            return None
        if spoil:
            spoil(script)
        return left.pop(0)

    return JLink(monkeypatch, after=after, **kw)


@pytest.mark.parametrize("text", [STOPPED_AT_HALT, NOT_HALTED + DONE])  # V10.16, V9.74
@pytest.mark.parametrize("failed", [1, 2])
def test_a_failed_halt_is_tried_again_before_the_write(tmp_path, monkeypatch, failed, text):
    fake = _checks(monkeypatch, *[text] * failed)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and fake.kinds == ["read"] * (failed + 1) + ["write", "boot", "compare"]
    jlink = _jlink(out)
    assert jlink["haltCheck"]["halted"] is True and jlink["haltCheck"]["tries"] == failed + 1
    assert [(r["session"], r["reason"], r["exitStatus"]) for r in jlink["sessionRetries"]] == [
        ("halt check", NO_HALT, None)] * failed
    logs = {r["transcript"] for r in jlink["sessionRetries"]} | {
        jlink["haltCheck"]["transcriptPath"]}
    assert len(logs) == failed + 1 and all(Path(p).is_file() for p in logs)
    assert _codes(out) == ["flash.session-retried"]
    assert _issue(out, "flash.session-retried").message == (
        "m55_hp: The core did not halt at first; tan tried the check "
        f"{'1 more time' if failed == 1 else '2 more times'}. Nothing was written by that.")
    assert [r.state for r in _records()] == ["done"]


def test_after_three_failed_halts_nothing_is_written(tmp_path, monkeypatch):
    fake = _checks(monkeypatch, *[STOPPED_AT_HALT] * 3)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"] * 3 and _records() == []
    assert _message(out) == (
        "alif_mram_jlink[m55_hp]: The core did not halt in 3 tries, so tan wrote nothing for this "
        "entry. If every earlier flash ended without an error, run `tan reset` and then the same "
        "command again at once. If not, or if that does not help, keep the board switched on and "
        f"contact Alp Lab support with {_jlink(out)['haltCheck']['transcriptPath']}.")
    assert len(_jlink(out)["sessionRetries"]) == 2 and _codes(out)[-1] == "flash.session-retried"


@pytest.mark.parametrize("text", [
    STOPPED_AT_HALT.replace("Script processing completed.\n", ""),  # J-Link may still run
    STOPPED_AT_HALT + "TAN_JLINK_STARTS=2\n",
    "J-Link>connect\nCannot connect to target.\n\nScript processing completed.\n",
    NOT_HALTED.replace("00110003", "FFFFFFFF").replace(
        "WARNING: CPU could not be halted", "") + DONE,  # no answer
])
def test_another_failure_of_the_halt_check_is_not_tried_again(tmp_path, monkeypatch, text):
    fake = _checks(monkeypatch, text)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read"]
    assert "sessionRetries" not in _jlink(out) and "3 tries" not in _message(out)


@pytest.mark.parametrize("seen, sessions", [("0x4C013477", 2), ("0x0BE12477", 1)])
def test_no_second_try_on_another_chip(tmp_path, monkeypatch, seen, sessions):
    from tan.commands import flash_write_guard

    def check_id(_inputs, _ctx, _guard, _exe, _facts, report, *_a, **_k):
        report.setdefault("jlink", {})["idCheck"] = {"dpidr": "0x4C013477"}

    monkeypatch.setattr(flash_write_guard, "check_id", check_id)
    fake = _checks(monkeypatch, f"DPIDR: {seen}\n" + STOPPED_AT_HALT)
    _flash(tmp_path, monkeypatch)
    assert fake.kinds.count("read") == sessions


def test_the_data_of_a_failed_try_is_never_used(tmp_path, monkeypatch):
    """The first try left whole files; the second one reads nothing, and J-Link does not say so."""
    tries = []

    def spoil(script):
        tries.append(1)
        for name, path, _address, _size in parse(script):
            if name == "savebin":
                Path(path).write_bytes(b"\x33" * SECTOR)

    def after(n, script, _board, _text):
        if _kind(script) != "read":
            return None
        if n == 0:
            spoil(script)
            return NOT_HALTED + DONE
        for name, path, _address, _size in parse(script):
            assert name != "savebin" or Path(path).read_bytes() != b"\x33" * SECTOR
            Path(path).unlink(missing_ok=True)
        return None

    def before(n, script, _board):
        if n == 1:
            assert not any(Path(c[1]).exists() for c in parse(script) if c[0] == "savebin")

    fake = JLink(monkeypatch, after=after, before=before)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 1 and fake.kinds == ["read", "read"] and tries


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@pytest.mark.parametrize("failed", [1, 3])
def test_raw(tmp_path, monkeypatch, failed):
    _blobs, paths = raw._setup(tmp_path, monkeypatch)
    fake = raw.FakeJlink(monkeypatch)
    good, spawn, seen = fake.halt_out, fake._spawn, []

    def answer(argv, script, *a, **k):
        if raw.is_halt_check(script):
            seen.append(script)
            fake.halt_out = STOPPED_AT_HALT if len(seen) <= failed else good
        return spawn(argv, script, *a, **k)

    jlink_double.put(monkeypatch, answer)
    rc, data, issues, _lines, _sdk = raw._run(tmp_path, raw._specs(paths))
    assert rc == (0 if failed == 1 else 1) and len(seen) == min(failed + 1, 3)
    assert len(data["entries"][0]["jlink"]["sessionRetries"]) == min(failed, 2)
    assert "flash.session-retried" in [i.code for i in issues]
    assert fake.kinds()[:1] == (["write"] if failed == 1 else [])
