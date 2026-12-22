# SPDX-License-Identifier: Apache-2.0
import os
import sys
from pathlib import Path, PureWindowsPath

import pytest

from tan.core.cli_paths import AnchoredSdkRoot, anchor_cli_path, anchor_sdk_root
from tan.core.plan_exec import normalize_path


def test_a_relative_cli_path_anchors_on_the_cwd(tmp_path):
    assert anchor_cli_path("alp-sdk", tmp_path) == tmp_path / "alp-sdk"


def test_dot_dot_segments_are_kept_not_collapsed(tmp_path):
    """`is_sdk_root` validates the path as typed; on POSIX `link/..` follows
    the symlink, so a lexical collapse could build a different checkout than
    the one validated."""
    got = anchor_cli_path("link/../alp-sdk", tmp_path)
    assert got == tmp_path / "link" / ".." / "alp-sdk"
    assert got.is_absolute()


def test_an_absolute_cli_path_is_kept(tmp_path):
    other = tmp_path / "elsewhere" / "sdk"
    assert anchor_cli_path(str(other), tmp_path / "cwd") == other


@pytest.mark.skipif(sys.platform != "win32", reason="drive-relative paths exist only on Windows")
def test_a_drive_relative_path_on_another_drive_never_stays_relative(tmp_path):
    drive = PureWindowsPath(str(tmp_path)).drive.upper()
    other = "D:" if drive != "D:" else "E:"
    got = anchor_cli_path(f"{other}sdk", tmp_path)
    assert got.is_absolute(), got
    assert got == Path(os.path.abspath(f"{other}sdk"))


def test_an_sdk_root_flag_anchors_on_the_cwd_not_the_project(tmp_path):
    """tan-cli#1660: `--sdk-root alp-sdk --project alp-sdk/examples/x` must
    name `<cwd>/alp-sdk`, not `<cwd>/alp-sdk/examples/x/alp-sdk`."""
    project = tmp_path / "alp-sdk" / "examples" / "x"
    got = anchor_sdk_root("alp-sdk", "sdkRootFlag", cwd=tmp_path, workspace_root=project)
    expected = str(tmp_path / "alp-sdk")
    assert got == AnchoredSdkRoot(engine=expected, stamp=expected)


def test_the_flag_engine_root_keeps_dot_dot_but_the_stamp_collapses_it(tmp_path):
    got = anchor_sdk_root("link/../alp-sdk", "sdkRootFlag", cwd=tmp_path, workspace_root=tmp_path)
    assert got.engine == str(tmp_path / "link" / ".." / "alp-sdk")
    assert got.stamp == str(tmp_path / "alp-sdk")


def test_another_tier_keeps_its_value_and_stamps_on_the_project(tmp_path):
    project = tmp_path / "proj"
    got = anchor_sdk_root("../alp-sdk", "projectPin", cwd=tmp_path / "x", workspace_root=project)
    assert got.engine == "../alp-sdk"
    assert got.stamp == str(normalize_path(project / "../alp-sdk"))


def test_no_sdk_root_stays_none(tmp_path):
    assert anchor_sdk_root(None, "none", cwd=tmp_path, workspace_root=tmp_path) == AnchoredSdkRoot(None, None)


def test_the_stamp_matches_the_pre_fix_key_without_project(tmp_path):
    """Without `--project`, cwd == workspace root: the stamp key must not move,
    or every existing build dir would take the sdk-switch-pristine wipe."""
    old_key = str(normalize_path(tmp_path / "../alp-sdk"))
    got = anchor_sdk_root("../alp-sdk", "sdkRootFlag", cwd=tmp_path, workspace_root=tmp_path)
    assert got.stamp == old_key
    assert Path(got.engine).is_absolute()
