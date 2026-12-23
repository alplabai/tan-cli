# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a Flow D write stays inside the MRAM of the module. The window is the one of
`--raw`; when the SDK does not know it, tan says so and goes on. Also here: the warning for a J-Link
that ignores a failed halt."""
from __future__ import annotations

import pytest

from tan.commands import flash_placement, flash_raw
from tan.core.raw_write import RawError
from tests.commands.test_flash_sector_guard import (
    APP_AT, ARGS, SECTOR, JLink, _codes, _flash, _issue, _message,
)
from tests.commands.test_flash_write_guard import _two_slices

END = 0x80580000


def _at(address):
    return ARGS.replace("0x8057F5B0", f"0x{address:08X}")


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("address, size", [
    (END, 0xA50),  # above the end
    (0x8057F5B0, 0xA51),  # one byte too long
    (0x7FFFF000, 0x100),  # below the start
])
def test_an_image_outside_the_mram_is_refused(tmp_path, monkeypatch, address, size, dry_run):
    fake = JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, atoc=b"\x5a" * size, flash_args=_at(address),
                 dry_run=dry_run)
    assert out[0] == 1 and fake.scripts == []
    assert "flash.write-outside-mram" in _codes(out)
    assert _issue(out, "flash.write-outside-mram").severity == "error"
    said = _message(out)
    assert "the MRAM of this module is 0x80000000-0x80580000" in said
    assert f"atoc at 0x{address:08X}-0x{address + size:08X}" in said and "app at" not in said


@pytest.mark.parametrize("window, refused", [
    ((0x80000000, 0x580000), False), ((0x80000000, 0x57F000), True),
    ((0x80010000, 0x570000), False), ((0x80010001, 0x56FFFF), True)])
def test_the_whole_sectors_count(tmp_path, monkeypatch, window, refused):
    fake = JLink(monkeypatch)
    monkeypatch.setattr(flash_raw, "_mram_window", lambda _ctx: window)
    out = _flash(tmp_path, monkeypatch, atoc=b"\x5a" * 16, flash_args=_at(0x8057C000))
    assert (out[0] == 1, fake.scripts == []) == (refused, refused), out


def test_an_unknown_window_is_one_warning_per_run(tmp_path, monkeypatch):
    def unknown(_ctx):
        raise RawError("no metadata")

    _two_slices(monkeypatch)
    JLink(monkeypatch)
    monkeypatch.setattr(flash_raw, "_mram_window", unknown)
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0 and _codes(out) == ["flash.mram-window-unknown"]
    said = _issue(out, "flash.mram-window-unknown")
    assert said.severity == "warning" and "did not check" in said.message
    assert flash_placement.mram_window(object()) is None


def test_the_overlap_is_still_found_first(tmp_path, monkeypatch):
    JLink(monkeypatch)
    out = _flash(tmp_path, monkeypatch, flash_args=_at(APP_AT + SECTOR))
    assert out[0] == 1 and "rewrites whole 16 KiB sectors" in _message(out)
    assert "0xFF" not in _message(out) and "erase each other" not in _message(out)


# ── a J-Link that ignores a failed halt ─────────────────────────────────────


@pytest.mark.parametrize("version, warned", [("V9.74", True), ("V9.74b", True), ("V10.16", False)])
def test_a_jlink_that_ignores_a_failed_halt_is_a_warning(tmp_path, monkeypatch, version, warned):
    _two_slices(monkeypatch)
    JLink(monkeypatch, after=lambda _n, _s, _b, text: text.replace("V10.16", version))
    out = _flash(tmp_path, monkeypatch)
    assert out[0] == 0, out
    assert _codes(out) == (["flash.jlink-ignores-failed-halt"] if warned else [])
    if warned:
        said = _issue(out, "flash.jlink-ignores-failed-halt")
        assert said.severity == "warning" and f"J-Link {version} goes on" in said.message
