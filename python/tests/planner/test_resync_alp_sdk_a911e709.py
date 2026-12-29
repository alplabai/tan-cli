# SPDX-License-Identifier: Apache-2.0
"""alp-sdk 76da4ef2 -> a911e709 (tan-cli#1820): the CAN-FD channels of one
controller share one Linux devicetree node, and one core must own them all
(alp-sdk#3327). Ported from alp-sdk
`tests/scripts/test_gen_linux_ownership_dt.py`.

The cases set `linux_enable` and the pin function codes themselves, so they do
not depend on which alp-sdk version is bound."""

from __future__ import annotations

import copy
import json

import pytest

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="ALP_SDK_ROOT is not set -- tan.planner needs a bound alp-sdk checkout"
)


def _inputs():
    """The V2N metadata with both CAN-FD channels enabled for Linux."""
    from tan.planner.linux_ownership import load_supervisor_links
    from tan.planner.ownership import load_ownership_doc

    root = SDK / "metadata"
    doc = copy.deepcopy(load_ownership_doc(root, "v2n"))
    for inst in ("e1m_can0", "e1m_can1"):
        doc["assignable"][inst]["linux_enable"] = True
        doc["assignable"][inst]["linux_evidence"] = "test"
    soc = json.loads(
        (root / "socs" / "renesas" / "rzv2n" / "n44.json").read_text(encoding="utf-8"))
    for n in (2, 3):
        soc["linux_dt"][f"CANFD{n}"]["pinmux"] = {f"CANFD{n}_CTX{n}": 5, f"CANFD{n}_CRX{n}": 5}
    return doc, soc, load_supervisor_links(root, "v2n")


def test_both_can_channels_share_one_node_with_both_pin_groups():
    from tan.planner.linux_ownership import render

    text, _ = render(*_inputs())

    # Two `&canfd` overrides would leave only the last pinctrl-0.
    assert text.count("pinctrl-0 = <&e1m_can") == 1
    assert "pinctrl-0 = <&e1m_can0_pins>, <&e1m_can1_pins>;" in text
    for pin in (4, 5, 6, 7):
        assert f"RZV2N_PORT_PINMUX(8, {pin}, 5)" in text
    for channel in (2, 3):
        assert f'channel{channel} {{\n\t\tstatus = "okay";' in text
        assert f'channel{channel} {{\n\t\tstatus = "disabled";' not in text
    assert 'alp,e1m-can-netdev = "can1", "can0";' in text


@pytest.mark.parametrize("m33_bus", ["e1m_can0", "e1m_can1"])
def test_a_can_controller_split_between_cores_is_refused(m33_bus):
    from tan.planner.linux_ownership import GenError, render
    from tan.planner.ownership import resolve_ownership

    doc, soc, links = _inputs()
    own = {**resolve_ownership(doc), m33_bus: "m33"}

    with pytest.raises(GenError, match=rf"{m33_bus}: owned by m33.*&canfd.*one core must own"):
        render(doc, soc, links, own)


def test_a_can_controller_wholly_on_the_m33_is_disabled():
    from tan.planner.linux_ownership import render
    from tan.planner.ownership import resolve_ownership

    doc, soc, links = _inputs()
    own = {**resolve_ownership(doc), "e1m_can0": "m33", "e1m_can1": "m33"}

    text, _ = render(doc, soc, links, own)

    assert '&canfd {\n\tstatus = "disabled";' in text
    assert "e1m_can0_pins" not in text
