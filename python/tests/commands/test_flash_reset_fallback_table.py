# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `flash.reset-fallback` beside every end of a `tan flash`: its next step, and that it never
contradicts the entry's own error or another warning. The board and J-Link are simulated."""
from __future__ import annotations

import os

import pytest

from tan.commands import flash_cmd, jlink_running
from tests.commands import test_flash_raw as raw
from tests.commands.fake_probe import SERIAL, Probe
from tests.commands.flow_d_transcripts import DONE, HALTED, LOADED, NOT_HALTED, STOPPED_AT_HALT
from tests.commands.test_flash_halted_read import LOCKUP, RUNS, _zeros
from tests.commands.test_flash_reset_fallback import (
    AFTER, CODE, COMPARED, DUMP, DURING, FOLLOW, NOTHING, THERE, UNREAD, _raw, _resets_in, _said,
)
from tests.commands.test_flash_sector_guard import APP_AT, SPAN, JLink, _change_before, _flash, _jlink, _kind

#: When J-Link resets the board.
WHEN = {"before": ["read"], "in": ["write"], "after": ["boot", "compare", "halted compare"]}
#: The end of the run: `(status, next step for a reset before or in the write, next step for one after it)`.
#: `None`: no session of that kind follows.
ENDS = {
    "good": ("ok", COMPARED, AFTER), "lockup": ("ok", COMPARED, AFTER), "unread": ("ok", UNREAD, UNREAD),
    "probe lost after it": ("ok", UNREAD, None),
    "other data": ("failed", FOLLOW, FOLLOW), "cut off": ("failed", FOLLOW, FOLLOW),
    "failed, data there": ("failed", THERE, THERE), "failed, unread": ("failed", FOLLOW, FOLLOW),
    "no halt in the check": ("failed", NOTHING, None), "no halt in the write": ("failed", NOTHING, None),
    "probe lost before the second round": ("failed", FOLLOW, None),
}
#: What `_facts` shows when the run really came to that end.
REACHED = {
    "good": {"error": None, "crashed": False, "fresh": "verified", "last": "compare"},
    "lockup": {"error": None, "crashed": True, "fresh": "verified", "again": "lockup"},
    "unread": {"error": None, "fresh": "unreachable", "last": "compare"},
    "probe lost after it": {"error": None, "fresh": "not-read", "last": "write"},
    "other data": {"error": "flash.readback-mismatch", "fresh": "differs"},
    "cut off": {"error": "flash.entry-failed", "failed": "differs"},
    "failed, data there": {"error": "flash.entry-failed", "failed": "matches"},
    "failed, unread": {"error": "flash.entry-failed", "failed": "unreadable"},
    "no halt in the check": {"error": "flash.entry-failed", "written": "nothing", "last": "read"},
    "no halt in the write": {"error": "flash.entry-failed", "written": "nothing", "last": "write"},
    "probe lost before the second round": {
        "error": "flash.probe-verify-failed", "written": "unknown", "failed": None, "last": "write"},
}
#: Other facts with `--no-reset`. It has no boot check, so tan does not say that the new program crashed, and a
#: lost probe is first missed by the read-back.
NO_RESET = {"lockup": {"crashed": False}, "probe lost after it": {"fresh": "unreachable"}}
#: `--raw` looks at the chip after a good write only with `--readback`, and then no answer is a failure.
RAW = {
    "good": {"error": None}, "other data": {"error": "flash.readback-mismatch", "last": "compare"},
    "unread": {"error": "flash.readback-failed", "last": "compare"},
    "probe lost after it": {"error": "flash.probe-verify-failed", "last": "write"},
    **{end: {**REACHED[end], "error": "flash.raw-failed"} for end in (
        "cut off", "failed, data there", "failed, unread", "no halt in the check", "no halt in the write")},
}
NEEDS_READBACK = ("other data", "unread", "probe lost after it")
OFF = ("power off and on", "power-cycle")
ON = "eep the board switched on"


def _agrees(out):
    """The warning against everything else that this run says."""
    entry = out[1]["entries"][0]
    warning = _said(out)
    others = [entry["message"], *(i.message for i in out[2] if i.code not in (CODE, "flash.mram-window-unknown"))]
    text = " ".join(others)
    if any(word in text for word in OFF):
        assert ON not in warning, (warning, text)
    if "incomplete program" in text or f"K{ON}" in text and entry["status"] == "failed":
        assert ON in warning, (warning, text)
        assert "Nothing was written" not in warning and "no second" not in warning
    if "no second" in text or "no reason to flash" in text:
        assert "run the same command again" not in warning, (warning, text)
    if "run the same command again" in text:
        assert COMPARED not in warning, (warning, text)
    if NOTHING in warning:
        assert "nothing" in text.lower() or "wrote no" in text, text
        assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"
    assert ("error of this entry" in warning or NOTHING in warning) == (entry["status"] == "failed")
    if entry["status"] == "failed":
        assert out[2][0].severity == "error" and out[2][0].message == entry["message"]


def _facts(out, ran):
    jlink = _jlink(out)
    return {
        "error": next((i.code for i in out[2] if i.severity == "error"), None),
        "crashed": "flash.program-crashed" in [i.code for i in out[2]],
        "fresh": (jlink.get("freshReadback") or {}).get("state"),
        "again": (jlink.get("freshReadback") or {}).get("haltedRead", {}).get("because"),
        "failed": (jlink.get("failedWrite") or {}).get("state"),
        "written": (jlink.get("haltBeforeWrite") or {}).get("written"), "last": ran[-1]}


def _check(out, when, ran, end, reached, compared=True):
    facts = _facts(out, ran)
    assert {key: facts[key] for key in reached} == reached, facts
    status, early, late = ENDS[end]
    assert out[1]["entries"][0]["status"] == status and out[0] == (status == "failed"), out[1]["entries"][0]
    if not set(WHEN[when]) & set(ran):
        assert when == "after" or "write" not in ran
        assert CODE not in [i.code for i in out[2]]
        return
    step = late if when == "after" else early
    if step == COMPARED and not compared:
        step = DUMP.format(f" --probe-usb-path {raw.USB}")
    assert step is not None
    warning = _said(out)
    assert warning.endswith(f". {step}"), warning
    assert (DURING in warning) == (when != "after" and step != NOTHING)
    _agrees(out)


# ── Flow D ──────────────────────────────────────────────────────────────────


def _new(line, command):
    return line.startswith(command) and "new-" in line


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("when", WHEN)
@pytest.mark.parametrize("no_reset", [False, True], ids=["", "no-reset"])
@pytest.mark.parametrize("readback", [False, True], ids=["", "readback"])
def test_flow_d(tmp_path, monkeypatch, end, when, no_reset, readback):
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    Probe(monkeypatch)
    loads = []

    def stop(line):
        loads.append(line) if line.startswith("loadbin") else None
        return {"cut off": len(loads) == 2, "failed, data there": line == ("exit" if no_reset else "RSetType 2"),
                "failed, unread": _new(line, "verifybin"), "no halt in the write": line == "h"}.get(end, False)

    def then(n, script, _board, text):
        kind = _kind(script)
        if "compare" in kind and end == "other data":
            _zeros(script, APP_AT)
        if "compare" in kind and end in ("unread", "failed, unread"):
            return text.replace("E000EDF0 = ", "x ")
        if kind == "compare" and end == "lockup":
            return text.replace(RUNS, LOCKUP)
        if kind == "read" and end == "no halt in the check":
            return text.replace("00130003", RUNS)
        if kind == "write" and end == "no halt in the write":
            return text + STOPPED_AT_HALT
        if n == 1 and end.startswith("probe lost"):
            fake.emulators = ("000999000077",)
        return None

    second = end == "probe lost before the second round"
    fake = JLink(
        monkeypatch, emulators=(SERIAL,), after=_resets_in(*WHEN[when], then=then), stop_at=stop,
        before=_change_before(1) if second else None, stop_status=1 if end == "no halt in the write" else 139)
    before = fake.board.read(*SPAN)
    out = _flash(tmp_path, monkeypatch, probe_kwargs={
        "probe_serial": SERIAL, "no_reset": no_reset, "readback": readback})
    _check(out, when, fake.kinds, end, {**REACHED[end], **(NO_RESET.get(end, {}) if no_reset else {})})
    if ENDS[end][1] == NOTHING:
        assert fake.board.read(*SPAN) == before


# ── `--raw`, which has no `--no-reset` ──────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="--raw needs POSIX")
@pytest.mark.parametrize("end, readback", [
    pytest.param(end, readback, id=f"{end}{'-readback' if readback else ''}")
    for end in RAW for readback in (False, True) if readback or end not in NEEDS_READBACK])
@pytest.mark.parametrize("when", WHEN)
def test_raw(tmp_path, monkeypatch, end, when, readback):
    failed = end in ("cut off", "failed, data there", "failed, unread")
    given = {"no halt in the check": {"halt_out": NOT_HALTED + DONE},
             "no halt in the write": {"write_out": STOPPED_AT_HALT, "write_rc": 1}}.get(end, {})
    if failed:
        given = {"write_out": HALTED + LOADED + DONE, "write_rc": 1}
    if end in ("other data", "cut off"):
        given["read_back"] = {0: b"\0" * (2 * raw.SECTOR)}

    def change(kind, out, seen):
        if kind == "compare" and end in ("unread", "failed, unread"):
            return flash_cmd._Outcome(
                success=False, stdout="Could not read memory.\n" + DONE, returncode=1)
        if kind == "list" and "write" in seen and end == "probe lost after it":
            return flash_cmd._Outcome(success=True, returncode=0, stdout=(
                "J-Link[0]: Connection: USB, Serial number: 000999000077, ProductName: J-Link"))
        return out

    out, ran = _raw(tmp_path, monkeypatch, WHEN[when], change, readback=readback, **given)
    reached = {**RAW[end], **({"last": "compare" if readback else "write"} if end == "good" else {})}
    _check(out, when, ran, "other data" if end in NEEDS_READBACK else end, reached, compared=readback)
