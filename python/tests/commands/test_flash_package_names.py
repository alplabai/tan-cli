# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the text about the boot list names what a supplied package really has in it."""
from __future__ import annotations

import pytest

from tan.commands import flash_package_names, flash_raw
from tests.commands.test_flash_sector_guard import JLink, _codes, _flash, _message
from tests.core.atoc_bytes import ALP_HE, DEVICE, REGION, package

PACKAGE = package(DEVICE, ALP_HE)[0]
AT = REGION.end - len(PACKAGE)


def _args(*more, address=AT):
    return ('{jlink_flash_device: PART_PROFILE, slot0_load_address: "0x80010000", atoc: pkg.bin, '
            + f'atoc_address: "0x{address:08X}", confirm: true' + "".join(f", {m}" for m in more)
            + "}")


def _run(tmp_path, monkeypatch, *more, atoc=PACKAGE, dry_run=True, **kw):
    JLink(monkeypatch)
    monkeypatch.setattr(
        flash_raw, "_mram_window", lambda _ctx: (REGION.mram_start, REGION.end - REGION.mram_start))
    return _flash(tmp_path, monkeypatch, app=b"\xa5" * 64, atoc=atoc, dry_run=dry_run,
                  flash_args=_args(*more, **kw))


@pytest.mark.parametrize("dry_run", [True, False])  # the preview, and the refusal
def test_the_names_come_from_the_supplied_package(tmp_path, monkeypatch, dry_run):
    out = _run(tmp_path, monkeypatch, dry_run=dry_run)
    assert (out[0] == 0) == dry_run
    assert "This ATOC names: DEVICE, ALP-HE." in _message(out)
    assert "m55_hp." not in _message(out) and "NO DEVICE entry" not in _message(out)


def test_a_resident_entry_is_compared_with_the_real_names(tmp_path, monkeypatch):
    out = _run(tmp_path, monkeypatch, "resident_atoc_entries: [DEVICE, ALP-HE, m55_hp]")
    assert "NOT be rewritten (delisted): m55_hp." in _message(out)


def test_a_supplied_package_without_a_device_entry_says_so(tmp_path, monkeypatch):
    alone = package(ALP_HE)[0]
    out = _run(tmp_path, monkeypatch, atoc=alone, address=REGION.end - len(alone))
    assert "It carries NO DEVICE entry, so" in _message(out)
    assert "--no-device-config" not in _message(out)


@pytest.mark.parametrize("atoc", [PACKAGE[:-1], b"\x5a" * 64])
def test_no_name_is_claimed_for_a_package_that_cannot_be_read(tmp_path, monkeypatch, atoc):
    out = _run(tmp_path, monkeypatch, "resident_atoc_entries: [HP-OWNER]", atoc=atoc)
    said = _message(out)
    assert out[0] == 0 and "tan could not read which programs the supplied ATOC names" in said
    assert "Every resident entry (HP-OWNER)" in said
    assert "This ATOC names" not in said and "DEVICE" not in said


def test_a_resident_program_that_only_the_slice_id_covers_is_protected(tmp_path, monkeypatch):
    """`m55_hp` is the id of the slice, but the package does not name it."""
    out = _run(tmp_path, monkeypatch, "resident_atoc_entries: [m55_hp@0x80012000+0x40]")
    assert out[0] == 1 and _codes(out) == ["flash.write-sector-overlap"]


def test_a_package_that_tan_signs_has_the_names_that_tan_gives():
    names = flash_package_names.names
    assert names({}, {}, "m55_he", ("m55_hp",), True) == ("DEVICE", "m55_he", "m55_hp")
    signed = {"atoc": {"entries": [{"name": "DEVICE"}, {"name": "x"}]}}
    assert names({"atoc": "scratch.bin"}, signed, "m55_he", (), True) == ("DEVICE", "x")
    unlisted = {"atoc": {"entries": []}}  # signed by tan, but the map file lists nothing
    assert names({"atoc": "scratch.bin"}, unlisted, "m55_he", (), False) == ("m55_he",)
    assert names({"atoc_map": "map.txt"}, {}, "m55_he", (), True) is None
