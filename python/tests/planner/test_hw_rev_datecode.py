# SPDX-License-Identifier: Apache-2.0
"""Per-revision `board_datecode` (alp-sdk#3155 item 4, tan-cli#1600).

E1M-AEN R3 is a different PCB (board 2641-R3) from R2 (2626-R2), so one
family-wide datecode cannot name both. A `hw_revisions.<rN>` entry may carry
its own `board_datecode:`, which wins over the family value for that revision
only. alp-sdk resolves it in `scripts/board_designator.py`; tan hand-ports
that into `tan/planner/sdk_compat.py`, which both build-side surfaces
(`CONFIG_ALP_SDK_SOM_HW_REV`, `ALP_HW_BUILD_SOM_HW_REV`) read. Before the
port, tan read only the family value, so a revision with its own datecode
would have built firmware that disagrees with what alp-sdk's
`program_eeprom.py` writes into the module EEPROM.

Ported from alp-sdk `tests/scripts/test_hw_rev_datecode.py` at `65b7c5a64`.
Not ported: the schema cases (the schema is alp-sdk's) and the EEPROM
programmer runs (alp-sdk tools tan does not ship). The resolver cases are
hermetic; the end-to-end cases need a bound alp-sdk checkout and skip
without one.
"""

from __future__ import annotations

import re
import shutil
import textwrap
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

# A family table where r3 is a different PCB: its own datecode overrides the
# family one.
TABLE = {
    "family": "aen",
    "display_name": "E1M-AEN (Alif Ensemble)",
    "board_datecode": "2626",
    "hw_revisions": {
        "r2": {"status": "production"},
        "r3": {"status": "preview", "board_datecode": "2641"},
    },
}


# --------------------------------------------------------------------------
# The resolver
# --------------------------------------------------------------------------


def test_per_revision_datecode_wins_over_the_family_value(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.board_datecode(TABLE, "r3") == "2641"
    assert sdk_compat.board_designator(TABLE, "r3") == "2641-r3"


def test_a_revision_without_its_own_datecode_falls_back_to_the_family(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.board_datecode(TABLE, "r2") == "2626"
    assert sdk_compat.board_designator(TABLE, "r2") == "2626-r2"


def test_no_datecode_anywhere_leaves_the_bare_key(bound_sdk_root):
    from tan.planner import sdk_compat

    table = {"hw_revisions": {"r1": {"status": "production"}}}
    assert sdk_compat.board_datecode(table, "r1") is None
    assert sdk_compat.board_designator(table, "r1") == "r1"
    assert sdk_compat.board_designator(None, "r1") == "r1"
    assert sdk_compat.board_designator(TABLE, None) is None


def test_an_unknown_revision_falls_back_to_the_family(bound_sdk_root):
    from tan.planner import sdk_compat

    assert sdk_compat.board_designator(TABLE, "r9") == "2626-r9"


# --------------------------------------------------------------------------
# The build side, hermetic: `--emit hw-info-h` reads the override
# --------------------------------------------------------------------------


def test_hw_info_h_composes_the_per_revision_datecode(tmp_path, bound_sdk_root):
    family_dir = tmp_path / "e1m_modules" / "aen"
    family_dir.mkdir(parents=True)
    (family_dir / "hw-revisions.yaml").write_text(yaml.safe_dump(TABLE), encoding="utf-8")
    from tan.planner.project_emit.hw_info import _emit_hw_info_h

    r3 = _emit_hw_info_h(
        {"som": {"sku": "E1M-AEN801", "hw_rev": "r3"}}, {}, None, metadata_root=tmp_path
    )
    r2 = _emit_hw_info_h(
        {"som": {"sku": "E1M-AEN801", "hw_rev": "r2"}}, {}, None, metadata_root=tmp_path
    )
    assert 'ALP_HW_BUILD_SOM_HW_REV      "2641-r3"' in r3
    assert 'ALP_HW_BUILD_SOM_HW_REV      "2626-r2"' in r2


# --------------------------------------------------------------------------
# End to end against a bound alp-sdk: board.yaml -> Kconfig + hw_info header
# --------------------------------------------------------------------------


def _metadata_with_r3_override(tmp_path: Path) -> Path:
    """A copy of the bound metadata tree with aen r3 made buildable and given
    its own datecode (no in-tree revision carries one yet)."""
    root = tmp_path / "metadata"
    shutil.copytree(SDK / "metadata", root)
    revs = root / "e1m_modules" / "aen" / "hw-revisions.yaml"
    text = revs.read_text(encoding="utf-8")
    reserved_r3 = (
        "  r3:\n    min_sdk_version: ~\n    max_sdk_version: ~\n    status: reserved\n"
    )
    assert reserved_r3 in text
    text = text.replace(
        reserved_r3,
        "  r3:\n    min_sdk_version: ~\n    max_sdk_version: ~\n"
        '    status: preview\n    board_datecode: "2641"\n',
    )
    revs.write_text(text, encoding="utf-8")
    return root


def _board(tmp_path: Path, hw_rev: str) -> Path:
    path = tmp_path / f"board-{hw_rev}.yaml"
    path.write_text(
        textwrap.dedent(f"""\
            som:
              sku: E1M-AEN801
              hw_rev: {hw_rev}
            preset: e1m-evk
            cores:
              m55_hp:
                app: .
            """),
        encoding="utf-8",
    )
    return path


def _build_side(board: Path, meta: Path) -> tuple[str, str]:
    from tan.planner import load_board_yaml
    from tan.planner.buildplan import _slice_hw_info_h
    from tan.planner.kconfig import _slice_alp_conf

    project = load_board_yaml(board, metadata_root=meta)
    slice_ = project.cores["m55_hp"]
    return _slice_alp_conf(project, slice_), _slice_hw_info_h(project, slice_)


@needs_sdk
def test_override_reaches_both_build_side_surfaces(tmp_path, bound_sdk_root):
    meta = _metadata_with_r3_override(tmp_path)
    conf, header = _build_side(_board(tmp_path, "r3"), meta)
    assert 'CONFIG_ALP_SDK_SOM_HW_REV="2641-r3"' in conf
    assert re.search(r'ALP_HW_BUILD_SOM_HW_REV\s+"2641-r3"', header)


@needs_sdk
def test_a_revision_without_an_override_still_composes_the_family_datecode(
    tmp_path, bound_sdk_root
):
    meta = _metadata_with_r3_override(tmp_path)
    conf, header = _build_side(_board(tmp_path, "r2"), meta)
    assert 'CONFIG_ALP_SDK_SOM_HW_REV="2626-r2"' in conf
    assert re.search(r'ALP_HW_BUILD_SOM_HW_REV\s+"2626-r2"', header)


# The composed strings already provisioned into shipped modules' EEPROMs.
# Pinned as literals: a change here re-identifies every unit in the field.
_SHIPPED_DESIGNATORS = {
    ("aen", "r1"): "2626-r1",
    ("aen", "r2"): "2626-r2",
    ("v2n", "r1"): "2625-r1",
    ("v2n", "r2"): "2625-r2",
    ("v2n-m1", "r1"): "2625-r1",
    ("v2n-m1", "r2"): "2625-r2",
}


@needs_sdk
@pytest.mark.parametrize("family,key", sorted(_SHIPPED_DESIGNATORS))
def test_shipped_revisions_compose_their_provisioned_designator(
    family, key, bound_sdk_root
):
    from tan.planner import sdk_compat

    table = sdk_compat.load_family_table(SDK / "metadata", family)
    assert sdk_compat.board_designator(table, key) == _SHIPPED_DESIGNATORS[(family, key)]
