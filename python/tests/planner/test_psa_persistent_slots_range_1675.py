# SPDX-License-Identifier: Apache-2.0
"""tan refuses `security.psa.persistent_slots` outside 1..65535 whatever range
the bound SDK's board.schema.json allows (tan-cli#1675).

alp-sdk releases up to v0.19.0-rc1 have `"minimum": 0` and no maximum there, so
the value is set on the loaded project here, past the schema. That makes the
test hold on an old and on a new SDK alike.
"""

from __future__ import annotations

import pytest

from tests.planner._bound_sdk_fixture import SDK, _bound_sdk  # noqa: F401

pytestmark = pytest.mark.skipif(SDK is None, reason="ALP_SDK_ROOT is not set")

_BOARD = """\
name: psa-slots
som:
  sku: E1M-AEN301
{libraries}cores:
  m55_he:
    os: zephyr
    app: ./m55_he
security:
  psa:
    persistent_slots: 16
"""
_MBEDTLS = "libraries:\n  - name: mbedtls\n    cores: [m55_he]\n"


def _validate_with(tmp_path, value: int, libraries: str = _MBEDTLS) -> None:
    from tan.planner import load_board_yaml
    from tan.planner.validate import _validate_consistency

    path = tmp_path / "board.yaml"
    path.write_text(_BOARD.format(libraries=libraries), encoding="utf-8")
    project = load_board_yaml(path)
    project.security["psa"]["persistent_slots"] = value
    _validate_consistency(project)


# Without mbedtls the older "nothing builds PSA Crypto" refusal would also
# fire, so its advice must not hide the range.
@pytest.mark.parametrize("libraries", [_MBEDTLS, ""])
@pytest.mark.parametrize("value", [-1, 0, 65536])
def test_a_value_outside_the_range_is_refused(tmp_path, value, libraries) -> None:
    from tan.planner import OrchestratorError

    with pytest.raises(OrchestratorError) as err:
        _validate_with(tmp_path, value, libraries)
    assert (f"`security.psa.persistent_slots: {value}` is outside 1..65535"
            in str(err.value))


@pytest.mark.parametrize("value", [1, 16, 65535])
def test_a_value_inside_the_range_is_accepted(tmp_path, value) -> None:
    _validate_with(tmp_path, value)
