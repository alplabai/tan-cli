# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3200 step 4: `tan build` refuses a `build.compiler: llvm` plan
before west runs when the LLVM toolchain the west child would use is missing,
with `build.llvm-toolchain-missing` and `tan bootstrap --toolchain llvm` as
the fix. It never downloads anything. Hermetic.

The resolver cases call `llvm_toolchain_refusal` directly; the end-to-end
cases run `tan build --plan-from ... --execute` as a subprocess with an empty
`PATH` (`test_build_root_and_materialise_policy`'s harness), so nothing is
compiled.
"""
from __future__ import annotations

import json
import os
import platform
import sys
from pathlib import Path

import pytest

from tan.commands.build import llvm_check, llvm_sdk
from tan.core import toolchain_llvm as llvm
from tan.core import toolchain_provision as tp
from tan.core.build_plan import parse_build_plan
from tests.commands.test_build_root_and_materialise_policy import (
    _slice,
    codes,
    envelope_of,
    plan_doc,
    run_tan,
    write_plan,
    written_tree,
)

HOST = tp.running_host_key(sys.platform, platform.machine())
HOSTS = ("linux-x86_64", "windows-x86_64", "macos-aarch64", "macos-x86_64")
WIN = os.name == "nt"
CODE = "build.llvm-toolchain-missing"
_COMPONENTS = ["minimal-sdk", "arm-zephyr-eabi-toolchain", "llvm-toolchain"]


def _manifest() -> str:
    rows = [
        {"host": h, "component": c, "filename": f"{c}-{h}", "sizeBytes": 1, "sha256": "a" * 64}
        for h in HOSTS for c in tp.INSTALLED_COMPONENTS
    ] + [
        {"host": h, "component": llvm.LLVM_COMPONENT, "filename": f"llvm-{h}",
         "sizeBytes": 2, "sha256": "c" * 64}
        for h in HOSTS
    ]
    return json.dumps({"zephyrSdk": {"version": "1.0.1", "baseUrl": "https://e.invalid/", "artifacts": rows}})


def _llvm_tree(root: Path) -> None:
    for rel in (llvm.clang_relpath(is_windows=WIN), llvm.lld_relpath(is_windows=WIN)):
        root.joinpath(*rel).parent.mkdir(parents=True, exist_ok=True)
        root.joinpath(*rel).write_text("x", encoding="utf-8")
    root.joinpath(llvm.LLVM_DIR, *llvm.CLANG_RUNTIMES_RELPATH).mkdir(parents=True)


def _stamp(store: Path, manifest_text: str) -> None:
    manifest = tp.parse_toolchain_manifest(manifest_text)
    art = llvm.llvm_artifact(manifest, HOST)
    stamp = llvm.new_llvm_stamp(manifest, art, "clang version 20.1.8", "LLD 20.1.8", True)
    (store / llvm.LLVM_STAMP_FILENAME).write_text(llvm.render_llvm_stamp(stamp), encoding="utf-8")


def _llvm_slice(core_id: str = "m55_he") -> dict:
    sl = _slice(core_id, backend="zephyr")
    sl["toolchain"] = {
        "targetTriple": "arm-zephyr-eabi", "compiler": "clang", "sysroot": None,
        "id": "arm-zephyr-eabi", "variant": "zephyr/llvm", "components": list(_COMPONENTS),
    }
    return sl


def _llvm_plan_doc(policy: str | None = "fail") -> dict:
    doc = plan_doc(slices=[_llvm_slice()])
    if policy is not None:
        doc["executionPolicy"]["missingToolchainComponent"] = policy
    return doc


def _plan(policy: str | None = "fail"):
    return parse_build_plan(json.dumps(_llvm_plan_doc(policy)))


# --- the resolver -------------------------------------------------------------

@pytest.fixture
def store_env(tmp_path, monkeypatch):
    """tan's own store in use: no inherited SDK dir, no host SDK, a verified
    GNU store at `<tmp>/store`, and a checkout pinning an LLVM row."""
    monkeypatch.delenv("ZEPHYR_SDK_INSTALL_DIR", raising=False)
    monkeypatch.delenv("ALP_TOOLCHAIN_ROOT", raising=False)
    checkout = tmp_path / "alp-sdk"
    (checkout / "metadata").mkdir(parents=True)
    (checkout / "metadata" / "toolchains.json").write_text(_manifest(), encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [])
    monkeypatch.setattr(llvm_sdk, "verified_store_dir", lambda _sdk: store)
    return str(checkout), store


def test_a_gnu_plan_is_never_checked(store_env):
    checkout, _store = store_env
    assert llvm_check.llvm_toolchain_refusal(_plan(None), checkout) is None


def test_a_stamped_complete_store_passes(store_env):
    checkout, store = store_env
    _llvm_tree(store)
    _stamp(store, _manifest())
    assert llvm_check.llvm_toolchain_refusal(_plan(), checkout) is None


def test_no_stamp_and_no_tree_refuses_with_the_bootstrap_fix(store_env):
    checkout, store = store_env
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None
    assert f"tan's toolchain store ({store})" in msg
    assert "LLVM is not installed (it is opt-in)" in msg
    assert "run `tan bootstrap --toolchain llvm`" in msg and "`m55_he`" in msg


def test_a_tree_without_a_stamp_refuses(store_env):
    checkout, store = store_env
    _llvm_tree(store)
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and "it has no LLVM verification stamp" in msg


def test_a_stamp_with_a_broken_tree_refuses(store_env):
    checkout, store = store_env
    _llvm_tree(store)
    _stamp(store, _manifest())
    store.joinpath(*llvm.clang_relpath(is_windows=WIN)).unlink()
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and "its clang, ld.lld or lib/clang-runtimes is gone" in msg


def test_an_adopted_store_names_the_manual_fix(store_env, monkeypatch, tmp_path):
    checkout, _store = store_env
    monkeypatch.setenv("ALP_TOOLCHAIN_ROOT", str(tmp_path / "adopted"))
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and "ALP_TOOLCHAIN_ROOT is adopted" in msg


def test_no_verified_gnu_store_refuses(store_env, monkeypatch):
    checkout, _store = store_env
    monkeypatch.setattr(llvm_sdk, "verified_store_dir", lambda _sdk: None)
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and "GNU Zephyr SDK it extends is not installed and verified" in msg


def test_an_inherited_sdk_dir_is_checked_directly(store_env, monkeypatch, tmp_path):
    checkout, _store = store_env
    sdk_dir = tmp_path / "zephyr-sdk-1.0.1"
    sdk_dir.mkdir()
    monkeypatch.setenv("ZEPHYR_SDK_INSTALL_DIR", str(sdk_dir))
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and f"ZEPHYR_SDK_INSTALL_DIR ({sdk_dir})" in msg
    _llvm_tree(sdk_dir)
    assert llvm_check.llvm_toolchain_refusal(_plan(), checkout) is None


def test_a_host_sdk_is_checked_directly(store_env, monkeypatch, tmp_path):
    checkout, _store = store_env
    host = tmp_path / "zephyr-sdk-1.0.1"
    host.mkdir()
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [host])
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and f"the host Zephyr SDK ({host.as_posix()})" in msg
    _llvm_tree(host)
    assert llvm_check.llvm_toolchain_refusal(_plan(), checkout) is None
    assert llvm_check.llvm_store_overrides(_plan(), checkout, os.environ.get) == {}


def test_a_host_sdk_without_llvm_yields_to_a_store_with_llvm(store_env, monkeypatch, tmp_path):
    """The schema: the executor picks an SDK that has every listed component.
    tan's store, holding LLVM, is handed to the Clang slice instead of the
    host SDK CMake would otherwise find."""
    checkout, store = store_env
    host = tmp_path / "zephyr-sdk-1.0.1"
    host.mkdir()
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [host])
    _llvm_tree(store)
    _stamp(store, _manifest())
    assert llvm_check.llvm_toolchain_refusal(_plan(), checkout) is None
    assert llvm_check.llvm_store_overrides(_plan(), checkout, os.environ.get) == {"m55_he": store}


def test_mixed_host_sdks_without_a_store_refuse_as_ambiguous(store_env, monkeypatch, tmp_path):
    checkout, _store = store_env
    with_llvm, without = tmp_path / "zephyr-sdk-a", tmp_path / "zephyr-sdk-b"
    without.mkdir()
    _llvm_tree(with_llvm)
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [with_llvm, without])
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and "only some of them have llvm/" in msg
    assert "set ZEPHYR_SDK_INSTALL_DIR to one that has llvm/" in msg


def test_several_host_sdks_all_with_llvm_pass(store_env, monkeypatch, tmp_path):
    checkout, _store = store_env
    hosts = [tmp_path / "zephyr-sdk-a", tmp_path / "zephyr-sdk-b"]
    for h in hosts:
        _llvm_tree(h)
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: hosts)
    assert llvm_check.llvm_toolchain_refusal(_plan(), checkout) is None


def test_a_plan_env_pin_wins_over_the_inherited_dir(store_env, monkeypatch, tmp_path):
    """zephyr_env.py's order: the slice's plan `env` pin, then the inherited
    value, then tan's store."""
    checkout, store = store_env
    inherited, pinned = tmp_path / "inherited", tmp_path / "pinned"
    _llvm_tree(inherited)
    pinned.mkdir()
    monkeypatch.setenv("ZEPHYR_SDK_INSTALL_DIR", str(inherited))
    _llvm_tree(store)
    _stamp(store, _manifest())
    doc = _llvm_plan_doc()
    doc["slices"][0]["env"] = {"ZEPHYR_SDK_INSTALL_DIR": str(pinned)}
    plan = parse_build_plan(json.dumps(doc))
    msg = llvm_check.llvm_toolchain_refusal(plan, checkout)
    assert msg is not None and f"the plan's ZEPHYR_SDK_INSTALL_DIR pin ({pinned})" in msg
    assert llvm_check.llvm_store_overrides(plan, checkout, os.environ.get) == {}


def test_a_blank_plan_pin_skips_the_inherited_dir(store_env, monkeypatch, tmp_path):
    """`zephyr_env_overrides` never overrides a key the plan pins, so a blank
    pin reaches the child as "" and CMake scans the host: the inherited dir,
    LLVM or not, is not what the slice builds with."""
    checkout, _store = store_env
    inherited, host = tmp_path / "inherited", tmp_path / "zephyr-sdk-1.0.1"
    _llvm_tree(inherited)
    host.mkdir()
    monkeypatch.setenv("ZEPHYR_SDK_INSTALL_DIR", str(inherited))
    monkeypatch.setattr(llvm_sdk, "usable_host_toolchains", lambda _sdk: [host])
    doc = _llvm_plan_doc()
    doc["slices"][0]["env"] = {"ZEPHYR_SDK_INSTALL_DIR": ""}
    msg = llvm_check.llvm_toolchain_refusal(parse_build_plan(json.dumps(doc)), checkout)
    assert msg is not None and f"the host Zephyr SDK ({host.as_posix()})" in msg


def test_every_failing_core_group_is_named(store_env, tmp_path):
    checkout, _store = store_env
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    doc = plan_doc(slices=[_llvm_slice("m55_he"), _llvm_slice("m55_hp")])
    doc["executionPolicy"]["missingToolchainComponent"] = "fail"
    doc["slices"][1]["env"] = {"ZEPHYR_SDK_INSTALL_DIR": str(pinned)}
    msg = llvm_check.llvm_toolchain_refusal(parse_build_plan(json.dumps(doc)), checkout)
    assert msg is not None
    assert "`m55_he`" in msg and "tan's toolchain store" in msg
    assert "`m55_hp`" in msg and f"the plan's ZEPHYR_SDK_INSTALL_DIR pin ({pinned})" in msg


def test_an_inherited_file_path_counts_like_the_executor(store_env, monkeypatch, tmp_path):
    """`exists()`, not `is_dir()`: the executor defers to any inherited path
    that exists, so the check looks there too."""
    checkout, _store = store_env
    not_a_dir = tmp_path / "sdk-file"
    not_a_dir.write_text("x", encoding="utf-8")
    monkeypatch.setenv("ZEPHYR_SDK_INSTALL_DIR", str(not_a_dir))
    msg = llvm_check.llvm_toolchain_refusal(_plan(), checkout)
    assert msg is not None and f"ZEPHYR_SDK_INSTALL_DIR ({not_a_dir})" in msg


# --- end to end -----------------------------------------------------------------

def _run(tmp_path: Path, sdk_dir: Path, mode: str = "--execute", policy: str | None = "fail"):
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    plan = write_plan(project, _llvm_plan_doc(policy))
    proc = run_tan("build", "--plan-from", str(plan), mode, "--format", "json", cwd=project,
                   env_overrides={"ZEPHYR_SDK_INSTALL_DIR": str(sdk_dir), "ZEPHYR_BASE": None})
    return proc, envelope_of(proc), project


def test_the_build_refuses_before_anything_is_written(tmp_path):
    sdk_dir = tmp_path / "zephyr-sdk-1.0.1"
    sdk_dir.mkdir()
    proc, env, project = _run(tmp_path, sdk_dir)
    assert proc.returncode == 1 and env["exitCode"] == 1 and env["data"] is None
    assert codes(env) == [CODE], env["issues"]
    message = env["issues"][0]["message"]
    assert "`m55_he`" in message and f"ZEPHYR_SDK_INSTALL_DIR ({sdk_dir})" in message
    assert "tan bootstrap --toolchain llvm" in message
    assert written_tree(project) == []


def test_an_installed_llvm_lets_the_build_proceed(tmp_path):
    sdk_dir = tmp_path / "zephyr-sdk-1.0.1"
    _llvm_tree(sdk_dir)
    _proc, env, _project = _run(tmp_path, sdk_dir)
    assert CODE not in codes(env), env["issues"]


@pytest.mark.parametrize("mode", ["--plan", "--materialise"])
def test_only_the_dispatching_build_is_checked(tmp_path, mode):
    sdk_dir = tmp_path / "zephyr-sdk-1.0.1"
    sdk_dir.mkdir()
    _proc, env, _project = _run(tmp_path, sdk_dir, mode)
    assert CODE not in codes(env), env["issues"]


def test_a_plan_without_the_fail_policy_is_not_checked(tmp_path):
    sdk_dir = tmp_path / "zephyr-sdk-1.0.1"
    sdk_dir.mkdir()
    _proc, env, _project = _run(tmp_path, sdk_dir, policy=None)
    assert CODE not in codes(env), env["issues"]
