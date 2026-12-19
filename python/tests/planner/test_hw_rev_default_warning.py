# SPDX-License-Identifier: Apache-2.0
"""The omitted-`som.hw_rev` warning (alp-sdk#3155 item 2, tan-cli#1600).

When board.yaml names no `som.hw_rev:` and the SoM family has more than one
buildable revision, `load_board_yaml` prints a warning to stderr naming the
revision the build resolved to and the buildable ones. It is a warning only:
the build output is unchanged, and it never reaches stdout, so an `--emit` to
stdout and a `--format json` envelope stay byte-identical.

Ported from alp-sdk `tests/scripts/test_hw_rev_default_warning.py` at
`65b7c5a64`. The helper cases are hermetic (a synthetic `hw-revisions.yaml`);
the `load_board_yaml` and `tan validate --format json` cases need a bound
alp-sdk checkout and skip without one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.conftest import sdk_root

# `bound_sdk_root` is a pytest fixture, imported for its side effect -- see
# `tests/planner/_baremetal_support.py`.
from tests.planner._baremetal_support import bound_sdk_root  # noqa: F401

SDK = sdk_root()

needs_sdk = pytest.mark.skipif(
    SDK is None,
    reason="set ALP_SDK_ROOT to an alp-sdk checkout for the load_board_yaml cases",
)

_PREFIX = (
    "alp-sdk: WARNING: board.yaml does not set som.hw_rev, so this build targets"
)


@pytest.fixture
def loader(bound_sdk_root, monkeypatch):
    """`tan.planner.loader` with the once-per-process memory reset."""
    from tan.planner import loader as _loader

    monkeypatch.setattr(_loader, "_HW_REV_DEFAULT_WARNED", set())
    return _loader


def _family(tmp_path: Path, revisions: dict[str, str]) -> Path:
    family_dir = tmp_path / "meta" / "e1m_modules" / "aen"
    family_dir.mkdir(parents=True)
    body = "family: aen\nhw_revisions:\n" + "".join(
        f"  {key}:\n    status: {status}\n" for key, status in revisions.items()
    )
    (family_dir / "hw-revisions.yaml").write_text(body, encoding="utf-8")
    return tmp_path / "meta"


def _warn(loader, meta: Path, declared, resolved) -> None:
    loader._warn_hw_rev_defaulted(
        meta, sku="E1M-AEN801", declared_hw_rev=declared, resolved_hw_rev=resolved
    )


# --------------------------------------------------------------------------
# The helper, hermetic
# --------------------------------------------------------------------------


def test_warns_when_hw_rev_is_omitted_and_several_revisions_build(
    tmp_path, loader, capsys
):
    meta = _family(tmp_path, {"r1": "production", "r2": "production", "r3": "reserved"})
    _warn(loader, meta, None, "r2")
    out, err = capsys.readouterr()
    assert out == ""
    assert err == (
        f"{_PREFIX} E1M-AEN801's default hardware revision 'r2'. The aen family "
        "has more than one buildable revision (r1, r2). Set `som.hw_rev:` in "
        "board.yaml to the revision of your module (for example `hw_rev: r2`) "
        "so a later SDK that changes the default cannot retarget this build.\n"
    )


def test_silent_when_hw_rev_is_given(tmp_path, loader, capsys):
    meta = _family(tmp_path, {"r1": "production", "r2": "production"})
    _warn(loader, meta, "r2", "r2")
    _warn(loader, meta, "r1", "r1")
    assert capsys.readouterr() == ("", "")


def test_silent_when_only_one_revision_is_buildable(tmp_path, loader, capsys):
    meta = _family(tmp_path, {"r1": "reserved", "r2": "production", "r3": "tbd"})
    _warn(loader, meta, None, "r2")
    assert capsys.readouterr() == ("", "")


def test_silent_when_nothing_resolved(tmp_path, loader, capsys):
    meta = _family(tmp_path, {"r1": "production", "r2": "production"})
    _warn(loader, meta, None, None)
    assert capsys.readouterr() == ("", "")


def test_buildable_revisions_are_listed_in_numeric_order(tmp_path, loader, capsys):
    meta = _family(tmp_path, {"r10": "preview", "r2": "production"})
    _warn(loader, meta, None, "r2")
    assert "(r2, r10)" in capsys.readouterr().err


def test_the_warning_prints_once_per_process(tmp_path, loader, capsys):
    meta = _family(tmp_path, {"r1": "production", "r2": "production"})
    _warn(loader, meta, None, "r2")
    _warn(loader, meta, None, "r2")
    assert capsys.readouterr().err.count("WARNING") == 1


# --------------------------------------------------------------------------
# Through load_board_yaml, against a bound alp-sdk
# --------------------------------------------------------------------------


def _board(tmp_path: Path, hw_rev: str | None, name: str = "board.yaml") -> Path:
    rev = f"\n  hw_rev: {hw_rev}" if hw_rev else ""
    path = tmp_path / name
    path.write_text(
        textwrap.dedent("""\
            som:
              sku: E1M-AEN801{rev}
            preset: e1m-evk
            cores:
              m55_hp:
                app: .
            """).format(rev=rev),
        encoding="utf-8",
    )
    return path


@needs_sdk
def test_load_board_yaml_warns_when_hw_rev_is_omitted(tmp_path, loader, capsys):
    from tan.planner import load_board_yaml

    project = load_board_yaml(_board(tmp_path, None), metadata_root=SDK / "metadata")
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(_PREFIX)
    assert "E1M-AEN801's default hardware revision 'r2'" in err
    assert "(r1, r2)" in err
    assert project.hw_rev == "r2"


@needs_sdk
def test_load_board_yaml_is_silent_when_hw_rev_is_given(tmp_path, loader, capsys):
    from tan.planner import load_board_yaml

    meta = SDK / "metadata"
    load_board_yaml(_board(tmp_path, "r2"), metadata_root=meta)
    load_board_yaml(_board(tmp_path, "r1", "board-r1.yaml"), metadata_root=meta)
    assert capsys.readouterr() == ("", "")


@needs_sdk
def test_load_board_yaml_is_silent_when_only_one_revision_is_buildable(
    tmp_path, loader, capsys
):
    from tan.planner import load_board_yaml

    meta = tmp_path / "metadata"
    shutil.copytree(SDK / "metadata", meta)
    revs = meta / "e1m_modules" / "aen" / "hw-revisions.yaml"
    text = revs.read_text(encoding="utf-8")
    r1_production = (
        '  r1:\n    min_sdk_version: "0.3.0"\n'
        "    max_sdk_version: ~\n    status: production\n"
    )
    assert r1_production in text
    revs.write_text(
        text.replace(
            r1_production, r1_production.replace("status: production", "status: reserved")
        ),
        encoding="utf-8",
    )

    project = load_board_yaml(_board(tmp_path, None), metadata_root=meta)
    assert project.hw_rev == "r2"
    assert capsys.readouterr() == ("", "")


@needs_sdk
def test_the_warning_changes_nothing_about_the_build(tmp_path, loader, capsys):
    from tan.planner import load_board_yaml
    from tan.planner.kconfig import _slice_alp_conf

    meta = SDK / "metadata"
    omitted = load_board_yaml(_board(tmp_path, None), metadata_root=meta)
    explicit = load_board_yaml(_board(tmp_path, "r2", "board-r2.yaml"), metadata_root=meta)
    assert omitted.hw_rev == explicit.hw_rev == "r2"
    assert _slice_alp_conf(omitted, omitted.cores["m55_hp"]) == _slice_alp_conf(
        explicit, explicit.cores["m55_hp"]
    )
    capsys.readouterr()


@needs_sdk
def test_the_warning_stays_out_of_the_json_envelope(tmp_path):
    """`tan validate --format json` loads the board in-process: the warning
    reaches stderr and stdout is the envelope alone."""
    board = _board(tmp_path, None)
    env = {k: v for k, v in os.environ.items() if k != "TAN_VALIDATE_ENGINE"}
    proc = subprocess.run(
        [sys.executable, "-m", "tan", "validate", "--board-yaml", str(board),
         "--sdk-root", str(SDK), "--format", "json"],
        capture_output=True, text=True, encoding="utf-8", env=env,
        cwd=Path(__file__).resolve().parents[2], check=False,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    envelope = json.loads(proc.stdout)
    assert envelope["command"] == "validate"
    assert "WARNING" not in proc.stdout
    assert _PREFIX in proc.stderr
