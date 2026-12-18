# SPDX-License-Identifier: Apache-2.0
"""alp-sdk#2988 deltas carried by the tan-cli#1593 re-sync: OTA boards pin
every storage offset, the deeper root tokenizes a path, and a failed SoM
memory-map resolve is reported as itself."""

from __future__ import annotations

import pytest

from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

needs_sdk = pytest.mark.skipif(
    SDK is None, reason="needs a real alp-sdk checkout (ALP_SDK_ROOT)")

BASE = ("som:\n  sku: E1M-AEN701\n  hw_rev: r2\n"
        "cores:\n  m55_he:\n    os: zephyr\n    app: ./he\n")


def _load(tmp_path, body: str):
    from tan.planner import load_board_yaml

    path = tmp_path / "board.yaml"
    path.write_text(BASE + body, encoding="utf-8")
    return load_board_yaml(path)


def _ota(provider: str, pin_b: str = "") -> str:
    return (f"ota:\n  provider: {provider}\n  artifact_name: alp-aen-test\n"
            "storage:\n"
            "  - { name: a_data, size_kib: 64, flash_device: mram_main, offset_kib: 0 }\n"
            f"  - {{ name: b_data, size_kib: 64, flash_device: mram_main{pin_b} }}\n")


@needs_sdk
def test_ota_requires_offset_kib_on_every_partition(bound_sdk_root, tmp_path):  # noqa: F811
    from tan.planner.models import OrchestratorError

    with pytest.raises(OrchestratorError, match="offset_kib") as exc:
        _load(tmp_path, _ota("mender"))
    assert "missing on: b_data." in str(exc.value)

    pinned = _load(tmp_path, _ota("mender", ", offset_kib: 64"))
    assert [e.offset_kib for e in pinned.storage] == [0, 64]
    assert any(e.offset_kib is None for e in _load(tmp_path, _ota("none")).storage)


def test_a_path_takes_the_deeper_root_token(bound_sdk_root, tmp_path):  # noqa: F811
    from tan.planner.orchestrator import _tokenize

    project, sdk = tmp_path / "app", tmp_path / "app" / "alp-sdk"
    assert _tokenize(sdk / "zephyr" / "x.conf", project, sdk) == "${SDK_ROOT}/zephyr/x.conf"
    assert _tokenize(project / "src", project, sdk) == "${PROJECT_ROOT}/src"
    # The project inside the SDK (an SDK example): the project is the deeper one.
    assert _tokenize(sdk / "src", sdk, project) == "${PROJECT_ROOT}/src"
    assert _tokenize(project / "a", project, project) == "${PROJECT_ROOT}/a"


@needs_sdk
def test_psa_reports_a_failed_memory_map_resolve(bound_sdk_root, tmp_path, monkeypatch):  # noqa: F811
    from tan.planner import loader
    from tan.planner.models import OrchestratorError

    def broken(*_args):
        raise ValueError("bad region row")

    monkeypatch.setattr(loader, "resolve_memory_map", broken)
    with pytest.raises(OrchestratorError) as exc:
        _load(tmp_path, "security:\n  psa:\n    its_storage: storage\n    tfm: true\n")
    assert "resolving the SoM memory map failed: bad region row" in str(exc.value)
    assert "does not resolve" not in str(exc.value)
