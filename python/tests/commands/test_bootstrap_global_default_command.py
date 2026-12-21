# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1645, end to end through `tan bootstrap`: a relocation over an
existing `~/.alp/sdk-default`."""

from __future__ import annotations

import json
import shutil

from tests.commands.test_bootstrap_command import (
    PRESENT_TOOL,
    codes,
    envelope,
    make_sdk,
    run_tan,
)


def _pointer_bytes(sdk_path) -> bytes:
    doc = {"sdkPath": str(sdk_path), "updatedAt": "2026-01-01T00:00:00Z"}
    return (json.dumps(doc) + "\n").encode()


def _project(root):
    """A checkout whose parent holds another file, so bootstrap relocates it."""
    sdk = make_sdk(root, tools=[PRESENT_TOOL])
    (sdk.parent / "unrelated.txt").write_text("x", encoding="utf-8")
    return sdk


def _no_west_run(sdk, home=None):
    env_extra = {"HOME": str(home), "USERPROFILE": str(home)} if home else None
    proc = run_tan(
        "bootstrap", "--no-west", "--no-pip", "--format", "json",
        "--sdk-root", str(sdk), cwd=sdk.parent, env_extra=env_extra,
    )
    return envelope(proc), proc


def _message(env, code):
    return next(i["message"] for i in env["issues"] if i["code"] == code)


def _backups(home_alp):
    return sorted(home_alp.glob("sdk-default.*.bak"))


def test_no_west_relocation_keeps_a_live_different_default_and_reports_it(tmp_path):
    other = make_sdk(tmp_path / "elsewhere")
    previous = _pointer_bytes(other)
    home_alp = tmp_path / "fake-home" / ".alp"
    home_alp.mkdir(parents=True)
    (home_alp / "sdk-default").write_bytes(previous)
    sdk = _project(tmp_path)

    env, proc = _no_west_run(sdk)

    assert proc.returncode == 0
    assert (home_alp / "sdk-default").read_bytes() == previous
    assert _backups(home_alp) == []
    kept = [i for i in env["issues"] if i["code"] == "bootstrap.global-default-kept"]
    assert len(kept) == 1 and kept[0]["severity"] == "warning"
    assert str(other) in kept[0]["message"] and "alp-workspace" in kept[0]["message"]
    relocated = _message(env, "bootstrap.workspace-relocated")
    assert "set it as your default SDK" not in relocated and "--no-west" in relocated
    # The project itself still resolves the moved checkout through its registry entry.
    new_sdk = sdk.parent / "alp-workspace" / sdk.name
    registry = json.loads((home_alp / "sdk-defaults.json").read_text(encoding="utf-8"))
    assert any(e["sdkPath"] == str(new_sdk).replace("\\", "/") for e in registry.values())


def test_no_west_relocation_still_writes_a_first_default(tmp_path):
    sdk = _project(tmp_path)
    env, proc = _no_west_run(sdk)

    assert proc.returncode == 0
    home_alp = tmp_path / "fake-home" / ".alp"
    pointer = json.loads((home_alp / "sdk-default").read_text(encoding="utf-8"))
    assert pointer["sdkPath"].replace("\\", "/").endswith("alp-workspace/" + sdk.name)
    assert "bootstrap.global-default-kept" not in codes(env)
    assert "bootstrap.global-default-replaced" not in codes(env)
    assert _backups(home_alp) == []


def test_two_replacing_runs_keep_both_old_values(tmp_path):
    """The first backup must survive the second replace (one `.bak` slot lost it)."""
    home = tmp_path / "shared-home"
    home_alp = home / ".alp"
    home_alp.mkdir(parents=True)
    original = _pointer_bytes(tmp_path / "long-gone" / "alp-sdk")
    (home_alp / "sdk-default").write_bytes(original)

    sdk_a = _project(tmp_path / "projA")
    env_a, proc_a = _no_west_run(sdk_a, home)
    assert proc_a.returncode == 0
    assert "bootstrap.global-default-replaced" in codes(env_a)
    pointer_after_a = (home_alp / "sdk-default").read_bytes()
    [backup_1] = _backups(home_alp)
    assert backup_1.read_bytes() == original
    assert str(backup_1) in _message(env_a, "bootstrap.global-default-replaced")

    # A's relocated checkout goes away, so the pointer now names no SDK either.
    shutil.rmtree(tmp_path / "projA" / "ws" / "alp-workspace")
    sdk_b = _project(tmp_path / "projB")
    env_b, proc_b = _no_west_run(sdk_b, home)
    assert proc_b.returncode == 0
    replaced_b = _message(env_b, "bootstrap.global-default-replaced")

    backups = _backups(home_alp)
    assert len(backups) == 2
    assert backup_1.read_bytes() == original
    [backup_2] = [b for b in backups if b != backup_1]
    assert backup_2.read_bytes() == pointer_after_a
    assert str(backup_2) in replaced_b
    pointer = json.loads((home_alp / "sdk-default").read_text(encoding="utf-8"))
    assert "projB" in pointer["sdkPath"]


def test_a_rollback_leaves_a_kept_unreadable_pointer_untouched(tmp_path):
    """A directory at `~/.alp/sdk-default` cannot be read or backed up, so it
    is kept; the rollback after a failing venv step must not touch it either."""
    home_alp = tmp_path / "fake-home" / ".alp"
    pointer_dir = home_alp / "sdk-default"
    pointer_dir.mkdir(parents=True)
    (pointer_dir / "inside.txt").write_text("keep me", encoding="utf-8")
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    workspace = tmp_path / "target-ws"
    workspace.mkdir()
    (workspace / ".venv").write_text("not a directory", encoding="utf-8")

    proc = run_tan(
        "bootstrap", "--format", "json",
        "--sdk-root", str(sdk), "--workspace", str(workspace), cwd=sdk.parent,
    )
    env = envelope(proc)

    assert proc.returncode != 0
    issue_codes = codes(env)
    assert "bootstrap.global-default-kept" in issue_codes
    assert "bootstrap.workspace-relocation-rolled-back" in issue_codes
    kept = _message(env, "bootstrap.global-default-kept")
    assert "--no-west" not in kept and "permissions" in kept
    rolled_back = _message(env, "bootstrap.workspace-relocation-rolled-back")
    assert "could not be restored" not in rolled_back
    assert "left the default SDK pointer as it was" in rolled_back
    assert "restored the previous default SDK" not in rolled_back
    assert pointer_dir.is_dir()
    assert (pointer_dir / "inside.txt").read_text(encoding="utf-8") == "keep me"
    assert _backups(home_alp) == []


def test_a_rolled_back_replace_restores_the_old_default_and_keeps_the_backup(tmp_path):
    """The installing path (no --no-west) replaces a live default after backing
    it up; a later failing step rolls the relocation back and puts it back."""
    other = make_sdk(tmp_path / "elsewhere")
    previous = _pointer_bytes(other)
    home_alp = tmp_path / "fake-home" / ".alp"
    home_alp.mkdir(parents=True)
    (home_alp / "sdk-default").write_bytes(previous)
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    workspace = tmp_path / "target-ws"
    workspace.mkdir()
    # Blocks `python -m venv`: the first fallible step after the relocation.
    (workspace / ".venv").write_text("not a directory", encoding="utf-8")

    proc = run_tan(
        "bootstrap", "--format", "json",
        "--sdk-root", str(sdk), "--workspace", str(workspace), cwd=sdk.parent,
    )
    env = envelope(proc)

    assert proc.returncode != 0
    issue_codes = codes(env)
    assert "bootstrap.global-default-replaced" in issue_codes
    assert "bootstrap.workspace-relocation-rolled-back" in issue_codes
    assert sdk.exists()
    assert (home_alp / "sdk-default").read_bytes() == previous
    [backup] = _backups(home_alp)
    assert backup.read_bytes() == previous
