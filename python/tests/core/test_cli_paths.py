# SPDX-License-Identifier: Apache-2.0
from pathlib import Path

from tan.core.cli_paths import AnchoredSdkRoot, anchor_cli_path, anchor_sdk_root
from tan.core.plan_exec import normalize_path


def test_a_relative_cli_path_anchors_on_the_cwd(tmp_path):
    assert anchor_cli_path("alp-sdk", tmp_path) == tmp_path / "alp-sdk"


def test_dot_segments_collapse(tmp_path):
    cwd = tmp_path / "ws" / "proj"
    assert anchor_cli_path("../alp-sdk/./x/..", cwd) == tmp_path / "ws" / "alp-sdk"


def test_an_absolute_cli_path_is_kept(tmp_path):
    other = tmp_path / "elsewhere" / "sdk"
    assert anchor_cli_path(str(other), tmp_path / "cwd") == other


def test_an_sdk_root_flag_anchors_on_the_cwd_not_the_project(tmp_path):
    """tan-cli#1660: `--sdk-root alp-sdk --project alp-sdk/examples/x` must
    name `<cwd>/alp-sdk`, not `<cwd>/alp-sdk/examples/x/alp-sdk`."""
    project = tmp_path / "alp-sdk" / "examples" / "x"
    got = anchor_sdk_root("alp-sdk", "sdkRootFlag", cwd=tmp_path, workspace_root=project)
    expected = str(tmp_path / "alp-sdk")
    assert got == AnchoredSdkRoot(engine=expected, stamp=expected)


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
