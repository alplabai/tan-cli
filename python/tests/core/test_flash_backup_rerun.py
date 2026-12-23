# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: what the store keeps for the run after an interrupted flash."""
from __future__ import annotations

import dataclasses
import json
import os
import shutil

import pytest

from tan.core import flash_backup as fb
from tan.core.flow_d_report import SECTOR_BYTES as S
from tan.core.sector_pad import build_sector_image
from tests.core.test_flash_backup import BASE, IMAGES, OLD, TAIL, _ended, _save


@pytest.fixture
def store(tmp_path):
    return tmp_path / "flash-backups"


def test_a_record_reads_back_what_the_next_run_needs(store):
    filled = {BASE: b"\x44" * S, BASE + S: TAIL}
    saved = _save(store, wrapper=True, filled=filled)
    assert fb.load_record(saved.path) == saved and saved.wrapper is True
    # The old data is what the board had; the planned data has what was put back.
    written = build_sector_image(*IMAGES[0], filled).data
    assert saved.sectors[0] == fb.SavedSector(BASE, OLD, fb._sha256(written[:S]))
    left = ((BASE, b"\x99" * 0x10), (BASE + S + 0x40, b"\1\2\3"))
    changed = fb.set_changed(saved, left)
    assert fb.load_record(saved.path) == changed and changed.changed == left


def test_changed_data_without_its_bytes_says_nothing(store):
    """An earlier build of tan saved only the size: then nothing shows whose data is there."""
    saved = fb.set_changed(_save(store), [(BASE, b"\x99" * 0x10)])
    path = saved.path / fb.MANIFEST
    raw = json.loads(path.read_text(encoding="ascii"))
    del raw["changed"][0]["data"]
    raw[fb._CHECKSUM] = fb._manifest_sha256(raw)
    path.write_text(json.dumps(raw), encoding="ascii")
    assert fb.load_record(saved.path) == dataclasses.replace(saved, changed=())


def test_a_record_without_the_new_fields_is_good(store):
    """An earlier build of tan wrote it."""
    saved = _save(store, wrapper=True)
    path = saved.path / fb.MANIFEST
    raw = json.loads(path.read_text(encoding="ascii"))
    del raw["wrapper"], raw["changed"], raw["sectors"][0]["state"], raw["sectors"][1]["state"]
    raw[fb._CHECKSUM] = fb._manifest_sha256(raw)
    path.write_text(json.dumps(raw), encoding="ascii")
    assert fb.load_record(saved.path) == dataclasses.replace(saved, wrapper=None)


@pytest.mark.parametrize("second, state", [(fb.DONE, fb.DONE), (fb.KEPT, fb.KEPT)])
def test_a_record_closes_with_its_last_sector(store, second, state):
    record = fb.settle_sectors(_ended(store), {BASE: fb.DONE, 0x1234: fb.DONE})
    assert record.state == fb.OPEN and [s.state for s in record.sectors] == [fb.DONE, fb.OPEN]
    # A sector that is closed stays as it is.
    record = fb.settle_sectors(record, {BASE: fb.KEPT, BASE + S: second})
    assert fb.load_record(record.path) == record and record.state == state
    assert [s.state for s in record.sectors] == [fb.DONE, second]


def test_no_record_closes_while_jlink_may_still_run(store):
    record = fb.settle_sectors(_save(store), {BASE: fb.DONE, BASE + S: fb.DONE})
    assert record.state == fb.OPEN
    assert fb.settle_sectors(fb.set_jlink_may_run(record, False), {}).state == fb.DONE


def test_a_record_with_kept_data_is_never_deleted(store, monkeypatch):
    kept = fb.settle_sectors(_ended(store), {BASE: fb.KEPT, BASE + S: fb.DONE})
    monkeypatch.setattr(fb, "KEEP_DONE", 0)
    fb.prune_done(store)
    assert fb.read_store(store) == ([kept], [])


def test_only_a_complete_record_with_a_temporary_name_is_found(store):
    saved = _save(store)
    os.rename(saved.path, store / ".tmp-a")
    shutil.copytree(store / ".tmp-a", store / ".tmp-b")
    (store / ".tmp-b" / fb.MANIFEST).unlink()
    (store / ".tmp-c").write_text("", encoding="ascii")
    (found,) = fb.unfinished(store)
    assert found.path.name == ".tmp-a" and found.jlink_may_run
    record = fb.adopt(found)
    assert record.path.name.startswith(saved.created + "-core-m55-")
    assert fb.read_store(store) == ([record], []) and fb.unfinished(store) == []
    assert (store / ".tmp-b").is_dir()  # left as it is
    assert fb.unfinished(store / "missing") == []


def test_a_record_with_a_strange_time_gets_no_name(store):
    saved = _save(store)
    with pytest.raises(fb.StoreError, match="no valid time"):
        fb.adopt(dataclasses.replace(saved, created="../x"))
    with pytest.raises(fb.StoreError, match="cannot rename"):
        fb.adopt(dataclasses.replace(saved, path=store / ".tmp-gone"))
