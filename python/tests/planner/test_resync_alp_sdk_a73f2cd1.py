# SPDX-License-Identifier: Apache-2.0
"""alp-sdk f35b289b -> a73f2cd1 (tan-cli#1665): the plan's `${BUILD_ROOT}`
token and `boardYaml` anchor (alp-sdk#3277), and the address width of
`dts-reservations` (alp-sdk#3278)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

pytestmark = pytest.mark.skipif(
    SDK is None, reason="ALP_SDK_ROOT is not set -- emit tests need a real alp-sdk checkout"
)

MULTICORE = "examples/multicore/mproc-mailbox/board.yaml"
SDK_APP = """
som:
  sku: E1M-V2N101
cores:
  a55_cluster:
    os: 'off'
  m33_sm:
    app: alp-stock-shim
"""
ITCM = """
som:
  sku: E1M-AEN801
preset: e1m-evk
cores:
  a32_cluster:
    os: 'off'
  m55_hp:
    os: 'off'
  m55_he:
    os: zephyr
    app: ./src
diagnostics:
  link: itcm
"""
IPC = """
som:
  sku: {sku}
cores:
  {linux}:
    os: yocto
    app: ./linux
    image: alp-image-edge
  {rtos}:
    os: zephyr
    app: ./src
ipc:
  - kind: rpmsg
    endpoints: [{linux}, {rtos}]
    carve_out_kb: 64
    name: alp_default_rpmsg
"""


def _write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "CMakeLists.txt").write_text("project(app C)\n", encoding="utf-8")
    board = tmp_path / "board.yaml"
    board.write_text(body, encoding="utf-8")
    return board


def _emit(board: Path, build_root: Path = Path("build")) -> dict:
    from tan.planner import load_board_yaml
    from tan.planner.buildplan import emit_build_plan

    return json.loads(emit_build_plan(
        load_board_yaml(board), board_yaml=board, build_root=build_root))


def _args(plan: dict) -> list[str]:
    return [a for s in plan["slices"] if s["command"] for a in s["command"]["args"]]


def _assert_only_build_root_paths(plan: dict) -> None:
    """Every generated file is named by `${BUILD_ROOT}`, and the plan carries it."""
    text = json.dumps(plan)
    assert not re.search(r"\$\{PROJECT_ROOT\}/" + re.escape(plan["buildRoot"]) + r"[/\";]", text)
    carried = {a["path"] for a in plan["sharedArtefacts"]}
    for s in plan["slices"]:
        carried |= {a["path"] for a in s["configArtefacts"]}
    named = [r for a in _args(plan) for r in re.findall(r"\$\{BUILD_ROOT\}/([^;>]+)", a)]
    assert named
    assert {f"{plan['buildRoot']}/{r}" for r in named} <= carried


def test_sysbuild_and_multicore_plans_name_generated_files_by_build_root() -> None:
    for board in ("examples/connectivity/iot-fleet-ota/board.yaml", MULTICORE):
        _assert_only_build_root_paths(_emit(SDK / board))


def test_the_tan_only_itcm_files_use_the_token_too(tmp_path: Path) -> None:
    """`diagnostics.link: itcm` is not upstream: a `${PROJECT_ROOT}/build` path
    left in it would make every such plan a refused mixed one."""
    plan = _emit(_write(tmp_path, ITCM))
    assert any("alp-link-itcm.conf" in a for a in _args(plan))
    _assert_only_build_root_paths(plan)


@pytest.mark.parametrize("spelling", ["absolute", "dotted", "nested"])
def test_build_root_inside_the_project_is_written_relative(tmp_path: Path, spelling: str) -> None:
    board = _write(tmp_path, SDK_APP)
    root = tmp_path.resolve()
    given, want = {
        "absolute": (root / "build", "build"),
        "dotted": (Path("..") / root.name / "build", "build"),
        "nested": (Path("out/x/../build"), "out/build"),
    }[spelling]
    plan = _emit(board, given)
    assert plan["buildRoot"] == want
    assert plan["slices"][0]["buildDir"] == f"{want}/m33_sm-zephyr"
    _assert_only_build_root_paths(plan)


def test_build_root_under_the_sdk_only_uses_no_build_root_token() -> None:
    plan = _emit(SDK / MULTICORE, SDK / "build")
    assert "${BUILD_ROOT}" not in json.dumps(plan)
    assert "-DEXTRA_CONF_FILE=${SDK_ROOT}/build/m55_hp-zephyr/alp.conf" in _args(plan)


@pytest.mark.parametrize("given", ["../out", "build/../../out"])
def test_relative_build_root_outside_project_and_sdk_is_refused(
    tmp_path: Path, given: str
) -> None:
    from tan.planner import OrchestratorError

    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(OrchestratorError, match="outside both"):
        _emit(_write(project, SDK_APP), Path(given))


def test_board_yaml_is_anchored_on_the_project(tmp_path: Path, monkeypatch) -> None:
    board = _write(tmp_path, SDK_APP).rename(tmp_path / "board-v2n.yaml")
    monkeypatch.chdir(tmp_path / "src")
    for given in (board, Path("../board-v2n.yaml")):
        assert _emit(given)["boardYaml"] == "${PROJECT_ROOT}/board-v2n.yaml"


def _reservations(tmp_path: Path, sku: str, linux: str, rtos: str, base: int) -> str:
    """`dts-reservations` with a made-up RAM region both cores can reach, as
    the AEN preset has none."""
    from tan.planner import load_board_yaml
    from tan.planner.headers import emit_dts_reservations

    project = load_board_yaml(_write(tmp_path, IPC.format(sku=sku, linux=linux, rtos=rtos)))
    project.som_preset = {
        **project.som_preset,
        "memory_map": [{
            "name": "test_shared_ram", "base": base, "size_kib": 64,
            "accessible_from": [linux, rtos], "cacheable": False,
            "write_authority": "customer_runtime",
        }],
    }
    return emit_dts_reservations(project)


def test_a32_linux_uses_one_cell(tmp_path: Path) -> None:
    out = _reservations(tmp_path, "E1M-AEN801", "a32_cluster", "m55_hp", 0x02100000)
    assert "#address-cells = <1>;" in out and "#size-cells = <1>;" in out
    assert "reg = <0x02100000 0x00010000>;" in out


def test_a55_linux_keeps_two_cells(tmp_path: Path) -> None:
    out = _reservations(tmp_path, "E1M-V2N101", "a55_cluster", "m33_sm", 0x60000000)
    assert "#address-cells = <2>;" in out and "#size-cells = <2>;" in out
    assert "reg = <0x0 0x60000000 0x0 0x00010000>;" in out


def test_a32_carve_out_may_end_at_4_gib_but_not_pass_it(tmp_path: Path) -> None:
    from tan.planner import OrchestratorError

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    out = _reservations(tmp_path / "a", "E1M-AEN801", "a32_cluster", "m55_hp", 0xFFFF0000)
    assert "reg = <0xffff0000 0x00010000>;" in out
    with pytest.raises(OrchestratorError, match="32-bit address space"):
        _reservations(tmp_path / "b", "E1M-AEN801", "a32_cluster", "m55_hp", 0x1_0000_0000)
