# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1640 / #1693: the SW-DP ID a `--ram` run expects, and the RAM-run wording of a
DPIDR-preflight refusal. Pure; no J-Link. What is repeated after a failure is tested with
the module that decides it (`test_jlink_session.py`)."""
from __future__ import annotations

import pytest

from tan.core import ram_preflight as rp


@pytest.mark.parametrize(
    ("manifest", "silicon", "expected"),
    [
        ("0x0BE12477", "alif:ensemble:e8", ("0x0BE12477", "manifest")),  # the build decides
        (None, "alif:ensemble:e8", ("0x4C013477", "part")),
        ("", "Alif:Ensemble:E8", ("0x4C013477", "part")),
        (None, "alif:ensemble:e7", (None, "measured")),  # the ID was measured on the E8 only
        (None, "alif:ensemble:e4", (None, "measured")),
        (None, "renesas:rzv2n:n44", (None, "measured")),
        (None, None, (None, "measured")),
    ],
)
def test_the_expected_sw_dp_id(manifest, silicon, expected):
    assert rp.expected_dpidr(manifest, silicon) == expected


@pytest.mark.parametrize(
    ("env", "wrapped"),
    [
        ({}, False),
        ({"TAN_JLINK_WRAPPER": "/opt/bench/bin/JLinkExe"}, True),
        ({"JLINK_RUN_PLACE": "e1m-aen-evk-01"}, True),
        ({"TAN_JLINK_WRAPPER": "", "JLINK_RUN_PLACE": ""}, False),
    ],
)
def test_the_wrapper_is_detected(env, wrapped):
    assert rp.wrapper_in_use(env) is wrapped


def test_flow_d_wording_is_unchanged():
    words = rp.flow_d_wording("alif_mram_jlink", writes_mram=True)
    assert (words.prefix, words.verb, words.onto) == ("alif_mram_jlink: ", "write MRAM", "write MRAM to")
    assert words.selection.startswith("Check the probe selection (flash_args.jlink_serial)")
    assert "CLONED serial" in words.wrong_board
    assert rp.flow_d_wording("other", writes_mram=False).verb == "write"


@pytest.mark.parametrize(
    ("kw", "must", "must_not"),
    [
        ({"probe_usb_path": "3-4.2", "probe_serial": None, "manifest_serial": "000603000869"},
         "USB port 3-4.2 (--probe-usb-path)", "jlink_serial"),
        ({"probe_usb_path": None, "probe_serial": "123", "manifest_serial": "000603000869"},
         "serial 123 (--probe-serial)", "flash_args.jlink_serial"),
        ({"probe_usb_path": None, "probe_serial": None, "manifest_serial": "000603000869"},
         "serial 000603000869 (flash_args.jlink_serial)", "--probe-serial"),
        ({"probe_usb_path": None, "probe_serial": None, "manifest_serial": None},
         "No probe was selected", "jlink_serial is unset the script"),
    ],
)
def test_ram_run_wording_names_the_selector_in_use(kw, must, must_not):
    words = rp.ram_run_wording(**kw)
    assert words.prefix == ""
    assert "MRAM" not in words.verb + words.onto
    assert "RAM" in words.verb
    assert must in words.selection
    assert must_not not in words.selection
    assert "MRAM" not in words.selection + words.wrong_board
