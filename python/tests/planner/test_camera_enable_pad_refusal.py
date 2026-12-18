# SPDX-License-Identifier: Apache-2.0
"""`camera_enable_pad_problems` surfaces the build's enable-pad refusal as
ALP-B003 text (tan-cli#1593). Pure: synthetic metadata, runs on every CI leg."""

from __future__ import annotations

from tests.planner._baremetal_support import bound_sdk_root  # noqa: F401  (binds a root for the tan.planner imports)


def test_enable_pad_refusal_surfaces_as_alp_b003_text(tmp_path):
    from tan.core.board_validator import PlannerFacts, camera_enable_pad_problems
    from tan.planner import camera_enable

    aen = tmp_path / "metadata" / "e1m_modules" / "aen"
    aen.mkdir(parents=True)
    # header row + IO5 terminating off the Alif (no `P<port>.<pin>`)
    (aen / "from-alif.tsv").write_text("h\th\th\th\nx\tIO5\tx\t-\n")
    facts = PlannerFacts(repo_root=tmp_path, camera_enable=camera_enable)
    conn = {"CAM0": {"enable": "EN"}}
    routes = {"gpio": [{"macro": "EN", "e1m": "E1M_GPIO_IO5"}]}
    cams = [{"connector": "CAM0"}]

    msgs = camera_enable_pad_problems(
        conn, routes, {"silicon": "alif:ensemble:e8"},
        {"som": {"sku": "E1M-AEN801"}}, cams, facts=facts)
    assert len(msgs) == 1 and "camera_connectors.CAM0.enable: `EN`" in msgs[0]
    assert "not an Alif-owned pad" in msgs[0]
    # a non-AEN SoM is not checked at all
    assert camera_enable_pad_problems(
        conn, routes, {"silicon": "x"}, {"som": {"sku": "E1M-V2N101"}}, cams,
        facts=facts) == []
