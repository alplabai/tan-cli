# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1759: where tan reads the J-Link version that decides whether a write may start. The list of
the probes has tests in `test_next_steps.py`; here the halt check, and Commander beside another DLL."""
from __future__ import annotations

from dataclasses import replace

import pytest

from tan.commands import flash_jlink, flash_write_guard
from tan.commands.doctor_jlink import banner_version
from tan.core.jlink_output import loader_version, printed_version
from tests.commands import jlink_double
from tests.commands import test_flash_raw as raw
from tests.commands.flow_d_transcripts import STOPPED_AT_HALT
from tests.commands.test_flash_boot_list import CRC, NOW_2, THEN_2, ZERO, _board, _change, _kinds
from tests.commands.test_flash_boot_list import _run as _boot_list_run
from tests.commands.test_flash_sector_guard import (
    ARGS, JLink, _change_before, _codes, _flash, _jlink, _kind, _message, _records,
)
from tests.commands.test_flash_sessions import _lists, _seen
from tests.commands.test_next_steps import E8, TOO_OLD, _banner, posix

COMMANDER = "SEGGER J-Link Commander {} (Compiled x)\n"
DLL = "DLL version {}, compiled x\n"
NO_PROBE = {"probe_kwargs": {"enumerate_probes": lambda: []}}


def _prints(monkeypatch, banner, where):
    """J-Link starts with `banner` in every session whose script `where` accepts. It takes the place of
    the banner of the simulated board: two would be two starts of J-Link."""
    inner = jlink_double.now()

    def start(argv, script, *a, **k):
        out = inner(argv, script, *a, **k)
        rest = out.stdout.removeprefix("SEGGER J-Link Commander V10.16\n")
        return replace(out, stdout=f"{banner}\n{rest}") if where(script) else out

    monkeypatch.setattr(flash_jlink, "start", start)


def _e8(tmp_path, monkeypatch, banner, where=lambda _script: True, **kw):
    fake = _lists(monkeypatch, [])
    _prints(monkeypatch, banner, where)
    return fake, _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **kw)


# ── no list of the probes ───────────────────────────────────────────────────


def test_without_a_list_the_halt_check_shows_the_version(tmp_path, monkeypatch):
    """tan sees no J-Link on this PC and none is selected: a wrapper to another PC."""
    fake, out = _e8(tmp_path, monkeypatch, _banner("V8.82"), **NO_PROBE)
    assert fake.lists == [] and fake.kinds == ["read"]  # the halt check, once
    assert out[0] == 1 and _codes(out) == ["flash.probe-verify-failed"]
    said = _message(out)
    assert TOO_OLD.format("V8.82", said.partition("V8.82 (")[2].partition(")")[0]) in said
    assert out[1]["connection"]["cause"] is None
    check = _jlink(out)["haltCheck"]
    assert check["jlinkTooOld"] is True and check["reason"] == "J-Link V8.82 cannot write this chip"
    assert _jlink(out)["haltBeforeWrite"]["written"] == "nothing"


@pytest.mark.parametrize("banner", [_banner("V8.84"), _banner("V10.16"), "J-Link version unknown"])
def test_without_a_list_every_other_version_goes_on(tmp_path, monkeypatch, banner):
    fake, out = _e8(tmp_path, monkeypatch, banner, **NO_PROBE)
    assert out[0] == 0 and fake.lists == [] and "write" in fake.kinds
    assert "jlinkTooOld" not in _jlink(out)["haltCheck"]


@pytest.mark.parametrize("version,kinds", [("V8.82", ["read"]), ("V10.16", ["read"] * 3)])
def test_a_failed_halt_of_an_old_j_link_is_not_repeated(tmp_path, monkeypatch, version, kinds):
    fake = _lists(monkeypatch, [])
    inner = jlink_double.now()

    def start(argv, script, *a, **k):
        out = inner(argv, script, *a, **k)
        return replace(out, stdout=f"{_banner(version)}\n{STOPPED_AT_HALT}", success=False, returncode=1)

    monkeypatch.setattr(flash_jlink, "start", start)
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **NO_PROBE)
    assert fake.kinds == kinds  # with any other version, that failure is worth another try
    if version == "V8.82":
        assert "is too old to write the MRAM" in _message(out)
        assert out[1]["connection"]["cause"] is None


@pytest.mark.parametrize("halts", [True, False])
def test_a_version_that_only_a_later_halt_check_shows_counts_too(tmp_path, monkeypatch, halts):
    """The boot list needs a session of its own here, and a halt check follows it before the write. When
    only the halt fails there, the first check would count, but not for a J-Link that cannot write."""
    fake = JLink(monkeypatch, board=_board(*NOW_2), after=_change(CRC, ZERO, 0))
    inner, checks = jlink_double.now(), []

    def start(argv, script, *a, **k):
        out = inner(argv, script, *a, **k)
        checks.extend([script] if _kind(script) == "read" else [])
        if _kind(script) != "read" or len(checks) < 3:
            return out
        # Commander is new, so a failed halt alone would not stop the flash.
        old = COMMANDER.format("V10.16") + DLL.format("V8.82")
        rest = out.stdout.removeprefix("SEGGER J-Link Commander V10.16\n") if halts else STOPPED_AT_HALT
        return replace(out, stdout=old + rest, success=halts, returncode=int(not halts))

    monkeypatch.setattr(flash_jlink, "start", start)
    monkeypatch.setattr(flash_write_guard, "_device", lambda _plan: E8)
    out = _boot_list_run(tmp_path, monkeypatch, THEN_2)
    assert _kinds(fake) == ["read", "list", "read"] and _records() == []
    assert out[0] == 1 and "flash.probe-verify-failed" in _codes(out)
    assert "J-Link V8.82 (" in _message(out) and _jlink(out)["haltCheck"]["jlinkTooOld"] is True


def test_the_second_round_never_refuses_for_the_version(tmp_path, monkeypatch):
    """The first write session found changed data. Its halt check follows a write session."""
    fake = _lists(monkeypatch, [], before=_change_before(1))
    written = []

    def where(script):
        written.extend([script] if "loadbin" in script else [])
        return bool(written)

    _prints(monkeypatch, _banner("V8.82"), where)
    out = _flash(tmp_path, monkeypatch, flash_args=ARGS.replace("PART_PROFILE", E8), **NO_PROBE)
    assert fake.kinds[:4] == ["read", "write"] * 2 and out[0] == 0, _message(out)


def test_after_the_write_an_old_version_stops_nothing(tmp_path, monkeypatch):
    written = []

    def where(script):
        if "loadbin" in script:
            written.append(script)
            return False
        return bool(written)

    fake, out = _e8(tmp_path, monkeypatch, _banner("V8.82"), where, **NO_PROBE)
    assert written and out[0] == 0 and "write" in fake.kinds


@posix
def test_raw_reads_the_version_of_its_halt_check_too(tmp_path, monkeypatch):
    """`--raw` needs a selected probe, so it always has a list; this one shows no version."""
    data, paths = raw._setup(tmp_path, monkeypatch)
    manifest = tmp_path / "build" / "system-manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "jlink_flash_device: PART", f"jlink_flash_device: {E8}"), encoding="utf-8")
    fake = raw.FakeJlink(monkeypatch)
    fake.blobs = data
    _prints(monkeypatch, _banner("V8.82"), lambda script: "ShowEmuList" not in script)
    out = raw._run(tmp_path, [f"{paths[0]}@0x80010000", f"{paths[1]}@0x8057C000"])
    assert out[0] == 1 and _codes(out) == ["flash.probe-verify-failed"]
    assert len(fake.halt_checks) == 1 and "write" not in fake.kinds()
    assert "is too old to write the MRAM of this chip" in _message(out)


# ── Commander beside another DLL ────────────────────────────────────────────


@pytest.mark.parametrize("commander,dll,counts", [
    ("V8.82", "V10.16", (10, 16, "")), ("V10.16", "V8.82", (8, 82, "")),
    ("V8.82", None, (8, 82, "")), (None, "V8.82", (8, 82, "")), ("V8.82", "unknown", None),
    (None, None, None)])
def test_the_flash_loader_is_in_the_dll(commander, dll, counts):
    text = (COMMANDER.format(commander) if commander else "") + (DLL.format(dll) if dll else "")
    assert loader_version(text) == counts and banner_version(text) == (counts and counts[:2])


def test_the_other_users_still_read_the_first_line():
    assert printed_version(COMMANDER.format("V8.82") + DLL.format("V10.16")) == (8, 82, "")


@pytest.mark.parametrize("listed", [True, False])
@pytest.mark.parametrize("commander,dll,writes", [("V8.82", "V10.16", True), ("V10.16", "V8.82", False)])
def test_flash_decides_by_the_dll(tmp_path, monkeypatch, commander, dll, writes, listed):
    fake, out = _e8(tmp_path, monkeypatch, COMMANDER.format(commander) + DLL.format(dll),
                    **(_seen() if listed else NO_PROBE))
    assert ("write" in fake.kinds) is writes and (out[0] == 0) is writes
    assert bool(fake.lists) is listed and ("J-Link V8.82 (" in str(out[2])) is not writes
