# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1731: which programs of an interrupted flash a later good one did not write again."""
from __future__ import annotations

from pathlib import Path

import pytest

from tan.core.flash_backup import Record
from tan.core.flash_rerun import not_written
from tan.core.sector_pad import Region

HE, HP, END = 0x80010000, 0x80200000, 0x80580000


def _app(at=HE, size=0x8000, name="app"):
    return Region(name, at, size)


def _list(size=0xA50):
    return Region("atoc", END - size, size)


def _left(old, new):
    record = Record(
        path=Path("r"), entry="e", created="r", state="open", jlink_may_run=False, chip_id=None,
        probe_serial=None, usb_path=None, images=tuple(old), sectors=())
    return [i.address for i in not_written(record, new)]


@pytest.mark.parametrize("old,new,left", [
    ([_app(), _list()], [_app(), _list()], []),
    # a new build: shorter or longer, and a list of another size
    ([_app(), _list()], [_app(size=0x10), _list(0x100)], []),
    ([_app(), _list(0x100)], [_app(size=0x9000), _list()], []),
    # one core, and then both
    ([_app(), _list()], [_app(name="app"), _app(HP, name="app:m55_hp"), _list(0xB00)], []),
    ([_app(HP), _list()], [_app(), _app(HP, name="app:m55_hp"), _list(0xB00)], []),
    # both cores, and then one
    ([_app(), _app(HP, name="app:m55_hp"), _list()], [_app(), _list()], [HP]),
    # only the end of the old program was overwritten
    ([_app(), _list()], [_app(HE + 0x4000), _list()], [HE]),
    ([_app(), _list()], [_list()], [HE]),
    ([_app()], [_app(HE - 0x100, 0x8100)], []),
    ([_app()], [_app(HE - 0x100, 0x80FF)], [HE]),
])
def test_what_is_left(old, new, left):
    assert _left(old, new) == left


@pytest.mark.parametrize("old,new,left", [
    ([(HE, 0x8000)], [_app(size=0x8000)], []),
    ([(HE, 0x8000)], [_app(size=0x7FFF), _list()], [HE]),  # it can hold more than that program
    ([(HE, 0x8000)], [Region("raw", HE, 0x4000), Region("raw", HE + 0x4000, 0x4000)], []),
    ([(HE, 0x8000)], [Region("raw", HE, 0x4000), Region("raw", HE + 0x5000, 0x4000)], [HE]),
])
def test_a_raw_write_must_be_covered(old, new, left):
    assert _left([Region("raw", at, size) for at, size in old], new) == left


def test_a_shorter_raw_write_does_not_replace_a_program_or_a_list():
    new = [Region("raw", HE, 0x4000), Region("raw", END - 0x100, 0x100)]
    assert _left([_app(), _list()], new) == [HE, END - 0xA50]
