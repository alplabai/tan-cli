# SPDX-License-Identifier: Apache-2.0
"""A carrier revision's `route_overrides:` reach `tan validate`'s camera check,
the camera-enable devicetree and `--target zephyr-board` (tan-cli#1593).

One alp-sdk copy whose `e1m-evk` preset gains a camera enable macro:
r2 (default) has it on IO5; `r8` moves it to IO6 and drops the UART1 route;
`r9` moves it to IO1, a pad the Alif does not own. The CLI runs as a
subprocess because `tan.planner` binds one SDK root per process.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="needs a real alp-sdk checkout (ALP_SDK_ROOT)")

PYTHON_ROOT = Path(__file__).resolve().parents[2]
MACRO = "EVK_PIN_CAM_EN"


@pytest.fixture(scope="module")
def sdk_copy(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("sdk")
    skip = shutil.ignore_patterns("__pycache__")
    for part in ("metadata", "scripts", "zephyr/dts", "zephyr/boards/shields"):
        shutil.copytree(SDK / part, root / part, ignore=skip)
    path = root / "metadata" / "boards" / "e1m-evk.yaml"
    preset = yaml.safe_load(path.read_text(encoding="utf-8"))
    preset["e1m_routes"]["gpio"].append({"e1m": "E1M_GPIO_IO5", "macro": MACRO})
    preset["camera_connectors"]["CAM0"]["enable"] = MACRO

    def rev(pad: str, **extra) -> dict:
        return {**preset["hw_revisions"]["r2"], **extra,
                "route_overrides": {"gpio": [{"e1m": pad, "macro": MACRO}]}}

    preset["hw_revisions"]["r8"] = rev(
        "E1M_GPIO_IO6", route_removals=["EVK_UART_PORT_ARDUINO"])
    preset["hw_revisions"]["r9"] = rev("E1M_GPIO_IO1")
    path.write_text(yaml.safe_dump(preset, sort_keys=False), encoding="utf-8")
    return root


def _board(tmp_path: Path, rev: str) -> Path:
    (tmp_path / "src").mkdir(exist_ok=True)
    path = tmp_path / "board.yaml"
    path.write_text(
        "som:\n  sku: E1M-AEN801\n  hw_rev: r2\npreset: e1m-evk\n"
        f"hw_rev: {rev}\n"
        "cores:\n  a32_cluster:\n    os: \"off\"\n  m55_he:\n    app: ./src\n"
        "cameras:\n  - connector: CAM0\n    module: innomaker_cam_ov9281\n",
        encoding="utf-8")
    return path


def _tan(cwd: Path, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "tan", *args, "--format", "json"],
        capture_output=True, text=True, encoding="utf-8", cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(PYTHON_ROOT)}, check=False)
    return json.loads(proc.stdout)


def test_validate_checks_the_enable_pad_of_the_selected_revision(sdk_copy, tmp_path):
    for rev in ("r2", "r8"):
        _board(tmp_path, rev)
        env = _tan(tmp_path, "validate", "--sdk-root", str(sdk_copy))
        assert env["ok"] is True, (rev, env["issues"])
    _board(tmp_path, "r9")
    env = _tan(tmp_path, "validate", "--sdk-root", str(sdk_copy))
    # Errors only: an SDK newer than the pin adds a `validate.sdk-validator-newer` warning.
    (issue,) = [i for i in env["issues"] if i["severity"] == "error"]
    assert issue["message"].startswith(
        f"ALP-B003: camera_connectors.CAM0.enable: `{MACRO}`: "
        "E1M_GPIO_IO1 is not an Alif-owned pad")


def test_the_camera_enable_pin_follows_the_revision(bound_sdk_root, sdk_copy, tmp_path):  # noqa: F811
    from tan.planner import load_board_yaml
    from tan.planner.cameras import zephyr_camera_enable_dts

    def dts(rev: str) -> str:
        project = load_board_yaml(_board(tmp_path, rev), metadata_root=sdk_copy / "metadata")
        return zephyr_camera_enable_dts(project, project.cores["m55_he"], sdk_copy)

    # IO5 = Alif P7.4, IO6 = Alif P9.7 (aen/from-alif.tsv).
    assert "enable-gpios = <&gpio7 4 GPIO_ACTIVE_HIGH>;" in dts("r2")
    r8 = dts("r8")
    assert "enable-gpios = <&gpio9 7 GPIO_ACTIVE_HIGH>;" in r8
    assert "gpio7" not in r8


def test_the_zephyr_board_tree_follows_the_revision(sdk_copy, tmp_path):
    def dts(rev: str) -> str:
        out = tmp_path / f"board-{rev}"
        env = _tan(tmp_path, "generate", "--sdk-root", str(sdk_copy),
                   "--board-yaml", str(_board(tmp_path, rev)),
                   "--target", "zephyr-board", "--core", "m55_he", "--output", str(out))
        assert env["ok"] is True, env["issues"]
        return "".join(p.read_text(encoding="utf-8") for p in out.glob("*.dts"))

    assert "alp-uart1 = &uart3;" in dts("r2")
    r8 = dts("r8")
    assert r8 and "alp-uart1" not in r8
