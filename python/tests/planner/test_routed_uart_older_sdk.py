# SPDX-License-Identifier: Apache-2.0
"""`--emit zephyr-board` against an alp-sdk without `uart-flow-control.yaml`
(tan-cli#1593): v0.18.0 does not ship it, and the stock `e1m-evk` preset routes
UART1. Only a route with `rts_pad`/`cts_pad` needs the file."""

from __future__ import annotations

import shutil

import pytest
import yaml

from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

PINMUX = {"pads": [
    {"e1m_pad": "A1", "e1m_function": "UART1_TX", "silicon_pad": "P1_3",
     "silicon_peripheral": "UART3_TX_A"},
    {"e1m_pad": "A2", "e1m_function": "UART1_RX", "silicon_pad": "P1_2",
     "silicon_peripheral": "UART3_RX_A"},
    {"e1m_pad": "A3", "e1m_function": "IO8", "silicon_pad": "P7_3",
     "silicon_peripheral": "GPIO"},
    {"e1m_pad": "A4", "e1m_function": "IO9", "silicon_pad": "P5_4",
     "silicon_peripheral": "GPIO"},
]}
PLAIN = {"buses": [{"e1m": "E1M_UART1", "macro": "X"}]}
FLOW = {"buses": [{"e1m": "E1M_UART1", "macro": "X", "rts_pad": "A3", "cts_pad": "A4"}]}


@pytest.fixture
def old_metadata(tmp_path):
    root = tmp_path / "metadata"
    (root / "pinmux").mkdir(parents=True)
    (root / "pinmux" / "aen.yaml").write_text(yaml.safe_dump(PINMUX), encoding="utf-8")
    return root


def test_a_route_without_flow_control_does_not_need_the_file(bound_sdk_root, old_metadata):  # noqa: F811
    from tan.planner.zephyr_board import _aen_routed_uart_pins

    (uart,) = _aen_routed_uart_pins(old_metadata, PLAIN)
    assert uart["node"] == "uart3" and "rts" not in uart and "cts" not in uart


def test_a_flow_control_route_names_the_sdk_version_it_needs(bound_sdk_root, old_metadata):  # noqa: F811
    from tan.planner.zephyr_board import ZephyrBoardEmitError, _aen_routed_uart_pins

    with pytest.raises(ZephyrBoardEmitError, match=r"alp-sdk v0\.19\.0-rc1 or newer") as exc:
        _aen_routed_uart_pins(old_metadata, FLOW)
    assert "uart-flow-control.yaml" in str(exc.value)


@pytest.mark.skipif(SDK is None, reason="needs a real alp-sdk checkout (ALP_SDK_ROOT)")
def test_the_stock_evk_preset_emits_the_same_board_without_the_file(bound_sdk_root, tmp_path):  # noqa: F811
    from tan.planner.zephyr_board import emit_zephyr_board

    old = tmp_path / "metadata"
    shutil.copytree(SDK / "metadata", old)
    (old / "e1m_modules" / "aen" / "uart-flow-control.yaml").unlink(missing_ok=True)
    routes = yaml.safe_load(
        (old / "boards" / "e1m-evk.yaml").read_text(encoding="utf-8"))["e1m_routes"]
    files = emit_zephyr_board("E1M-AEN801", "m55_hp", old, routes)
    assert any("alp-uart1 = &uart3;" in text for text in files.values())
    if (SDK / "metadata" / "e1m_modules" / "aen" / "uart-flow-control.yaml").is_file():
        assert files == emit_zephyr_board("E1M-AEN801", "m55_hp", SDK / "metadata", routes)
