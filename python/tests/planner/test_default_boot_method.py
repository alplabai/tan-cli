# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1696: `tan flash` and the planner agree on what a `boot:` block without a method means.
Real-SDK-gated: `tan.planner` needs a bound alp-sdk checkout."""
from __future__ import annotations

import pytest

from tan.commands import flash_start_guard
from tan.core.start_table import DEFAULT_BOOT_METHOD
from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(SDK is None, reason="tan.planner needs a bound alp-sdk checkout")


def test_the_default_method_is_that_of_the_planner():
    from tan.planner import secure

    assert secure._FAMILY_BOOT_METHOD_DEFAULTS["alif-ensemble"] == DEFAULT_BOOT_METHOD
    assert flash_start_guard.selects_mcuboot({"boot": {"swap_algorithm": "move"}})
