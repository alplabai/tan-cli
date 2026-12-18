# SPDX-License-Identifier: Apache-2.0
"""Hand-ported alp-sdk deltas a70eec74 -> bc9411a3 (tan-cli#1593, #1598).

Routed E1M UARTs get pinctrl, a node enable and an `alp-uartN` alias
(alp-sdk#3136), and a camera `enable` becomes an `alp,camera-enable` node
(alp-sdk#3137). Each test fails against the unported code. Needs an alp-sdk
checkout (`ALP_SDK_ROOT`); skips without one.
"""

from __future__ import annotations

import pytest

from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="ALP_SDK_ROOT is not set -- emit tests need a real alp-sdk checkout"
)

META = SDK / "metadata" if SDK else None
CORE = "m55_hp"


@pytest.fixture
def emit(bound_sdk_root):  # noqa: F811 -- the fixture binds the planner root first
    from tan.planner.zephyr_board import ZephyrBoardEmitError, emit_zephyr_board

    return emit_zephyr_board, ZephyrBoardEmitError


def _emit(emit, uart: dict, sku: str = "E1M-AEN801", core: str = CORE,
          extra: dict | None = None) -> tuple[str, str]:
    routes = {"buses": [{"e1m": "E1M_UART0", "macro": "X_CONSOLE"},
                        {"e1m": "E1M_UART1", "macro": "X_UART1", **uart}],
              **(extra or {})}
    files = emit[0](sku, core, META, routes)
    pin = next(v for k, v in files.items() if k.endswith("-pinctrl.dtsi"))
    dts = next(v for k, v in files.items() if k.endswith(".dts"))
    return pin, dts


def test_uart3_flow_control_pinctrl_and_node(emit) -> None:
    pin, dts = _emit(emit, {"rts_pad": "A19", "cts_pad": "AB2"})
    group = pin.split("pinctrl_uart3: pinctrl_uart3 {")[1].split("\n\t};")[0]
    for macro in ("PIN_P1_2__UART3_RX_A", "PIN_P1_3__UART3_TX_A",
                  "PIN_P7_3__UART3_RTS_B", "PIN_P5_4__UART3_CTS_A"):
        assert f"pinmux = <{macro}>;" in group
    # RX and CTS are inputs; TX and RTS are not.
    for macro, is_input in (("UART3_RX_A", True), ("UART3_TX_A", False),
                            ("UART3_RTS_B", False), ("UART3_CTS_A", True)):
        body = group.split(macro)[1].split("};")[0]
        assert ("input-enable;" in body) is is_input, macro
    node = dts.split("&uart3 {")[1].split("};")[0]
    assert 'status = "okay";' in node
    assert "pinctrl-0 = <&pinctrl_uart3>;" in node
    assert "hw-flow-control;" in node
    assert "alp-uart1 = &uart3;" in dts


def test_uart3_without_flow_control_has_no_rts_cts(emit) -> None:
    pin, dts = _emit(emit, {})
    assert "UART3_RTS" not in pin and "UART3_CTS" not in pin
    assert "hw-flow-control" not in dts
    assert "alp-uart1 = &uart3;" in dts


@pytest.mark.parametrize("sku,core", [
    ("E1M-AEN801", "m55_he"), ("E1M-AEN803", "m55_hp"), ("E1M-AEN803", "m55_he")])
def test_other_skus_and_cores(emit, sku: str, core: str) -> None:
    pin, dts = _emit(emit, {"rts_pad": "A19", "cts_pad": "AB2"}, sku, core)
    assert "pinmux = <PIN_P7_3__UART3_RTS_B>;" in pin
    assert "hw-flow-control;" in dts and "alp-uart1 = &uart3;" in dts


def test_console_only_routes_emit_no_uart3(emit) -> None:
    files = emit[0](
        "E1M-AEN801", CORE, META,
        {"buses": [{"e1m": "E1M_UART0", "macro": "X_CONSOLE"}]})
    for name, text in files.items():
        assert "pinctrl_uart3" not in text and "alp-uart1" not in text, name


def test_console_only_routes_leave_output_unchanged(emit) -> None:
    plain = emit[0]("E1M-AEN801", CORE, META)
    routed = emit[0](
        "E1M-AEN801", CORE, META,
        {"buses": [{"e1m": "E1M_UART0", "macro": "X_CONSOLE"}]})
    assert plain == routed


def test_pad_without_uart_alternate_is_refused(emit) -> None:
    with pytest.raises(emit[1], match="uart-flow-control.yaml"):
        _emit(emit, {"rts_pad": "A3", "cts_pad": "AB2"})


@pytest.mark.parametrize("uart,extra,msg", [
    ({"rts_pad": "A19", "cts_pad": "AB2"},
     {"can": [{"e1m": "E1M_CAN0", "macro": "X_CAN"}]}, "already used by route E1M_CAN0"),
    ({"rts_pad": "A19", "cts_pad": "AB2"},
     {"i2s": [{"e1m": "E1M_PDM1", "macro": "X_PDM"}]}, "already used by route E1M_PDM1"),
    ({"rts_pad": "A19", "cts_pad": "AB2"},
     {"gpio": [{"e1m": "E1M_GPIO_PWM6", "macro": "X_G"}]}, None),
    ({"rts_pad": "A19", "cts_pad": "A19"}, None, "both 'A19'"),
    ({"rts_pad": "A19"}, None, "both rts_pad and cts_pad"),
    ({"cts_pad": "AB2"}, None, "both rts_pad and cts_pad"),
])
def test_bad_flow_control_routes_are_refused(emit, uart, extra, msg) -> None:
    if msg is None:
        _emit(emit, uart, extra=extra)       # unrelated pad: accepted
        return
    with pytest.raises(emit[1], match=msg):
        _emit(emit, uart, extra=extra)


def test_gpio_on_the_rts_pad_is_refused(emit) -> None:
    # A19 is CAN_STBY; AB2 is PDM_D1 -- a PDM1 or GPIO route on AB2 clashes.
    with pytest.raises(emit[1], match="AB2"):
        _emit(emit, {"rts_pad": "A19", "cts_pad": "AB2"},
              extra={"i2s": [{"e1m": "E1M_PDM1", "macro": "X"}]})


def test_e1m_x_uart_is_refused_on_aen(emit) -> None:
    with pytest.raises(emit[1], match="E1M-X"):
        emit[0]("E1M-AEN801", CORE, META,
                          {"buses": [{"e1m": "E1M_X_UART1", "macro": "X"}]})


# --- camera `enable` (alp-sdk#3137) --------------------------------------------

OV9281 = "innomaker_cam_ov9281"


def _enable_board(tmp_path, **connector):
    import yaml

    doc = {
        "name": "mine", "som": {"sku": "E1M-AEN803"},
        "cores": {"a32_cluster": {"os": "off"}, "m55_he": {"app": "./src"}},
        "populated": {},
        "e1m_routes": {
            "buses": [{"e1m": "E1M_I2C1", "macro": "MY_I2C"}],
            "gpio": [{"e1m": "E1M_GPIO_IO5", "macro": "MY_CAM_EN", "active_low": True}]},
        "camera_connectors": {"CAM0": {
            "refdes": "J1", "csi": "E1M_CSI0", "lanes": 2, "i2c": "MY_I2C",
            "zephyr_shields": ["e1m_evk_rpi_csi"], **connector}},
        "cameras": [{"connector": "CAM0", "module": OV9281}],
    }
    path = tmp_path / "board.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def _enable_dts(path):
    from tan.planner import load_board_yaml
    from tan.planner.cameras import zephyr_camera_enable_dts

    project = load_board_yaml(path)
    return zephyr_camera_enable_dts(project, project.cores["m55_he"])


def _validator_stderr(path):
    from tan.core.board_validator_run import run_board_validator

    return run_board_validator(str(path), SDK).stderr


def test_enable_emits_pin_polarity_and_default_delay(bound_sdk_root, tmp_path):  # noqa: F811
    dts = _enable_dts(_enable_board(tmp_path, enable="MY_CAM_EN"))
    assert 'compatible = "alp,camera-enable";' in dts
    # IO5 = Alif pad P7.4 (aen/from-alif.tsv) -> gpio7 pin 4; route is active_low.
    assert "enable-gpios = <&gpio7 4 GPIO_ACTIVE_LOW>;" in dts
    assert "delay-ms = <100>;" in dts
    assert "pinmux = <PIN_P7_4__GPIO>;" in dts


def test_enable_delay_ms_overrides_default_and_no_enable_emits_nothing(bound_sdk_root, tmp_path):  # noqa: F811
    assert "delay-ms = <250>;" in _enable_dts(
        _enable_board(tmp_path, enable="MY_CAM_EN", enable_delay_ms=250))
    (tmp_path / "plain").mkdir()
    assert _enable_dts(_enable_board(tmp_path / "plain")) == ""


def test_validator_rejects_a_bad_camera_enable(bound_sdk_root, tmp_path):  # noqa: F811
    assert "enable_delay_ms" in _validator_stderr(_enable_board(tmp_path, enable_delay_ms=50))
    sel = _enable_board(tmp_path, enable="MY_CAM_EN", select=[{"gpio": "MY_CAM_EN", "value": 0}])
    assert "also a `select` gpio" in _validator_stderr(sel)
