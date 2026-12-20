# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1645: a relocating `tan bootstrap` must never silently replace a
`~/.alp/sdk-default` that names a different SDK."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tan.commands import bootstrap_global_default
from tan.commands.bootstrap_global_default import BACKUP_NAME, plan_global_default
from tan.core.global_default_policy import (
    GlobalDefaultAction,
    decide_global_default,
    pointer_sdk_path,
)

OLD = "/work/proj/alp-sdk"
NEW = "/work/proj/alp-workspace/alp-sdk"
OTHER = "/opt/other/alp-sdk"


def _pointer(sdk_path: str) -> bytes:
    return json.dumps({"sdkPath": sdk_path, "updatedAt": "2026-01-01T00:00:00Z"}).encode()


@pytest.mark.parametrize("installing", [True, False])
def test_no_pointer_or_one_naming_the_moved_checkout_is_written(installing):
    assert decide_global_default(None, OLD, NEW, installing=installing) is GlobalDefaultAction.WRITE
    for named in (OLD, NEW, OLD + "/"):
        action = decide_global_default(_pointer(named), OLD, NEW, installing=installing)
        assert action is GlobalDefaultAction.WRITE


def test_a_different_default_is_replaced_only_by_an_installing_run():
    other = _pointer(OTHER)
    assert decide_global_default(other, OLD, NEW, installing=True) is GlobalDefaultAction.REPLACE
    assert decide_global_default(other, OLD, NEW, installing=False) is GlobalDefaultAction.KEEP


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"sdkPath": ""}', b"\xff\xfe"])
def test_an_unreadable_pointer_counts_as_different(raw):
    assert pointer_sdk_path(raw) is None
    assert decide_global_default(raw, OLD, NEW, installing=False) is GlobalDefaultAction.KEEP


def _plan(tmp_path: Path, previous: bytes | None, *, installing: bool, dry_run: bool = False):
    home_alp = tmp_path / ".alp"
    home_alp.mkdir(exist_ok=True)
    return home_alp, plan_global_default(
        previous, OLD, NEW, installing=installing, dry_run=dry_run,
        home_alp=home_alp, native=str,
    )


def test_replace_backs_up_the_old_bytes_and_names_old_and_new(tmp_path):
    previous = _pointer(OTHER)
    home_alp, plan = _plan(tmp_path, previous, installing=True)
    assert plan.write is True
    code, message = plan.warning
    assert code == "global-default-replaced"
    assert OTHER in message and NEW in message
    assert str(home_alp / BACKUP_NAME) in message
    assert (home_alp / BACKUP_NAME).read_bytes() == previous


def test_dry_run_replace_writes_no_backup(tmp_path):
    home_alp, plan = _plan(tmp_path, _pointer(OTHER), installing=True, dry_run=True)
    assert plan.write is True
    assert plan.warning[0] == "global-default-replaced"
    assert plan.warning[1].startswith("would ")
    assert not (home_alp / BACKUP_NAME).exists()


def test_no_west_keeps_a_different_default_and_says_so(tmp_path):
    home_alp, plan = _plan(tmp_path, _pointer(OTHER), installing=False)
    assert plan.write is False
    code, message = plan.warning
    assert code == "global-default-kept"
    assert OTHER in message and NEW in message and "--no-west" in message
    assert not (home_alp / BACKUP_NAME).exists()


def test_a_failed_backup_keeps_the_old_default(tmp_path, monkeypatch):
    def refuse(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(bootstrap_global_default, "atomic_write_bytes", refuse)
    _, plan = _plan(tmp_path, _pointer(OTHER), installing=True)
    assert plan.write is False
    code, message = plan.warning
    assert code == "global-default-kept"
    assert "disk full" in message and OTHER in message


def test_following_the_moved_checkout_warns_nothing(tmp_path):
    home_alp, plan = _plan(tmp_path, _pointer(OLD), installing=True)
    assert plan == bootstrap_global_default.GlobalDefaultPlan(True, None)
    assert not (home_alp / BACKUP_NAME).exists()
