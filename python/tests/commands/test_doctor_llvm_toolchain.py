# SPDX-License-Identifier: Apache-2.0
"""`tan doctor`'s `llvmToolchain` row (alp-sdk#3200 step 2): not installed is
an on-demand `pass`, a stamped and probed install is a `pass` naming the
versions, and a stale stamp or a broken tree is a `warn`. Hermetic."""
from __future__ import annotations

import json
import os
import platform
import sys
from pathlib import Path

import pytest

from tan.commands import doctor_cmd
from tan.commands.build import llvm_sdk
from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp

HOST = tp.running_host_key(sys.platform, platform.machine())
HOSTS = ("linux-x86_64", "windows-x86_64", "macos-aarch64", "macos-x86_64")


def _manifest(llvm_sha: str = "c" * 64, *, with_llvm: bool = True) -> str:
    rows = [
        {"host": h, "component": c, "filename": f"{c}-{h}", "sizeBytes": 1, "sha256": "a" * 64}
        for h in HOSTS for c in tp.INSTALLED_COMPONENTS
    ]
    if with_llvm:
        rows += [
            {"host": h, "component": llvm.LLVM_COMPONENT, "filename": f"llvm-{h}",
             "sizeBytes": 2, "sha256": llvm_sha}
            for h in HOSTS
        ]
    return json.dumps({"zephyrSdk": {"version": "1.0.1", "baseUrl": "https://e.invalid/", "artifacts": rows}})


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    root = tmp_path / "toolchains"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("ALP_TOOLCHAIN_ROOT", str(root))
    monkeypatch.delenv("ZEPHYR_SDK_INSTALL_DIR", raising=False)
    checkout = tmp_path / "alp-sdk"
    (checkout / "metadata").mkdir(parents=True)
    (checkout / "metadata" / "toolchains.json").write_text(_manifest(), encoding="utf-8")
    store = root / tp.store_dir_name("1.0.1")
    # The GNU store counts as verified, so the build would use it.
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [])
    monkeypatch.setattr(llvm_sdk, "verified_store_dir", lambda _sdk: store)
    return checkout, store


def _install(store: Path, manifest_text: str, *, probe_ok: bool = True) -> None:
    win = os.name == "nt"
    for rel in (llvm.clang_relpath(is_windows=win), llvm.lld_relpath(is_windows=win)):
        store.joinpath(*rel).parent.mkdir(parents=True, exist_ok=True)
        store.joinpath(*rel).write_text("x", encoding="utf-8")
    store.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH).mkdir(parents=True)
    manifest = tp.parse_toolchain_manifest(manifest_text)
    art = llvm.llvm_artifact(manifest, HOST)
    stamp = llvm.new_llvm_stamp(manifest, art, "clang version 20.1.8", "LLD 20.1.8" if probe_ok else "", True)
    (store / llvm.LLVM_STAMP_FILENAME).write_text(llvm.render_llvm_stamp(stamp), encoding="utf-8")


def test_not_installed_is_an_on_demand_pass(sdk):
    checkout, _store = sdk
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert (check.name, check.status, check.scope) == ("llvmToolchain", "pass", "project")
    assert "not installed (on demand)" in check.detail and "--toolchain llvm" in check.detail


def test_an_installed_toolchain_passes_with_its_versions(sdk):
    checkout, store = sdk
    _install(store, _manifest())
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "pass"
    assert "clang version 20.1.8" in check.detail and "LLD 20.1.8" in check.detail


@pytest.mark.parametrize("gone", ["ld.lld", "clang-runtimes"])
def test_a_stamped_tree_missing_a_probed_path_warns(sdk, gone):
    import shutil

    checkout, store = sdk
    _install(store, _manifest())
    if gone == "ld.lld":
        store.joinpath(*llvm.lld_relpath(is_windows=os.name == "nt")).unlink()
    else:
        shutil.rmtree(store.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH))
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "warn" and "is gone" in check.detail


def test_a_moved_pin_warns(sdk):
    checkout, store = sdk
    _install(store, _manifest(llvm_sha="d" * 64))
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "warn" and "different llvm-toolchain row" in check.detail


def test_a_failed_probe_warns(sdk):
    checkout, store = sdk
    _install(store, _manifest(), probe_ok=False)
    assert doctor_cmd.llvm_toolchain_check(str(checkout)).status == "warn"


def test_an_unstamped_tree_warns(sdk):
    checkout, store = sdk
    (store / "llvm").mkdir(parents=True)
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "warn"
    assert check.fix is None  # adopted root: tan will not replace it


def test_the_warn_is_a_registered_issue(sdk):
    checkout, store = sdk
    (store / "llvm").mkdir(parents=True)
    issues = doctor_cmd.checks_to_issues([doctor_cmd.llvm_toolchain_check(str(checkout))])
    assert [i.code for i in issues] == ["doctor.llvm-toolchain"]


def test_no_sdk_or_no_llvm_row_is_unknown(sdk):
    checkout, _ = sdk
    assert doctor_cmd.llvm_toolchain_check(None).status == "unknown"
    (checkout / "metadata" / "toolchains.json").write_text(_manifest(with_llvm=False), encoding="utf-8")
    assert doctor_cmd.llvm_toolchain_check(str(checkout)).status == "unknown"


def _tree(root: Path) -> None:
    win = os.name == "nt"
    for rel in (llvm.clang_relpath(is_windows=win), llvm.lld_relpath(is_windows=win)):
        root.joinpath(*rel).parent.mkdir(parents=True, exist_ok=True)
        root.joinpath(*rel).write_text("x", encoding="utf-8")
    root.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH).mkdir(parents=True)


def test_reports_the_host_sdk_a_clang_build_would_use(sdk, monkeypatch, tmp_path):
    """Same resolver as `tan build`: a host SDK holding LLVM is what a Clang
    build uses, so doctor names it, not tan's (empty) store."""
    checkout, _store = sdk
    host = tmp_path / "zephyr-sdk-1.0.1"
    _tree(host)
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [host])
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "pass" and "the host Zephyr SDK" in check.detail
    assert "not usable" not in check.detail


def test_a_host_sdk_pass_still_names_a_broken_store_install(sdk, monkeypatch, tmp_path):
    checkout, store = sdk
    host = tmp_path / "zephyr-sdk-1.0.1"
    _tree(host)
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [host])
    _install(store, _manifest(llvm_sha="d" * 64))
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "pass" and "the host Zephyr SDK" in check.detail
    assert "is not usable" in check.detail and "different llvm-toolchain row" in check.detail


def test_a_store_install_a_build_cannot_use_warns(sdk, monkeypatch, tmp_path):
    """LLVM in tan's store, but an inherited ZEPHYR_SDK_INSTALL_DIR without
    it decides the SDK: a Clang build would be refused, so doctor warns."""
    checkout, store = sdk
    _install(store, _manifest())
    other = tmp_path / "other-sdk"
    other.mkdir()
    monkeypatch.setenv("ZEPHYR_SDK_INSTALL_DIR", str(other))
    check = doctor_cmd.llvm_toolchain_check(str(checkout))
    assert check.status == "warn" and f"ZEPHYR_SDK_INSTALL_DIR ({other})" in check.detail
    assert check.fix and "unset ZEPHYR_SDK_INSTALL_DIR" in check.fix
