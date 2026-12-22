# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#3215 (tan-cli#1650): `system-manifest.yaml` records the C enum
layout of every Arm Zephyr slice.

PORTED from alp-sdk `tests/scripts/test_orchestrate_manifest.py` at
`023002f0b`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None,
    reason="ALP_SDK_ROOT is not set (or does not point at a real alp-sdk "
           "checkout) -- the manifest is emitted from the real E1M-V2N101 "
           "preset.",
)


def test_only_zephyr_arm_slices_record_packed_enums(tmp_path: Path) -> None:
    """An arm-zephyr-eabi Zephyr slice carries `enum_size: packed`; a Yocto
    slice carries no key at all."""
    from tan.planner import emit_system_manifest, load_board_yaml

    path = tmp_path / "board.yaml"
    path.write_text(
        "som:\n  sku: E1M-V2N101\n"
        "cores:\n"
        "  a55_cluster:\n    os: yocto\n    app: ./linux\n    image: alp-image-edge\n"
        "  m33_sm:\n    os: zephyr\n    app: ./m33\n",
        encoding="utf-8")
    parsed = yaml.safe_load(emit_system_manifest(load_board_yaml(path)))
    by_core = {s["core_id"]: s for s in parsed["slices"]}
    assert by_core["m33_sm"]["toolchain"] == "arm-zephyr-eabi"
    assert by_core["m33_sm"]["enum_size"] == "packed"
    assert by_core["a55_cluster"]["os"] == "yocto"
    assert "enum_size" not in by_core["a55_cluster"]
