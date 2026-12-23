# SPDX-License-Identifier: Apache-2.0
"""alp-sdk a73f2cd1 -> 10bf23b1 (tan-cli#1631): every generated AEN
`Kconfig.defconfig` sets the I2C input clock to 100 MHz (alp-sdk#3274).

`i2c_dw` calculates SCL from `CONFIG_I2C_DW_CLOCK_SPEED`; with its own default
of 32 the bus ran about three times too fast."""

from __future__ import annotations

import pytest

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="ALP_SDK_ROOT is not set -- tan.planner needs a bound alp-sdk checkout"
)


@pytest.mark.parametrize("dir_name, role, part", [
    ("alp_e1m_aen801_m55_hp", "hp", "E8"),
    ("alp_e1m_aen801_m55_he", "he", "E8"),
    ("alp_e1m_aen803_m55_he", "he", "E8"),
    ("alp_e1m_aen401_m55_hp", "hp", "E4"),
])
def test_every_aen_board_sets_the_i2c_input_clock(dir_name, role, part):
    from tan.planner.zephyr_board import _aen_kconfig_defconfig

    text = _aen_kconfig_defconfig(dir_name, role, part)

    assert text.count("configdefault I2C_DW_CLOCK_SPEED\n\tdefault 100\n") == 1
    # Inside the board's own guard, so no other board gets this value.
    start = text.index(f"if BOARD_{dir_name.upper()}\n")
    end = text.index(f"endif # BOARD_{dir_name.upper()}")
    assert start < text.index("configdefault I2C_DW_CLOCK_SPEED") < end
