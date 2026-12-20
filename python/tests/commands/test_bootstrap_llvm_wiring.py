# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3200 step 2: `--toolchain llvm` reaches the LLVM phase through the
real `tan bootstrap` argv and `_run`, and nothing else does. Real `tan
bootstrap --dry-run` subprocesses, so cutting the `_run` branch turns these
red; `--dry-run` keeps them offline (the LLVM download is only planned)."""
from __future__ import annotations

import json
import platform
import sys
from pathlib import Path

from tan.core import toolchain_provision as tp
from tests.commands.test_bootstrap_command import PRESENT_TOOL, envelope, make_sdk, run_tan

HOST = tp.toolchain_host_key(sys.platform, platform.machine())
LLVM_FILE = "toolchain_llvm_test.tar.xz"


def _sdk(tmp_path: Path) -> Path:
    assert isinstance(HOST, str), HOST  # this test host must be supported
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    rows = [
        {"host": HOST, "component": c, "filename": f"{c}.tar.xz", "sizeBytes": 1, "sha256": "a" * 64}
        for c in (*tp.INSTALLED_COMPONENTS, "llvm-toolchain")
    ]
    rows[-1]["filename"] = LLVM_FILE
    (sdk / "metadata" / "toolchains.json").write_text(
        json.dumps({
            "zephyrSdk": {"version": "1.0.1", "baseUrl": "https://example.invalid/", "artifacts": rows},
            "measuredFootprint": {"extractedBytes": {"wholeSdk": 4096, "llvmToolchain": {HOST: 4096}}},
        }),
        encoding="utf-8",
    )
    return sdk


def _verified_gnu_store(sdk: Path, root: Path) -> None:
    manifest = tp.parse_toolchain_manifest((sdk / "metadata" / "toolchains.json").read_text(encoding="utf-8"))
    store = root / tp.store_dir_name("1.0.1")
    gcc = store.joinpath(*tp.gcc_binary_relpath(is_windows=sys.platform == "win32"))
    gcc.parent.mkdir(parents=True)
    gcc.write_text("gcc", encoding="utf-8")
    (store / tp.STAMP_FILENAME).write_text(
        tp.render_stamp(tp.new_stamp(manifest, HOST, "arm-zephyr-eabi")), encoding="utf-8"
    )


def _dry(sdk: Path, *extra: str, env_extra=None, json_mode=True):
    fmt = ("--format", "json") if json_mode else ()
    return run_tan("bootstrap", "--dry-run", *fmt, "--sdk-root", str(sdk), *extra,
                   cwd=sdk.parent, env_extra=env_extra)


def _llvm_plans(env) -> list[str]:
    return [p for p in env["data"]["plannedCommands"] if LLVM_FILE in p]


def test_without_the_flag_the_llvm_phase_is_never_reached(tmp_path):
    sdk = _sdk(tmp_path)
    env = envelope(_dry(sdk, env_extra={"ALP_TOOLCHAIN_ROOT": str(tmp_path / "root")}))
    assert _llvm_plans(env) == []
    assert not [i for i in env["issues"] if i["code"].startswith("bootstrap.llvm")]


def test_the_flag_reaches_the_llvm_phase_through_run(tmp_path):
    sdk = _sdk(tmp_path)
    env = envelope(_dry(sdk, "--toolchain", "llvm", env_extra={"ALP_TOOLCHAIN_ROOT": str(tmp_path / "root")}))
    plans = _llvm_plans(env)
    assert len(plans) == 1, env["data"]["plannedCommands"]
    assert "after the GNU install above" in plans[0]


def test_no_west_with_the_flag_refuses_without_a_verified_gnu_store(tmp_path):
    sdk = _sdk(tmp_path)
    root = {"ALP_TOOLCHAIN_ROOT": str(tmp_path / "root")}
    env = envelope(_dry(sdk, "--no-west", "--no-pip", "--toolchain", "llvm", env_extra=root))
    assert _llvm_plans(env) == []
    text = _dry(sdk, "--no-west", "--no-pip", "--toolchain", "llvm", env_extra=root, json_mode=False)
    assert "--toolchain llvm is explicit" in text.stderr
    assert "--toolchain llvm would refuse" in text.stderr


def test_no_toolchain_with_the_flag_installs_into_a_verified_gnu_store(tmp_path):
    sdk = _sdk(tmp_path)
    root = tmp_path / "root"
    _verified_gnu_store(sdk, root)
    env = envelope(_dry(sdk, "--no-toolchain", "--toolchain", "llvm",
                        env_extra={"ALP_TOOLCHAIN_ROOT": str(root)}))
    plans = _llvm_plans(env)
    assert len(plans) == 1 and "after the GNU install" not in plans[0]
    text = _dry(sdk, "--no-toolchain", "--toolchain", "llvm",
                env_extra={"ALP_TOOLCHAIN_ROOT": str(root)}, json_mode=False)
    assert "--toolchain llvm is explicit" in text.stderr


def test_an_unknown_toolchain_name_is_a_usage_error(tmp_path):
    sdk = _sdk(tmp_path)
    proc = run_tan("bootstrap", "--sdk-root", str(sdk), "--toolchain", "gcc", cwd=sdk.parent)
    assert proc.returncode == 2
