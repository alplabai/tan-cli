# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1716: `tan bootstrap --dry-run` lists the toolchain step and every
place outside the workspace that the real run changes, and writes nothing.

The list comes from the steps themselves, so these tests run the same step for
real too (with the downloads stubbed) and compare the two: the same list, and
no file written that the list does not cover."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from pathlib import Path

import pytest

from tan.commands import bootstrap_cmd, bootstrap_export, bootstrap_llvm
from tan.commands import bootstrap_sdk_registry as reg
from tan.core import toolchain_provision as tp
from tan.core.bootstrap_outside import OutsideChanges
from tests.commands.test_bootstrap_command import PRESENT_TOOL, envelope, make_sdk, run_tan
from tests.commands.test_bootstrap_toolchain_phase import (
    _linux,
    _make_sdk_with_toolchains,
    _point_home_at,
    _small_manifest,
    _store_dir,
    _workspace,
    installs,  # noqa: F401 -- autouse fixture: no test here downloads anything
)


def _files(root: Path) -> set[Path]:
    return {p for p in root.rglob("*") if p.is_file()} if root.is_dir() else set()


def _covered(path: Path, listed: list[str]) -> bool:
    return any(path == Path(p) or Path(p) in path.parents for p in listed)


@pytest.fixture
def gcc_runs(monkeypatch):
    monkeypatch.setattr(
        bootstrap_cmd, "_probe_toolchain_compiler", lambda *a, **k: "arm-zephyr-eabi-gcc 14.3.0"
    )


@pytest.fixture
def sdk_root(tmp_path, monkeypatch, gcc_runs) -> str:
    _point_home_at(monkeypatch, tmp_path)
    _linux(monkeypatch)
    return _make_sdk_with_toolchains(tmp_path, _small_manifest())


def _phase(tmp_path, sdk_root, *, dry_run):
    log = bootstrap_cmd.Log(json_mode=True)
    runner = bootstrap_cmd.Runner(json=True, dry_run=dry_run)
    bootstrap_cmd.toolchain_phase(
        _workspace(tmp_path), log, runner, sdk_root, None, is_windows=False
    )
    assert log.warnings == []
    return runner


def test_the_dry_run_and_the_real_run_name_the_same_toolchain_and_places(tmp_path, sdk_root):
    store, home = _store_dir(tmp_path), tmp_path / "home"

    dry = _phase(tmp_path, sdk_root, dry_run=True)
    assert dry.toolchain.payload() == {
        "version": "1.0.1", "path": bootstrap_cmd._native(store),
        "installed": False, "downloadBytes": 2,  # 1 + 1, the pinned rows of the manifest
    }
    assert _files(home) == set() and not store.exists()

    real = _phase(tmp_path, sdk_root, dry_run=False)
    assert real.toolchain == dry.toolchain
    assert real.outside.items == dry.outside.items != []
    written = _files(home)
    assert store / tp.STAMP_FILENAME in written
    listed = [p for p, _ in dry.outside.items if p]
    assert [p for p in written if not _covered(p, listed)] == []


def test_an_installed_toolchain_is_reported_as_installed(tmp_path, sdk_root):
    _phase(tmp_path, sdk_root, dry_run=False)
    before = {p: p.read_bytes() for p in _files(tmp_path / "home")}

    dry = _phase(tmp_path, sdk_root, dry_run=True)

    assert dry.toolchain.installed is True and dry.toolchain.download_bytes == 0
    assert dry.outside.items == [] and dry.planned == []
    assert {p: p.read_bytes() for p in _files(tmp_path / "home")} == before


def test_leftovers_are_listed_but_not_deleted(tmp_path, sdk_root, monkeypatch):
    root = _store_dir(tmp_path).parent
    leaf = _store_dir(tmp_path).name
    leftover = root / f"{leaf}{tp.TMP_SUFFIX_PREFIX}123"
    leftover.mkdir(parents=True)
    entries = tmp_path / "cmake-package-registry"  # conftest's per-test registry
    entries.mkdir()
    # The entry's file name is the md5 of its content, as CMake writes it.
    data = str(leftover / "cmake")
    entry = entries / hashlib.md5(data.encode(), usedforsecurity=False).hexdigest()
    entry.write_text(data, encoding="utf-8")

    dry = _phase(tmp_path, sdk_root, dry_run=True)
    paths = [p for p, _ in dry.outside.items]
    assert bootstrap_cmd._native(leftover) in paths
    assert reg.package_location("Zephyr-sdk") in paths
    assert leftover.is_dir() and entry.is_file()

    real = _phase(tmp_path, sdk_root, dry_run=False)
    assert real.outside.items == dry.outside.items
    assert not leftover.exists() and not entry.exists()


def test_the_cmake_registry_entries_are_listed(tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    for windows, prefix in (
        (True, "HKEY_CURRENT_USER\\Software\\Kitware\\CMake\\Packages\\"),
        (False, str(Path.home() / ".cmake" / "packages" / "x")[:-1]),
    ):
        monkeypatch.setattr(reg, "HOST_IS_WINDOWS", windows)
        runner = bootstrap_cmd.Runner(json=True, dry_run=True)
        bootstrap_export.export_phase(ws, ws.venv_bin(), bootstrap_cmd.Log(json_mode=True), runner)
        assert [p for p, _ in runner.outside.items] == [prefix + "Zephyr", prefix + "ZephyrUnittest"]


def test_an_installed_llvm_is_not_planned_again(tmp_path, sdk_root, monkeypatch):
    monkeypatch.setattr(bootstrap_llvm, "_resolve", lambda log, root: (
        bootstrap_cmd.load_toolchain_manifest(root)[0], "linux-x86_64",
        tp.ToolchainArtifact("linux-x86_64", "llvm-toolchain", "l.tar.xz", 3_000_000, "c" * 64),
    ))
    _phase(tmp_path, sdk_root, dry_run=False)
    for installed in (False, True):
        monkeypatch.setattr(bootstrap_llvm, "_llvm_installed", lambda *a, _i=installed, **k: _i)
        runner = bootstrap_cmd.Runner(json=True, dry_run=True)
        bootstrap_llvm.llvm_phase(bootstrap_cmd.Log(True), runner, sdk_root, is_windows=False)
        assert bool(runner.planned) is not installed
        assert [c for _, c in runner.outside.items] == (
            [] if installed else ["gets the Zephyr SDK LLVM toolchain (download: 3 MB)"]
        )


def test_places_inside_the_workspace_are_left_out(tmp_path):
    outside = OutsideChanges()
    outside.add(str(tmp_path / "ws" / "toolchains"), "in")
    outside.add(str(tmp_path / "ws-other"), "out")
    outside.add(None, "unknown place")
    outside.add("HKEY_CURRENT_USER\\Software", "key")
    assert [c for _, c in outside.outside(tmp_path / "ws")] == ["out", "unknown place", "key"]
    assert OutsideChanges().lines(tmp_path) == [
        "The real run changes nothing outside the workspace"
    ]


def _host_manifest() -> str:
    host = tp.toolchain_host_key(sys.platform, platform.machine())
    assert isinstance(host, str), host
    rows = [
        {"host": host, "component": c, "filename": f"{c}.tar.xz", "sizeBytes": s, "sha256": "a" * 64}
        for c, s in zip(tp.INSTALLED_COMPONENTS, (29_000_000, 800_000_000), strict=True)
    ]
    return json.dumps({
        "zephyrSdk": {"version": "1.0.1", "baseUrl": "https://example.invalid/", "artifacts": rows},
    })


def _dirty_sdk(tmp_path: Path) -> Path:
    """A checkout that bootstrap moves, because its parent holds another file."""
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    (sdk / "metadata" / "toolchains.json").write_text(_host_manifest(), encoding="utf-8")
    (sdk.parent / "unrelated.txt").write_text("x", encoding="utf-8")
    return sdk


def test_the_command_lists_the_toolchain_and_the_places(tmp_path, monkeypatch):
    monkeypatch.delenv("ALP_TOOLCHAIN_ROOT", raising=False)
    # A Windows host needs 7-Zip on PATH. A dry run only looks for it.
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "7z.exe").write_bytes(b"")
    path = os.pathsep.join([str(Path(sys.executable).parent), str(tools), os.environ["PATH"]])
    sdk = _dirty_sdk(tmp_path)
    before = _files(tmp_path)
    argv = ("bootstrap", "--dry-run", "--sdk-root", str(sdk))

    env = envelope(
        run_tan(*argv, "--format", "json", cwd=sdk.parent, env_extra={"PATH": path})
    )
    # The checkout is still at its old place, so the pin must be read there.
    assert env["exitCode"] == 0, env["issues"]
    alp = tmp_path / "fake-home" / ".alp"
    store = bootstrap_cmd._native(alp / "toolchains" / tp.store_dir_name("1.0.1"))
    assert env["data"]["toolchain"] == {
        "version": "1.0.1", "path": store, "installed": False, "downloadBytes": 829_000_000,
    }
    paths = [item["path"] for item in env["data"]["outsideWorkspace"]]
    for expected in (sdk, alp / "sdk-default", alp / "sdk-defaults.json", store):
        assert bootstrap_cmd._native(expected) in paths
    assert sum("Zephyr" in p for p in paths if p and "ackages" in p) == 2

    text = run_tan(*argv, cwd=sdk.parent, env_extra={"PATH": path}).stderr
    assert (
        f"Would install the Zephyr SDK 1.0.1 + arm-zephyr-eabi toolchain in {store} "
        "(download: 829 MB)"
    ) in text
    assert "Outside the workspace, the real run also changes:" in text
    assert "Installing the Zephyr SDK" not in text
    assert _files(tmp_path) == before  # both runs wrote nothing


def test_a_real_relocation_writes_only_what_the_dry_run_listed(tmp_path):
    sdk = _dirty_sdk(tmp_path)
    home, workspace = tmp_path / "fake-home", sdk.parent / "alp-workspace"
    argv = ("bootstrap", "--no-west", "--no-pip", "--format", "json", "--sdk-root", str(sdk))
    dry = envelope(run_tan(*argv, "--dry-run", cwd=sdk.parent))
    assert dry["data"]["toolchain"] is None  # --no-west skips it
    listed = [item["path"] for item in dry["data"]["outsideWorkspace"]]

    real = envelope(run_tan(*argv, cwd=sdk.parent))

    assert real["exitCode"] == 0
    assert not {"toolchain", "outsideWorkspace"} & real["data"].keys()
    written = [p for p in _files(home) if ".alp" in p.parts]
    assert len(written) == 2 and all(_covered(p, listed) for p in written)
    assert bootstrap_cmd._native(sdk) in listed and not sdk.exists()
    assert (workspace / sdk.name).is_dir()


def test_a_replaced_default_sdk_lists_its_backup(tmp_path):
    sdk = _dirty_sdk(tmp_path)
    other = make_sdk(tmp_path / "other")
    alp = tmp_path / "fake-home" / ".alp"
    alp.mkdir(parents=True)
    (alp / "sdk-default").write_text(json.dumps({"sdkPath": str(other)}), encoding="utf-8")

    env = envelope(run_tan(
        "bootstrap", "--dry-run", "--no-pip", "--no-toolchain", "--format", "json",
        "--sdk-root", str(sdk), cwd=sdk.parent,
    ))

    paths = [item["path"] for item in env["data"]["outsideWorkspace"]]
    assert bootstrap_cmd._native(alp / "sdk-default.*.bak") in paths
    assert sorted(p.name for p in alp.iterdir()) == ["sdk-default"]
