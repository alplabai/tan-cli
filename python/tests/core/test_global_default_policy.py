# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1645: a relocating `tan bootstrap` must never silently replace a
`~/.alp/sdk-default` that names a different SDK."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tan.commands import bootstrap_global_default
from tan.commands.bootstrap_global_default import (
    GlobalDefaultPlan,
    backup_pointer,
    plan_global_default,
    read_pointer,
)
from tan.core.global_default_policy import (
    GlobalDefaultAction,
    PointerSnapshot,
    decide_global_default,
    pointer_sdk_path,
)

OLD = "/work/proj/alp-sdk"
NEW = "/work/proj/alp-workspace/alp-sdk"
OTHER = "/opt/other/alp-sdk"


def _pointer(sdk_path: str) -> bytes:
    return json.dumps({"sdkPath": sdk_path, "updatedAt": "2026-01-01T00:00:00Z"}).encode()


def _snap(sdk_path: str) -> PointerSnapshot:
    return PointerSnapshot(raw=_pointer(sdk_path))


def _decide(snap, *, installing, live=True):
    return decide_global_default(snap, OLD, NEW, installing=installing, target_is_sdk=live)


@pytest.mark.parametrize("installing", [True, False])
def test_no_pointer_or_one_naming_the_moved_checkout_is_written(installing):
    assert _decide(PointerSnapshot(), installing=installing) is GlobalDefaultAction.WRITE
    for named in (OLD, NEW, OLD + "/"):
        assert _decide(_snap(named), installing=installing) is GlobalDefaultAction.WRITE


def test_a_live_different_default_is_replaced_only_by_an_installing_run():
    assert _decide(_snap(OTHER), installing=True) is GlobalDefaultAction.REPLACE
    assert _decide(_snap(OTHER), installing=False) is GlobalDefaultAction.KEEP


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"sdkPath": ""}', b"\xff\xfe"])
def test_an_unparseable_pointer_is_replaced_even_under_no_west(raw):
    assert pointer_sdk_path(raw) is None
    assert _decide(PointerSnapshot(raw=raw), installing=False) is GlobalDefaultAction.REPLACE


def test_a_pointer_naming_no_sdk_is_replaced_even_under_no_west():
    assert _decide(_snap(OTHER), installing=False, live=False) is GlobalDefaultAction.REPLACE


@pytest.mark.parametrize("installing", [True, False])
def test_an_unreadable_pointer_is_kept(installing):
    snap = PointerSnapshot(error="Permission denied")
    assert not snap.absent
    assert _decide(snap, installing=installing) is GlobalDefaultAction.KEEP


def test_read_pointer_tells_absent_from_unreadable(tmp_path):
    assert read_pointer(tmp_path).absent
    (tmp_path / "sdk-default").mkdir()
    snap = read_pointer(tmp_path)
    assert snap.raw is None and snap.error == "not a regular file"


@pytest.mark.skipif(os.name != "posix", reason="symlinks need privileges on Windows")
def test_read_pointer_reports_a_dangling_symlink(tmp_path):
    (tmp_path / "sdk-default").symlink_to(tmp_path / "gone")
    snap = read_pointer(tmp_path)
    assert snap.raw is None and "dangling symlink" in snap.error


def _plan(tmp_path: Path, previous: PointerSnapshot, *, installing: bool, dry_run=False,
          live=True, write=None):
    home_alp = tmp_path / ".alp"
    home_alp.mkdir(exist_ok=True)
    calls: list[str] = []

    def write_pointer():
        calls.append("write")
        if write is not None:
            write()

    plan = plan_global_default(
        previous, OLD, NEW, installing=installing, dry_run=dry_run, home_alp=home_alp,
        native=str, is_sdk=lambda _p: live, write_pointer=write_pointer,
    )
    return home_alp, plan, calls


def _backups(home_alp: Path) -> list[Path]:
    return sorted(home_alp.glob("sdk-default.*.bak"))


def test_replace_backs_up_the_old_bytes_then_writes_and_names_the_backup(tmp_path):
    previous = _snap(OTHER)
    home_alp, plan, calls = _plan(tmp_path, previous, installing=True)
    assert plan.write and plan.written and calls == ["write"]
    code, message = plan.warning
    assert code == "global-default-replaced"
    [backup] = _backups(home_alp)
    assert backup.read_bytes() == previous.raw
    assert OTHER in message and NEW in message and str(backup) in message


def test_backups_are_never_overwritten(tmp_path):
    home_alp = tmp_path / ".alp"
    home_alp.mkdir()
    first = backup_pointer(home_alp, _pointer("/a"))
    second = backup_pointer(home_alp, _pointer("/b"))
    assert first != second
    assert first.read_bytes() == _pointer("/a") and second.read_bytes() == _pointer("/b")
    # The same bytes again reuse the existing backup rather than adding one.
    assert backup_pointer(home_alp, _pointer("/a")) == first
    assert len(_backups(home_alp)) == 2


def test_dry_run_replace_writes_nothing(tmp_path):
    home_alp, plan, calls = _plan(tmp_path, _snap(OTHER), installing=True, dry_run=True)
    assert plan.write and not plan.written and calls == []
    assert plan.warning[0] == "global-default-replaced"
    assert plan.warning[1].startswith("would ")
    assert _backups(home_alp) == []


@pytest.mark.parametrize("dry_run,verb", [(False, "left "), (True, "would leave ")])
def test_no_west_keeps_a_live_different_default_and_says_so(tmp_path, dry_run, verb):
    home_alp, plan, calls = _plan(tmp_path, _snap(OTHER), installing=False, dry_run=dry_run)
    assert not plan.write and calls == []
    code, message = plan.warning
    assert code == "global-default-kept" and message.startswith(verb)
    assert OTHER in message and NEW in message and "--no-west" in message
    assert _backups(home_alp) == []


def test_a_failed_backup_keeps_the_old_default(tmp_path, monkeypatch):
    def refuse(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(bootstrap_global_default, "atomic_write_bytes", refuse)
    _, plan, calls = _plan(tmp_path, _snap(OTHER), installing=True)
    assert not plan.write and calls == []
    code, message = plan.warning
    assert code == "global-default-kept"
    assert "disk full" in message and OTHER in message
    assert "writable" in message and "--no-west" not in message


def test_a_failed_pointer_write_says_kept_not_changed(tmp_path):
    def fail():
        raise OSError("read-only file system")

    _, plan, calls = _plan(tmp_path, _snap(OTHER), installing=True, write=fail)
    assert calls == ["write"] and not plan.write and not plan.written
    code, message = plan.warning
    assert code == "global-default-kept" and "read-only file system" in message
    assert "writable" in message and "--no-west" not in message
    assert "changed" not in message


def test_an_unreadable_pointer_is_never_written(tmp_path):
    home_alp, plan, calls = _plan(tmp_path, PointerSnapshot(error="Permission denied"),
                                  installing=True)
    assert calls == [] and not plan.write
    assert plan.warning[0] == "global-default-kept" and "Permission denied" in plan.warning[1]
    assert "permissions" in plan.warning[1] and "--no-west" not in plan.warning[1]
    assert _backups(home_alp) == []


def test_following_the_moved_checkout_warns_nothing(tmp_path):
    home_alp, plan, calls = _plan(tmp_path, _snap(OLD), installing=True)
    assert plan == GlobalDefaultPlan(True, None, written=True) and calls == ["write"]
    assert _backups(home_alp) == []
