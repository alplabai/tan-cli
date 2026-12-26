# SPDX-License-Identifier: Apache-2.0
"""alp-sdk v0.19.0-rc3 -> d844ebbf (tan-cli#1791): `peripherals:` names the USB
role, `usb_host` or `usb_device` (alp-sdk#3308)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="ALP_SDK_ROOT is not set -- tan.planner needs a bound alp-sdk checkout"
)

BOARD = """
som:
  sku: E1M-AEN401
preset: e1m-evk
cores:
  m55_hp:
    os: zephyr
    app: ./src
    peripherals: [{peripheral}]
diagnostics:
  log_level: info
  modules:
    usb_device: debug
"""


def _alp_conf(tmp_path: Path, peripheral: str) -> list[str]:
    from tan.planner import load_board_yaml
    from tan.planner.kconfig import _slice_alp_conf

    (tmp_path / "src").mkdir()
    board = tmp_path / "board.yaml"
    board.write_text(BOARD.format(peripheral=peripheral), encoding="utf-8")
    project = load_board_yaml(board)
    return _slice_alp_conf(project, project.cores["m55_hp"]).splitlines()


def test_usb_device_selects_the_current_stack_and_its_log_level(tmp_path):
    conf = _alp_conf(tmp_path, "usb_device")

    assert "CONFIG_USB_DEVICE_STACK_NEXT=y" in conf
    assert "CONFIG_USBD_LOG_LEVEL_DBG=y" in conf
    assert "CONFIG_USB_HOST_STACK=y" not in conf


def test_usb_host_selects_only_the_host_stack(tmp_path):
    conf = _alp_conf(tmp_path, "usb_host")

    assert "CONFIG_USB_HOST_STACK=y" in conf
    assert "CONFIG_USB_DEVICE_STACK_NEXT=y" not in conf
    # The device log level has nothing to act on, so it stays a comment.
    assert "CONFIG_USBD_LOG_LEVEL_DBG=y" not in conf
    assert any(line.startswith("# CONFIG_USBD_LOG_LEVEL_DBG=y (") for line in conf)
