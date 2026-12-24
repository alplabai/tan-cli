# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: the store for old flash sectors, and the lock per probe."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tan.core import flash_backup as fb
from tan.core.flow_d_report import SECTOR_BYTES as S
from tan.core.flow_d_report import SectorOverlapError
from tan.core.sector_pad import Region, SectorPadError, build_sector_image

BASE = 0x80000000
OLD = bytes(i % 251 for i in range(S))
TAIL = bytes(reversed(OLD))
REGION = Region("app", BASE + 0x10, S)
IMAGES = [(REGION, b"\x22" * S)]
EDGES = {BASE: OLD, BASE + S: TAIL}
T0 = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")


@pytest.fixture
def store(tmp_path):
    return tmp_path / "state" / "tan" / "flash-backups"


def _save(store, entry="core-m55", number=0, **kw):
    return fb.save_record(store, entry, IMAGES, EDGES, now=T0 + timedelta(seconds=number), **kw)


def _ended(store, number=0):
    """A record whose J-Link process has ended, so it can be closed."""
    return fb.set_jlink_may_run(_save(store, number=number), False)


def _link(target, link):
    """A link to a folder. Windows allows a junction without extra rights."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _names(store):
    return sorted(os.listdir(store)) if store.exists() else []


# ── save and read back ──────────────────────────────────────────────────────


def test_a_record_reads_back_as_it_was_saved(store):
    saved = _save(store, chip_id="0x0BE12477", probe_serial="1", usb_path="3-4.2")
    assert fb.read_store(store) == ([saved], [])
    assert saved.path.parent == store
    assert re.fullmatch(r"20260102T030405\.000006Z-core-m55-[0-9a-f]{8}", saved.path.name)
    assert (saved.state, saved.jlink_may_run) == (fb.OPEN, True)
    assert (saved.chip_id, saved.probe_serial, saved.usb_path) == ("0x0BE12477", "1", "3-4.2")
    assert _names(saved.path) == ["80000000.bin", "80004000.bin", "manifest.json"]
    assert (saved.path / "80004000.bin").read_bytes() == TAIL
    written = build_sector_image(*IMAGES[0], EDGES).data
    assert saved.images == (REGION,)
    assert saved.sectors == (
        fb.SavedSector(BASE, OLD, fb._sha256(written[:S])),
        fb.SavedSector(BASE + S, TAIL, fb._sha256(written[S:])),
    )


LISTED = {BASE + 9 * S: TAIL, BASE + S: OLD}


def test_the_old_boot_list_has_a_field_and_files_of_its_own(store):
    """`BASE + S` is also a sector with old data, here with other bytes: an older record can put data
    back there. The list keeps what the board had."""
    saved = _save(store, boot_list=LISTED)
    assert saved.boot_list == ((BASE + S, fb._sha256(OLD)), (BASE + 9 * S, fb._sha256(TAIL)))
    assert _names(saved.path) == [
        "80000000.bin", "80004000.bin", "atoc-80004000.bin", "atoc-80024000.bin", "manifest.json"]
    assert (saved.path / "atoc-80004000.bin").read_bytes() == OLD
    assert (saved.path / "80004000.bin").read_bytes() == TAIL
    assert fb.read_store(store) == ([saved], [])
    assert [s.address for s in saved.sectors] == [BASE, BASE + S]  # what tan offers and writes back
    changed = fb.set_session(fb.set_jlink_may_run(saved, False), "folder")
    assert changed.boot_list == saved.boot_list and fb.read_store(store) == ([changed], [])


def test_a_record_of_an_older_tan_has_no_list_and_an_older_tan_ignores_the_field(store):
    """Its reader takes the keys that it knows from the manifest and never lists the folder."""
    plain, listed = _save(store), _save(store, number=1, boot_list=LISTED)
    keys = [set(json.loads((r.path / fb.MANIFEST).read_text())) for r in (plain, listed)]
    assert keys[1] - keys[0] == {"bootList"} and plain.boot_list == ()
    raw = json.loads((listed.path / fb.MANIFEST).read_text())
    assert raw["formatVersion"] == 1 and len(raw["sectors"]) == 2


@pytest.mark.parametrize("damage", [
    lambda p: p.unlink(), lambda p: p.write_bytes(b""), lambda p: p.write_bytes(OLD[1:] + b"x")])
def test_a_damaged_list_file_does_not_damage_the_record(store, damage):
    """Nothing needs it for a later flash, and a damaged record would stop that one."""
    saved = _save(store, boot_list=LISTED)
    damage(saved.path / "atoc-80004000.bin")
    assert fb.read_store(store) == ([saved], [])


def test_a_write_without_edge_sectors_has_a_record_with_the_jlink_mark(store):
    record = fb.save_record(store, "app", [(Region("app", BASE, S), b"\1" * S)], {})
    assert record.sectors == () and record.jlink_may_run is True
    assert fb.load_record(record.path) == record


def test_the_time_in_the_name_is_utc(store):
    zone = timezone(timedelta(hours=2))
    record = fb.save_record(store, "app", IMAGES, EDGES, now=T0.astimezone(zone))
    assert record.created == "20260102T030405.000006Z"
    assert record.path.name.startswith(record.created)


def test_two_records_of_one_moment_both_stay(store):
    both = sorted([_save(store), _save(store)], key=lambda r: r.path)
    assert both[0].path != both[1].path
    assert fb.read_store(store) == (both, [])


@pytest.mark.parametrize(
    "images, old, error",
    [
        (IMAGES, {BASE: OLD}, SectorPadError),
        (IMAGES, {BASE: OLD, BASE + S: TAIL[:-1]}, SectorPadError),
        ([(Region("a", BASE, 1), b"1"), (Region("b", BASE + 9, 1), b"1")], EDGES,
         SectorOverlapError),
    ],
)
def test_a_write_that_cannot_be_padded_creates_nothing(store, images, old, error):
    with pytest.raises(error):
        fb.save_record(store, "app", images, old)
    assert not store.exists()


@pytest.mark.parametrize(
    "entry, part",
    [
        ("../../evil", "______evil"),
        ("..\\..\\evil", "______evil"),
        ("C:\\Windows\\x", "C__Windows_x"),
        ("/etc/passwd", "_etc_passwd"),
        ("name.", "name_"),
        ("a\0b\nc", "a_b_c"),
        ("\u00fcber", "_ber"),
        ("", "entry"),
        ("x" * 300, "x" * 40),
    ],
)
def test_an_entry_name_cannot_leave_the_store(store, entry, part):
    record = _save(store, entry)
    assert record.path.name.removeprefix("20260102T030405.000006Z-")[:-9] == part
    assert _names(store) == [record.path.name]
    assert fb.load_record(record.path).entry == entry  # the real name is kept inside


@posix_only
def test_folders_and_files_are_private(store):
    old_umask = os.umask(0)
    try:
        record = fb.mark_done(_ended(store))
        with fb.probe_lock(store, "1", None):
            pass
    finally:
        os.umask(old_umask)
    # A lock file is empty and lies in a private folder, so its own mode does not matter.
    paths = [p for p in [store, store.parent, *store.rglob("*")] if p.suffix != ".lock"]
    modes = {p: stat.S_IMODE(p.stat().st_mode) for p in paths}
    assert len(modes) == 7
    assert all(mode == (0o700 if p.is_dir() else 0o600) for p, mode in modes.items()), modes
    assert record.state == fb.DONE


@posix_only
def test_a_store_that_others_can_read_is_narrowed(store):
    store.mkdir(parents=True)
    store.chmod(0o755)
    fb.prepare_store(store, 0)
    assert stat.S_IMODE(store.stat().st_mode) == 0o700


# ── where ───────────────────────────────────────────────────────────────────


def test_the_default_store(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    end = Path("tan") / "flash-backups"
    local = "C:\\Users\\a b\\AppData\\Local"
    assert fb.default_store({"LOCALAPPDATA": local}, windows=True) == Path(local) / end
    assert fb.default_store({"XDG_STATE_HOME": "/s"}, windows=False) == Path("/s") / end
    for value in ({}, {"LOCALAPPDATA": "", "XDG_STATE_HOME": ""},
                  {"LOCALAPPDATA": "rel", "XDG_STATE_HOME": "rel"}):
        assert fb.default_store(value, windows=True) == tmp_path / "AppData" / "Local" / end
        assert fb.default_store(value, windows=False) == tmp_path / ".local" / "state" / end


def _folder_link(link, target):
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":  # a junction needs no special right
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("part", ["tan", "tan/flash-backups"])
def test_a_store_behind_a_link_is_named_by_its_real_folder(tmp_path, part):
    base, real = tmp_path / "state", tmp_path / "real"
    _folder_link(base / part, real)
    end = Path("tan/flash-backups").relative_to(part)
    found = fb.default_store({"LOCALAPPDATA": str(base), "XDG_STATE_HOME": str(base)})
    assert found == Path(os.path.realpath(real)) / end


def test_a_link_in_the_folder_of_the_user_is_resolved_unless_the_variable_names_it(
        tmp_path, monkeypatch):
    windows = os.name == "nt"
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    state = tmp_path / "home" / ("AppData/Local" if windows else ".local/state")
    real = tmp_path / "real"
    _folder_link(state, real)
    end = Path("tan") / "flash-backups"
    assert fb.default_store({}) == Path(os.path.realpath(real)) / end
    given = {"LOCALAPPDATA": str(state), "XDG_STATE_HOME": str(state)}
    assert fb.default_store(given) == state / end


# ── a good write that was not compared, and an interrupted save ─────────────


def test_a_good_write_that_was_not_compared_is_in_the_record(store):
    record = _save(store)
    assert not record.write_good
    record = fb.set_write_good(record, True)
    assert record.write_good and fb.load_record(record.path) == record


def test_a_complete_record_with_a_temporary_name_gets_its_name(store):
    record = _save(store)
    tmp = store / ".tmp-0123"
    record.path.rename(tmp)
    (store / ".tmp-4567").mkdir()  # not complete: no write followed it
    (found,) = fb.unfinished(store)
    assert found.path == tmp and fb.read_store(store) == ([], [])
    adopted = fb.adopt(found)
    assert fb.read_store(store) == ([adopted], []) and adopted.sectors == record.sectors
    assert adopted.jlink_may_run and _names(store) == sorted([".tmp-4567", adopted.path.name])


def test_a_store_that_is_not_there_has_no_unfinished_records(store):
    assert fb.unfinished(store) == []


def test_no_home_folder_is_a_clear_error(monkeypatch):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    with pytest.raises(fb.StoreError, match="no folder for the flash backups"):
        fb.default_store({})


# ── the disk is full, or read-only ──────────────────────────────────────────


def _free(monkeypatch, free):
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(0, 0, free))


@pytest.mark.parametrize("listed", [{}, LISTED])
def test_not_enough_disk_space_is_refused_before_anything_is_saved(store, monkeypatch, listed):
    needed = (2 + len(listed)) * S + (1 << 20)
    _free(monkeypatch, needed - 1)
    with pytest.raises(fb.StoreError, match=f"{needed} bytes are needed, {needed - 1} are free"):
        _save(store, boot_list=listed)
    assert _names(store) == []
    _free(monkeypatch, needed)
    assert _save(store, boot_list=listed).state == fb.OPEN


def test_no_right_to_write_is_a_clear_error(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(fb.StoreError, match="cannot write to the flash backup folder"):
        fb.prepare_store(tmp_path / "file" / "store", 0)


def test_a_missing_drive_or_root_ends_with_an_error(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "exists", lambda self: False)
    monkeypatch.setattr(os, "mkdir", _raise(PermissionError(errno.EACCES, "no")))
    with pytest.raises(fb.StoreError):
        fb.prepare_store(tmp_path, 0)


def _raise(err):
    def fail(*a, **kw):
        raise err

    return fail


def test_a_disk_that_gets_full_while_saving_leaves_nothing(store, monkeypatch):
    real, calls = os.fsync, []

    def fsync(fd):
        calls.append(fd)
        if len(calls) > 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        real(fd)

    fb.prepare_store(store, 0)
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(fb.StoreError, match="No space left"):
        _save(store)
    assert _names(store) == []


# ── a crash ─────────────────────────────────────────────────────────────────


class Crash(BaseException):
    """The process ends here: not an `Exception`, so no error handling runs for it."""


def _crash_at(monkeypatch, step):
    """End the process at the `step`-th file system call. Later calls do nothing either, so a
    `finally` cannot tidy up. Returns the calls that were made."""
    made: list[str] = []

    def wrap(name):
        real = getattr(os, name)

        def call(*a, **kw):
            if len(made) >= step:
                raise Crash
            made.append(name)
            return real(*a, **kw)

        monkeypatch.setattr(os, name, call)

    for name in ("mkdir", "open", "fsync", "rename", "replace", "unlink", "rmdir"):
        wrap(name)
    return made


def _every_crash(monkeypatch, act, check):
    for step in range(200):
        with monkeypatch.context() as patch:
            _crash_at(patch, step)
            try:
                act(step)
                finished = True
            except Crash:
                finished = False
        check(step, finished)
        if finished:
            return step
    raise AssertionError("the action never finished")


def test_a_crash_while_saving_leaves_no_record_or_a_complete_open_one(tmp_path, monkeypatch):
    seen = set()

    def check(step, finished):
        records, damaged = fb.read_store(tmp_path / str(step))
        assert damaged == []
        assert [(r.state, [s.old for s in r.sectors]) for r in records] in (
            [], [(fb.OPEN, [OLD, TAIL])],
        )
        assert records or not finished
        seen.add(len(records))

    steps = _every_crash(monkeypatch, lambda step: _save(tmp_path / str(step)), check)
    assert steps >= 9 and seen == {0, 1}


def test_a_crash_while_a_state_changes_leaves_the_old_or_the_new_state(tmp_path, monkeypatch):
    records = [_ended(tmp_path / str(step)) for step in range(20)]

    def check(step, finished):
        found = fb.load_record(records[step].path)
        assert found.state in ((fb.DONE,) if finished else (fb.OPEN, fb.DONE))
        assert [s.old for s in found.sectors] == [OLD, TAIL]

    assert _every_crash(monkeypatch, lambda step: fb.mark_done(records[step]), check) >= 2


def test_a_crash_while_old_records_are_deleted_leaves_no_damaged_one(tmp_path, monkeypatch):
    stores = [tmp_path / str(step) for step in range(20)]
    newest = []
    monkeypatch.setattr(fb, "KEEP_DONE", 1)
    for store in stores:
        with monkeypatch.context() as patch:
            patch.setattr(fb, "prune_done", lambda *a, **kw: None)
            newest.append([fb.mark_done(_ended(store, n)) for n in range(3)])

    def check(step, finished):
        records, damaged = fb.read_store(stores[step])
        oldest, _middle, last = newest[step]
        assert damaged == [] and records[0] == oldest and records[-1] == last
        fb.prune_done(stores[step])
        # The next run finishes the job.
        assert _names(stores[step]) == [oldest.path.name, last.path.name]

    assert _every_crash(monkeypatch, lambda step: fb.prune_done(stores[step]), check) >= 3


def test_every_file_is_flushed_before_the_rename(store, monkeypatch):
    fb.prepare_store(store, 0)
    made = _crash_at(monkeypatch, 10_000)
    _save(store)
    rename = made.index("rename")
    folders = 0 if os.name == "nt" else 1
    # The write probe, two sectors and the manifest; then the folder itself, before and after.
    assert made[:rename].count("fsync") == 4 + folders
    assert made[rename:].count("fsync") == folders


# ── damaged records ─────────────────────────────────────────────────────────


def _edit(change, seal=True):
    """Change the manifest. With `seal`, its own checksum is right again, so that the other
    checks are reached."""

    def apply(path):
        raw = json.loads((path / fb.MANIFEST).read_text())
        change(raw)
        if seal:
            raw.pop("manifestSha256", None)
            text = json.dumps(raw, sort_keys=True, separators=(",", ":"))
            raw["manifestSha256"] = hashlib.sha256(text.encode()).hexdigest()
        (path / fb.MANIFEST).write_text(json.dumps(raw))

    return apply


def _set(*keys, value, seal=True):
    def change(raw):
        for key in keys[:-1]:
            raw = raw[key]
        raw[keys[-1]] = value

    return _edit(change, seal)


def _manifest_link(path):
    """The manifest is a link to something outside the store. The target of a junction must be a
    folder."""
    outside = path.parents[2] / "outside"
    if os.name == "nt":
        outside.mkdir()
        (path / fb.MANIFEST).unlink()
        _link(outside, path / fb.MANIFEST)
    else:
        os.rename(path / fb.MANIFEST, outside)
        os.symlink(outside, path / fb.MANIFEST)


DAMAGE = {
    "manifest is a link": (_manifest_link, "manifest.json is a link"),
    "other image size": (
        _set("images", 0, "size", value=S + 1, seal=False), "checksum of the manifest",
    ),
    "mark cleared by hand": (
        _set("jlinkMayRun", value=False, seal=False), "checksum of the manifest",
    ),
    "no manifest checksum": (
        _edit(lambda raw: raw.pop("manifestSha256"), seal=False), "has no 'manifestSha256'",
    ),
    "old byte changed": (lambda p: (p / "80000000.bin").write_bytes(b"\xff" + OLD[1:]), "checksum"),
    "short sector file": (lambda p: (p / "80000000.bin").write_bytes(OLD[:-1]), "checksum"),
    "long sector file": (lambda p: (p / "80000000.bin").write_bytes(OLD + b"\0"), "checksum"),
    "missing sector file": (lambda p: (p / "80004000.bin").unlink(), "cannot read"),
    "missing manifest": (lambda p: (p / fb.MANIFEST).unlink(), "cannot read"),
    "cut manifest": (lambda p: (p / fb.MANIFEST).write_bytes(b'{"formatVersion": 1'), "not valid"),
    "empty manifest": (lambda p: (p / fb.MANIFEST).write_bytes(b""), "not valid"),
    "not text": (lambda p: (p / fb.MANIFEST).write_bytes(b"\xff\xfe\xfd"), "not valid"),
    "deep nesting": (lambda p: (p / fb.MANIFEST).write_bytes(b"[" * 200_000), "not valid"),
    "a list": (lambda p: (p / fb.MANIFEST).write_bytes(b"[]"), "not an object"),
    "later version": (_set("formatVersion", value=2), "unknown format version 2"),
    "version true": (_set("formatVersion", value=True), "unknown format version True"),
    "no state": (_edit(lambda raw: raw.pop("state")), "has no 'state'"),
    "unknown state": (_set("state", value="closed"), "unknown state"),
    "mark is text": (_set("jlinkMayRun", value="false"), "jlinkMayRun"),
    "other sector size": (_set("sectorBytes", value=4096), "sector size"),
    "address off a boundary": (_set("sectors", 0, "address", value="0x80000010"), "boundary"),
    "address of another sector": (_set("sectors", 0, "address", value="0x80008000"), "cannot read"),
    "address is a number": (_set("sectors", 0, "address", value=BASE), "address"),
    "address with a path": (_set("sectors", 0, "address", value="../80000000"), "address"),
    "planned checksum": (_set("sectors", 0, "plannedSha256", value="x"), "plannedSha256"),
    "sector not listed": (_edit(lambda raw: raw["sectors"].pop()), "do not belong"),
    "image moved": (_set("images", 0, "address", value="0x80000000"), "do not belong"),
    "empty image": (_set("images", 0, "size", value=0), "empty"),
    "sectors is null": (_set("sectors", value=None), "sectors"),
    "list is text": (_set("bootList", value="x"), "bootList"),
    "list without a checksum": (_set("bootList", value=[{"address": "0x80000000"}]), "sha256"),
    "image is null": (_set("images", 0, value=None), "not valid"),
}


@pytest.mark.parametrize("damage, reason", DAMAGE.values(), ids=DAMAGE.keys())
def test_a_damaged_record_is_reported_not_used_and_not_deleted(store, monkeypatch, damage, reason):
    record, good = _save(store), _save(store, number=1)
    damage(record.path)
    before = _names(record.path)
    records, damaged = fb.read_store(store)
    assert records == [good]
    assert [d.path for d in damaged] == [record.path] and reason in damaged[0].reason
    with pytest.raises(fb.StoreError, match="is damaged"):
        fb.mark_done(record)
    monkeypatch.setattr(fb, "KEEP_DONE", 0)
    fb.prune_done(store)
    assert _names(record.path) == before


def test_an_unfinished_state_change_does_not_damage_a_record(store):
    record = _save(store)
    (record.path / "abc.tan-tmp").write_bytes(b"{")
    assert fb.read_store(store) == ([record], [])


def test_other_things_in_the_store(store):
    assert fb.read_store(store) == ([], [])
    record = _save(store)
    (store / "notes.txt").write_text("x")
    (store / ".tmp-abc").mkdir()
    (store / "folder").mkdir()
    records, damaged = fb.read_store(store)
    assert records == [record] and [d.path.name for d in damaged] == ["folder"]


def test_a_store_that_cannot_be_listed_is_an_error_not_an_empty_store(store, monkeypatch):
    _save(store)
    monkeypatch.setattr(os, "listdir", _raise(PermissionError(errno.EACCES, "no")))
    with pytest.raises(fb.StoreError, match="cannot read"):
        fb.read_store(store)


def test_a_link_to_a_record_is_not_a_record(store, tmp_path):
    record = _save(tmp_path / "elsewhere")
    fb.prepare_store(store, 0)
    _link(record.path, store / "link")
    records, damaged = fb.read_store(store)
    assert records == [] and "it is a link" in damaged[0].reason


def test_a_dangling_link_is_reported(store, tmp_path):
    fb.prepare_store(store, 0)
    (tmp_path / "gone").mkdir()
    _link(tmp_path / "gone", store / "link")
    (tmp_path / "gone").rmdir()
    records, damaged = fb.read_store(store)
    assert records == [] and [d.reason for d in damaged] == ["it is a link, not a folder"]


def test_a_record_that_another_tan_deletes_during_the_read_is_not_damaged(store, monkeypatch):
    gone, stays = _save(store), _save(store, number=1)
    real = fb.load_record

    def load(path):
        if path == gone.path:
            shutil.rmtree(path)
        return real(path)

    monkeypatch.setattr(fb, "load_record", load)
    assert fb.read_store(store) == ([stays], [])


# ── a file that Windows holds for a moment ──────────────────────────────────


def _busy(monkeypatch, owner, name, failures, windows=True):
    """The first `failures` calls find the file in use."""
    real, calls = getattr(owner, name), []

    def call(*a, **kw):
        calls.append(a)
        if len(calls) <= failures:
            raise PermissionError(errno.EACCES, "in use")
        return real(*a, **kw)

    monkeypatch.setattr(fb, "_WINDOWS", windows)
    monkeypatch.setattr(fb.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(owner, name, call)
    return calls


@pytest.mark.parametrize("failures", [1, 4])
def test_a_record_is_not_damaged_because_another_process_changes_it(store, monkeypatch, failures):
    record = _save(store)
    _busy(monkeypatch, Path, "read_bytes", failures)
    assert fb.read_store(store) == ([record], [])


def test_a_busy_sector_file_is_read_again(store, monkeypatch):
    record, real, failed = _save(store), Path.read_bytes, []

    def read_bytes(path):
        if path.suffix == ".bin" and path not in failed:
            failed.append(path)
            raise PermissionError(errno.EACCES, "in use")
        return real(path)

    monkeypatch.setattr(fb, "_WINDOWS", True)
    monkeypatch.setattr(fb.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    assert fb.load_record(record.path) == record and len(failed) == 2


def test_a_busy_file_does_not_stop_a_save_or_a_change(store, monkeypatch):
    with monkeypatch.context() as patch:
        _busy(patch, os, "rename", 4)
        record = _save(store)
    _busy(monkeypatch, fb, "atomic_write_bytes", 4)
    assert fb.set_jlink_may_run(record, False).jlink_may_run is False


@pytest.mark.parametrize("windows, tries", [(True, 5), (False, 1)])
def test_a_file_that_stays_unreadable_is_damaged(store, monkeypatch, windows, tries):
    _save(store)
    calls = _busy(monkeypatch, Path, "read_bytes", 99, windows)
    records, damaged = fb.read_store(store)
    assert records == [] and "cannot read it" in damaged[0].reason and len(calls) == tries


# ── the state, and what stays ───────────────────────────────────────────────


def test_done_is_refused_while_jlink_may_still_run(store):
    record = _save(store)
    with pytest.raises(fb.StoreError, match="J-Link may still run"):
        fb.mark_done(record)
    assert fb.load_record(record.path).state == fb.OPEN
    done = fb.mark_done(fb.set_jlink_may_run(record, False))
    assert fb.load_record(record.path) == done and done.state == fb.DONE


def test_a_change_starts_from_the_disk_not_from_an_old_object(store):
    old_object = _ended(store)
    fb.set_jlink_may_run(old_object, True)
    with pytest.raises(fb.StoreError, match="J-Link may still run"):
        fb.mark_done(old_object)


def test_a_state_that_cannot_be_written_is_an_error(store, monkeypatch):
    record = _ended(store)
    monkeypatch.setattr(fb, "atomic_write_bytes", _raise(OSError(errno.ENOSPC, "full")))
    with pytest.raises(fb.StoreError, match="cannot update"):
        fb.mark_done(record)
    assert fb.load_record(record.path).state == fb.OPEN


def test_the_last_ten_done_records_and_every_open_one_stay(store):
    still_open = [_save(store, number=n) for n in range(3)]
    done = [fb.mark_done(_ended(store, n)) for n in range(10, 23)]
    records, _ = fb.read_store(store)
    assert records == still_open + done[-10:]


def _closed(store, number, serial="1", chip="0x4C013477", usb=None, **kw):
    record = _save(store, number=number, probe_serial=serial, chip_id=chip, usb_path=usb, **kw)
    return fb.mark_done(fb.set_jlink_may_run(record, False))


def test_the_oldest_record_of_each_board_stays_for_good(store):
    """It has the data from before the first flash, and no other copy exists."""
    first = [_closed(store, 0), _closed(store, 1, serial="2"), _closed(store, 2, chip="0x6BA02477"),
             _closed(store, 3, serial=None, usb="3-4.2"), _closed(store, 4, serial=None, usb="3-4.3")]
    second = _closed(store, 5)
    others = [_closed(store, n, serial="9") for n in range(10, 22)]
    records, _ = fb.read_store(store)
    assert second not in records
    assert records == [*first, others[0], *others[-10:]]


def test_a_record_without_data_is_not_the_oldest_of_a_board(store):
    empty = fb.save_record(store, "app", [(Region("app", BASE, S), b"\1" * S)], {}, now=T0)
    fb.mark_done(fb.set_jlink_may_run(empty, False))
    done = [fb.mark_done(_ended(store, n)) for n in range(1, 14)]
    assert fb.read_store(store)[0] == [done[0], *done[-10:]]


def test_a_done_record_with_the_jlink_mark_is_never_deleted(store, monkeypatch):
    oldest = fb.mark_done(_ended(store, -1))
    marked = fb.set_jlink_may_run(fb.mark_done(_ended(store)), True)
    assert (marked.state, marked.jlink_may_run) == (fb.DONE, True)
    monkeypatch.setattr(fb, "KEEP_DONE", 0)
    fb.prune_done(store)
    assert fb.read_store(store) == ([oldest, marked], [])


def test_a_record_that_was_just_closed_stays_even_with_a_wrong_clock(store):
    done = [fb.mark_done(_ended(store, n)) for n in range(10, 20)]
    early = fb.mark_done(_ended(store, 0))
    records, _ = fb.read_store(store)
    assert records == [early, *done[1:]]


def test_a_failed_clean_up_does_not_undo_done(store, monkeypatch):
    record = _ended(store)
    monkeypatch.setattr(fb, "prune_done", _raise(fb.StoreError("no")))
    assert fb.mark_done(record).state == fb.DONE


# ── the lock ────────────────────────────────────────────────────────────────

HOLDER = """
import sys
from pathlib import Path
from tan.core.flash_backup import probe_lock
with probe_lock(Path(sys.argv[1]), "123", "3-4.2") as held:
    print(held, flush=True)
    sys.stdin.read()
"""


def test_two_processes_cannot_hold_the_lock_of_one_probe(store):
    env = {**os.environ, "PYTHONPATH": str(Path(fb.__file__).parents[2])}
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(store)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
    )
    try:
        assert holder.stdout.readline().strip() == "True"
        with fb.probe_lock(store, " 123", "3-4.2") as held:
            assert held is False
        for other in (("123", "3-4.3"), ("124", "3-4.2")):
            with fb.probe_lock(store, *other) as held:
                assert held is True
    finally:
        holder.kill()
        holder.communicate(timeout=30)
    with fb.probe_lock(store, "123", "3-4.2") as held:  # the lock died with its holder
        assert held is True


def test_an_error_of_the_caller_passes_through_and_frees_the_lock(store):
    with pytest.raises(OSError, match="mine"), fb.probe_lock(store, "1", None):
        raise OSError("mine")
    with fb.probe_lock(store, "1", None) as held:
        assert held is True
    assert fb.read_store(store) == ([], [])  # the lock folder is not a record


@pytest.mark.parametrize(
    "first, second, free",
    [
        ((None, None), ("", " "), False),  # two runs that do not name their probe
        ((None, None), ("1", None), True),
        (("000999000001", None), ("999000001", None), False),
        (("0012", "3-4"), (" 12 ", "3-4 "), False),
        (("0012", "3-4"), ("0012", "3-5"), True),
        (("1", None), (None, "1"), True),
    ],
)
def test_which_runs_share_a_lock(store, first, second, free):
    with fb.probe_lock(store, *first) as one, fb.probe_lock(store, *second) as two:
        assert (one, two) == (True, free)


def test_a_lock_that_cannot_be_opened_is_a_clear_error(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(fb.StoreError, match="cannot open the probe lock"):
        with fb.probe_lock(tmp_path / "file", "1", None):
            pass
