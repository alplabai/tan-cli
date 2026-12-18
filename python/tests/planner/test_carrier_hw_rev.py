# SPDX-License-Identifier: Apache-2.0
"""The carrier `hw_rev:` in board.yaml applies everywhere (alp-sdk#3163,
tan-cli#1601).

A board.yaml's top-level `hw_rev:` names the carrier revision (the 2641-R3
E1M EVK is `hw_rev: r3` on `preset: e1m-evk`). Its `route_overrides:` /
`route_removals:` used to reach only a build that hand-added
`-DALP_E1M_EVK_HW_REV_R3`; every other surface saw the base routes. Now the
planner defines the selector for every backend (Zephyr `CONFIG_COMPILER_OPT`,
baremetal `-D`, Yocto `ALP_SDK_BOARD_HW_REV_DEFINE`), and the composed route
table, the carrier netlist, the DTS overlay and the `pins:` check apply the
revision's routes. The default revision, and any revision without route
changes, emit byte-identical output.

Ported from alp-sdk `tests/scripts/test_emit_snapshot_hw_rev.py` at
`3dd74f6e0` (alp-sdk#3165). The helper cases are hermetic. The end-to-end
cases need a bound alp-sdk checkout and skip without one; the golden cases
also need the `hwrev-*` emit snapshots, which alp-sdk carries from
`3dd74f6e0` on, and skip on an older checkout.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.conftest import sdk_root

# `bound_sdk_root` is a pytest fixture, imported for its side effect -- see
# `tests/planner/_baremetal_support.py`.
from tests.planner._baremetal_support import bound_sdk_root  # noqa: F401

SDK = sdk_root()

needs_sdk = pytest.mark.skipif(
    SDK is None,
    reason="set ALP_SDK_ROOT to an alp-sdk checkout for the end-to-end cases",
)

DEFINE = "ALP_E1M_EVK_HW_REV_R3"

BOARD = {
    "name": "E1M-EVK",
    "default_hw_rev": "r2",
    "e1m_routes": {
        "gpio": [
            {"e1m": "E1M_GPIO_IO2", "macro": "EVK_PIN_LED_RED"},
            {"e1m": "E1M_GPIO_IO3", "macro": "EVK_PIN_LED_GREEN"},
            {"e1m": "E1M_GPIO_IO4", "macro": "EVK_PIN_ENCODER_SW"},
        ],
    },
    "hw_revisions": {
        "r2": {"status": "production"},
        "r3": {
            "status": "preview",
            "route_overrides": {
                "gpio": [{"e1m": "E1M_GPIO_IO7", "macro": "EVK_PIN_LED_RED"}],
                "pwm": [{"e1m": "E1M_PWM0", "macro": "EVK_PWM_LED_RED"}],
            },
            "route_removals": ["EVK_PIN_ENCODER_SW"],
        },
        "r4": {"status": "reserved"},
    },
}


# --------------------------------------------------------------------------
# The gen_board_header hand-port, hermetic
# --------------------------------------------------------------------------


def test_a_route_changing_revision_gets_its_selector(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.board_rev_selector(BOARD, "r3") == DEFINE


def test_the_default_and_route_identical_revisions_get_none(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.board_rev_selector(BOARD, "r2") is None
    assert sdk_compat.board_rev_selector(BOARD, "r4") is None
    assert sdk_compat.board_rev_selector(BOARD, "r9") is None
    assert sdk_compat.board_rev_selector(BOARD, None) is None
    assert sdk_compat.board_rev_selector(None, "r3") is None
    assert sdk_compat.board_rev_selector({**BOARD, "name": None}, "r3") is None


def test_a_dashed_rev_key_maps_to_a_c_identifier(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.rev_selector_define("E1M-EVK", "r3-a") == "ALP_E1M_EVK_HW_REV_R3_A"
    # The generated header keys its block on the board SLUG; both spell alike.
    assert sdk_compat.rev_selector_define("e1m_evk", "r3") == DEFINE


def test_revision_routes_apply_overrides_and_removals_in_yaml_order(bound_sdk_root):
    from tan.planner import sdk_compat

    routes = sdk_compat.board_rev_routes(BOARD, "r3")
    assert list(routes) == ["gpio", "pwm"]
    assert routes["gpio"] == [
        {"e1m": "E1M_GPIO_IO7", "macro": "EVK_PIN_LED_RED"},
        {"e1m": "E1M_GPIO_IO3", "macro": "EVK_PIN_LED_GREEN"},
    ]
    assert routes["pwm"] == [{"e1m": "E1M_PWM0", "macro": "EVK_PWM_LED_RED"}]


def test_revision_routes_are_the_base_routes_without_a_route_change(bound_sdk_root):
    from tan.planner import sdk_compat

    for rev in ("r2", "r4", "r9", None):
        assert sdk_compat.board_rev_routes(BOARD, rev) is BOARD["e1m_routes"]


class _Project:
    board_preset = BOARD

    def __init__(self, board_hw_rev):
        self.board_hw_rev = board_hw_rev


def test_the_planner_define_reads_the_resolved_carrier_rev(bound_sdk_root):
    from tan.planner.slugs import _board_hw_rev_define

    assert _board_hw_rev_define(_Project("r3")) == DEFINE
    assert _board_hw_rev_define(_Project("r2")) is None


_HEADER = """\
#define EVK_PIN_LED_RED     ALP_E1M_GPIO_IO2
#define EVK_PIN_LED_GREEN   ALP_E1M_GPIO_IO3
#define EVK_PIN_ENCODER_SW  ALP_E1M_GPIO_IO4

#ifdef ALP_E1M_EVK_HW_REV_R3
#undef EVK_PIN_LED_RED
#define EVK_PIN_LED_RED     ALP_E1M_GPIO_IO7
#undef EVK_PIN_ENCODER_SW
#endif

#ifdef ALP_E1M_EVK_HW_REV_R5
#undef EVK_PIN_LED_GREEN
#endif
"""


def test_the_dts_header_parse_applies_only_the_selected_revision(tmp_path, bound_sdk_root):
    from tan.planner.project_emit.dts import _parse_board_macros

    header = tmp_path / "alp_e1m_evk_routes.h"
    header.write_text(_HEADER, encoding="utf-8")
    base = _parse_board_macros(header)
    assert base["GPIO_IO"] == [
        ("EVK_PIN_LED_RED", 2), ("EVK_PIN_LED_GREEN", 3), ("EVK_PIN_ENCODER_SW", 4)]
    r3 = _parse_board_macros(header, DEFINE)
    # Assigned in place: the moved macro keeps its base position.
    assert r3["GPIO_IO"] == [("EVK_PIN_LED_RED", 7), ("EVK_PIN_LED_GREEN", 3)]


def test_the_dts_overlay_reads_the_carrier_rev_from_either_project_shape(bound_sdk_root):
    from tan.planner.project_emit.dts import _board_rev_define

    assert _board_rev_define({"board": {"hw_rev": "r3"}}, BOARD) == DEFINE
    assert _board_rev_define({"hw_rev": "r3"}, BOARD) == DEFINE
    assert _board_rev_define({}, BOARD) is None
    assert _board_rev_define({}, {**BOARD, "default_hw_rev": "r3"}) == DEFINE


def test_the_route_table_refuses_an_unknown_or_unbuildable_carrier_rev(bound_sdk_root):
    from tan.planner.models import OrchestratorError
    from tan.planner.project_emit.bom_netlist import _check_carrier_hw_rev

    _check_carrier_hw_rev(BOARD, "r3")
    _check_carrier_hw_rev({"name": "X"}, "r9")  # no table: not judged
    with pytest.raises(OrchestratorError, match="'r9'"):
        _check_carrier_hw_rev(BOARD, "r9")
    with pytest.raises(OrchestratorError, match="'r4'"):
        _check_carrier_hw_rev(BOARD, "r4")


# --------------------------------------------------------------------------
# End to end against a bound alp-sdk (e1m-evk r3 is in tree from `a70eec741`)
# --------------------------------------------------------------------------


def _board_yaml(tmp_path: Path, carrier_rev: str | None, extra: str = "",
                cores: str = "  m55_hp:\n    app: ./src\n    peripherals: []\n") -> Path:
    rev = f"hw_rev: {carrier_rev}\n" if carrier_rev else ""
    path = tmp_path / f"board-{carrier_rev}.yaml"
    path.write_text(
        "som:\n  sku: E1M-AEN801\n  hw_rev: r2\npreset: e1m-evk\n"
        f"{rev}cores:\n{cores}{extra}",
        encoding="utf-8",
    )
    return path


def _evk_preset() -> dict:
    return yaml.safe_load((SDK / "metadata" / "boards" / "e1m-evk.yaml")
                          .read_text(encoding="utf-8"))


def _evk_r3_changes() -> tuple[dict[str, str], set[str]]:
    """({macro: e1m} from r3 `route_overrides:`, r3 `route_removals:`)."""
    rev = _evk_preset()["hw_revisions"]["r3"]
    overrides = {e["macro"]: e["e1m"]
                 for entries in (rev.get("route_overrides") or {}).values()
                 for e in entries}
    return overrides, set(rev.get("route_removals") or [])


def _evk_base_pad(macro: str) -> str:
    routes = _evk_preset()["e1m_routes"]
    return next(e["e1m"] for entries in routes.values() for e in entries
                if e["macro"] == macro)


@needs_sdk
def test_carrier_r3_defines_the_selector_for_every_backend(tmp_path, bound_sdk_root):
    """Declaring `hw_rev: r3` is enough: the Zephyr alp.conf, the plain-CMake
    args and the Yocto local.conf all carry the macro the generated routes
    header keys its r3 block on."""
    from tan.planner import load_board_yaml
    from tan.planner.kconfig import _slice_alp_conf, _slice_cmake_args, _slice_local_conf

    header = SDK / "include" / "alp" / "boards" / "alp_e1m_evk_routes.h"
    assert f"#ifdef {DEFINE}" in header.read_text(encoding="utf-8")

    r3 = load_board_yaml(_board_yaml(tmp_path, "r3"))
    assert r3.board_hw_rev == "r3"
    slice_ = r3.cores["m55_hp"]
    assert f'CONFIG_COMPILER_OPT="-DALP_BOARD_E1M_EVK -D{DEFINE}"' in _slice_alp_conf(r3, slice_)
    assert f"-D{DEFINE}" in _slice_cmake_args(r3, slice_).splitlines()

    r2 = load_board_yaml(_board_yaml(tmp_path, None))
    assert "HW_REV_" not in _slice_cmake_args(r2, r2.cores["m55_hp"])
    assert "_HW_REV_R" not in _slice_alp_conf(r2, r2.cores["m55_hp"])

    yocto = load_board_yaml(_board_yaml(
        tmp_path, "r3",
        cores="  a32_cluster:\n    os: yocto\n    image: alp-image-edge\n"))
    out = _slice_local_conf(yocto, yocto.cores["a32_cluster"])
    assert f'ALP_SDK_BOARD_HW_REV_DEFINE ?= "{DEFINE}"' in out


def _r3_moved_pins() -> list[tuple[str, str, str]]:
    """(macro, r2 pad, r3 pad) for every r3 override that moves a pad."""
    if SDK is None:
        return []
    overrides, _ = _evk_r3_changes()
    return [(m, _evk_base_pad(m), e1m) for m, e1m in overrides.items()
            if _evk_base_pad(m) != e1m]


@needs_sdk
@pytest.mark.parametrize("macro,r2_pad,r3_pad", _r3_moved_pins())
def test_carrier_r3_pins_follow_the_r3_routes(tmp_path, bound_sdk_root, macro, r2_pad, r3_pad):
    """`pins:` is checked against the carrier revision's routes: on r3 the
    r3 pad passes and the stale r2 pad is refused."""
    from tan.planner import load_board_yaml
    from tan.planner.models import OrchestratorError

    def pins(pad: str) -> str:
        return f"pins:\n  - {{ e1m: {pad}, macro: {macro} }}\n"

    assert load_board_yaml(_board_yaml(tmp_path, "r3", pins(r3_pad))).board_hw_rev == "r3"
    with pytest.raises(OrchestratorError, match=macro):
        load_board_yaml(_board_yaml(tmp_path, "r3", pins(r2_pad)))


@needs_sdk
def test_carrier_r3_pins_refuse_a_removed_macro(tmp_path, bound_sdk_root):
    from tan.planner import load_board_yaml
    from tan.planner.models import OrchestratorError

    _, removals = _evk_r3_changes()
    assert removals, "e1m-evk r3 removes no route"
    for macro in sorted(removals):
        pad = _evk_base_pad(macro)
        board = _board_yaml(tmp_path, "r3", f"pins:\n  - {{ e1m: {pad}, macro: {macro} }}\n")
        with pytest.raises(OrchestratorError,
                           match=rf"pins\[0\]\.e1m: {pad}` is not in the resolved board"):
            load_board_yaml(board)


@needs_sdk
def test_carrier_r3_route_table_differs_from_r2_at_exactly_the_r3_macros(tmp_path):
    import json

    from tan import planner_emit

    def rows(rev: str | None) -> dict[str, dict]:
        text = planner_emit.render("composed-route-table", sdk_root=SDK,
                                   board_yaml=_board_yaml(tmp_path, rev))
        return {r["board_macro"]: r for r in json.loads(text)["routes"]
                if r.get("board_macro")}

    overrides, removals = _evk_r3_changes()
    r2, r3 = rows(None), rows("r3")
    assert set(r2) - set(r3) == removals
    assert set(r3) - set(r2) == set()
    assert {m for m in r3 if r3[m] != r2[m]} == set(overrides)
    for macro, e1m in overrides.items():
        assert r3[macro]["e1m"] == e1m


@needs_sdk
def test_carrier_r3_dts_overlay_reads_the_r3_header_block(tmp_path):
    """The default carrier revision renders the base header routes, byte for
    byte as with no `hw_rev:`; r3 renders its own `#ifdef` block's."""
    from tan import planner_emit

    def overlay(rev: str | None) -> str:
        return planner_emit.render("dts-overlay", sdk_root=SDK,
                                   board_yaml=_board_yaml(tmp_path, rev))

    base = overlay(None)
    assert overlay("r2") == base
    assert overlay("r3") != base


@needs_sdk
def test_the_route_table_refuses_an_unknown_carrier_revision(tmp_path):
    from tan import planner_emit
    from tan.planner.models import OrchestratorError

    with pytest.raises(OrchestratorError, match="'r9'"):
        planner_emit.render("composed-route-table", sdk_root=SDK,
                            board_yaml=_board_yaml(tmp_path, "r9"))


#: alp-sdk's `check_emit_snapshots.py` `hwrev-*` cases (`3dd74f6e0`):
#: (snapshot id, fixture board directory, emit mode).
_GOLDENS = [
    *[(f"hwrev-{b}.composed-route-table", b, "composed-route-table")
      for b in ("aen301-r2", "aen401-r2", "aen501-r2", "aen601-r2", "aen701-r2",
                "aen801-r2", "aen803-r2", "aen801-r1")],
    *[(f"hwrev-evk-r3.{m}", "evk-r3", m)
      for m in ("composed-route-table", "carrier-netlist", "dts-overlay", "zephyr-conf")],
]


@needs_sdk
@pytest.mark.parametrize("snap_id,board,mode", _GOLDENS)
def test_tan_renders_the_sdk_hw_rev_goldens(snap_id, board, mode):
    """Byte-identical to alp-sdk's own golden for the same fixture."""
    from tan import planner_emit

    snaps = SDK / "tests" / "fixtures" / "emit-snapshots"
    golden = snaps / f"{snap_id}.snap"
    if not golden.is_file():
        pytest.skip(f"{golden.name} not in this checkout (alp-sdk carries it from 3dd74f6e0)")
    text = planner_emit.render(mode, sdk_root=SDK,
                               board_yaml=snaps / "boards" / board / "board.yaml")
    assert text == golden.read_bytes().decode("utf-8")
