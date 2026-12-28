# SPDX-License-Identifier: Apache-2.0
"""alp-sdk d844ebbf -> 76da4ef2: a carrier revision can change which parts the
board has (`hw_revisions.<rN>.populated_overrides:`, alp-sdk#3314).

tan resolves a board preset in two places: `loader._resolve_board` (build) and
`project_loader._resolve_inline_or_preset_board` (the carrier netlist). Both
are checked here, against alp-sdk's own front door where there is output."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401


def _has_overrides() -> bool:
    if SDK is None:
        return False
    preset = SDK / "metadata" / "boards" / "e1m-evk.yaml"
    r3 = yaml.safe_load(preset.read_text(encoding="utf-8"))["hw_revisions"]["r3"]
    return "populated_overrides" in r3


pytestmark = pytest.mark.skipif(
    not _has_overrides(),
    reason="ALP_SDK_ROOT must name an alp-sdk checkout whose E1M EVK r3 has "
    "`populated_overrides:`",
)

ABSENT_ON_R3 = {"bmi323", "bmp581", "icm42670", "tcal9538"}

BOARD = """
som:
  sku: E1M-AEN801
preset: e1m-evk
{extra}
cores:
  m55_hp:
    os: zephyr
    app: ./src
    peripherals: [i2c, gpio]
"""


def _board(tmp_path: Path, extra: str) -> Path:
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    board = tmp_path / "board.yaml"
    board.write_text(BOARD.format(extra=extra), encoding="utf-8")
    return board


def _tan(mode: str, board: Path) -> str:
    from tan import planner_emit

    return planner_emit.render(
        mode, sdk_root=SDK, board_yaml=board,
        core="m55_hp" if mode == "zephyr-conf" else None)


def _upstream(mode: str, board: Path) -> str:
    core = ["--core", "m55_hp"] if mode == "zephyr-conf" else []
    done = subprocess.run(
        [sys.executable, str(SDK / "scripts" / "alp_project.py"),
         "--input", str(board), "--emit", mode, *core],
        capture_output=True, encoding="utf-8", check=True)
    return done.stdout


def _disabled_chips(conf: str) -> set[str]:
    prefix = "CONFIG_ALP_SDK_CHIP_"
    return {line[len(prefix):-2].lower() for line in conf.splitlines()
            if line.startswith(prefix) and line.endswith("=n")}


def _carrier_parts(netlist: str) -> set[str]:
    return {row["item_id"] for row in json.loads(netlist)["bom"]["carrier"]}


@pytest.mark.parametrize("extra", ["", "hw_rev: r2", "hw_rev: r3"])
@pytest.mark.parametrize("mode", ["zephyr-conf", "carrier-netlist", "composed-route-table"])
def test_each_revision_matches_alp_sdk(tmp_path, mode, extra):
    board = _board(tmp_path, extra)

    assert _tan(mode, board) == _upstream(mode, board)


def test_r3_disables_exactly_the_parts_it_does_not_have(tmp_path):
    default = _tan("zephyr-conf", _board(tmp_path / "default", ""))
    r3 = _tan("zephyr-conf", _board(tmp_path / "r3", "hw_rev: r3"))

    assert _disabled_chips(r3) - _disabled_chips(default) == ABSENT_ON_R3
    assert not ABSENT_ON_R3 & _disabled_chips(default)


def test_r3_carrier_netlist_drops_exactly_those_parts(tmp_path):
    default = _carrier_parts(_tan("carrier-netlist", _board(tmp_path / "default", "")))
    r3 = _carrier_parts(_tan("carrier-netlist", _board(tmp_path / "r3", "hw_rev: r3")))

    assert default - r3 == ABSENT_ON_R3
    assert r3 < default


def test_project_chips_turns_an_absent_part_back_on(tmp_path):
    conf = _tan("zephyr-conf", _board(tmp_path, "hw_rev: r3\nchips: [bmi323]"))

    assert "CONFIG_ALP_SDK_CHIP_BMI323=y" in conf.splitlines()
    assert "CONFIG_ALP_SDK_CHIP_BMP581=n" in conf.splitlines()


@pytest.mark.parametrize("override, message", [
    ("bmi232: false", "bmi232: not in the board's `populated:` block"),
    ("bme280: 1", "bme280: must be true or false"),
])
def test_a_bad_override_is_a_named_error_in_both_loaders(tmp_path, override, message):
    from tan.planner import load_board_yaml
    from tan.planner.models import OrchestratorError
    from tan.planner.project_loader import _resolve_inline_or_preset_board

    root = tmp_path / "metadata"
    shutil.copytree(SDK / "metadata", root)
    preset = root / "boards" / "e1m-evk.yaml"
    text = preset.read_text(encoding="utf-8")
    marker = "    populated_overrides:\n"
    assert text.count(marker) == 1
    preset.write_text(text.replace(marker, f"{marker}      {override}\n"), encoding="utf-8")
    board = _board(tmp_path, "hw_rev: r3")

    with pytest.raises(OrchestratorError, match=message):
        load_board_yaml(board, metadata_root=root)
    with pytest.raises(OrchestratorError, match=message):
        _resolve_inline_or_preset_board({"preset": "e1m-evk", "hw_rev": "r3"}, root)
    # A revision without the bad block still loads.
    _resolve_inline_or_preset_board({"preset": "e1m-evk", "hw_rev": "r2"}, root)
