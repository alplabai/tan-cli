# SPDX-License-Identifier: Apache-2.0
"""`tan generate` validates board.yaml before its first write (tan-cli#1618).

The first half is hermetic and pins the wiring with a stand-in validator. The
second runs the issue's boards against a real alp-sdk checkout (`ALP_SDK_ROOT`)
and holds tan to what that checkout's own `alp_project.py` answers.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import typer
import yaml

from tan.commands import generate_cmd, validate_cmd
from tan.commands.generate_cmd import ALL_EMIT_MODES, generate
from tan.core import board_validator, board_validator_run
from tan.core.board_validator_run import ValidatorRun
from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

CLEAN = ValidatorRun(0, "clean\n", "")
REFUSED = ValidatorRun(
    1,
    "",
    "warning[ALP-B009]: something minor\n"
    "  --> board.yaml:1:1\n"
    "error[ALP-B003]: camera_connectors.CAM0.enable_delay_ms: needs `enable`\n"
    "  --> board.yaml:2:8\n"
    "   = see: docs/diagnostics/ALP-B003.md\n",
)
CRASHED = ValidatorRun(
    1, "", "Traceback (most recent call last):\nKeyError: 'not in this metadata'\n"
)


def _generate(capsys, **kwargs) -> tuple[int, dict]:
    defaults = dict(
        target=None, all_targets=False, core=None, force=False, project=None,
        board_yaml=None, sdk_root=None, output=None, quiet=False,
        non_interactive=False, output_format="json", verbose=False,
    )
    with pytest.raises(typer.Exit) as exit_info:
        generate(**{**defaults, **kwargs})
    return int(exit_info.value.exit_code), json.loads(capsys.readouterr().out.strip())


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A project, a marker-only SDK, a stubbed renderer, and a validator whose
    answer the test sets through `rig.full` / `rig.diagnostics`."""

    class Rig:
        project = tmp_path / "project"
        sdk = tmp_path / "alp-sdk"
        calls: list[str] = []
        full = CLEAN
        diagnostics = CLEAN

    rig = Rig()
    rig.calls = []
    rig.project.mkdir()
    (rig.project / "board.yaml").write_text("som:\n  sku: E1M-AEN801\n", encoding="utf-8")
    (rig.sdk / "scripts").mkdir(parents=True)
    (rig.sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    for catalogue in ("e1m_modules", "boards", "socs"):
        (rig.sdk / "metadata" / catalogue).mkdir(parents=True)
    monkeypatch.chdir(rig.project)
    monkeypatch.delenv(generate_cmd.EXECUTOR_ENV, raising=False)
    emit = generate_cmd.planner_emit
    monkeypatch.setattr(emit, "unavailable", lambda _root: None)
    monkeypatch.setattr(emit, "render", lambda _mode, **_kw: "rendered\n")
    monkeypatch.setattr(emit, "render_tree", lambda _mode, **_kw: {"board.dts": "x\n"})

    def validator(name):
        def run(_board, _sdk):
            rig.calls.append(name)
            answer = getattr(rig, name)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return run

    monkeypatch.setattr(board_validator_run, "run_board_validator", validator("full"))
    monkeypatch.setattr(board_validator_run, "run_board_diagnostics", validator("diagnostics"))
    return rig


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"all_targets": True},
        {"target": "zephyr-board", "core": "m55_hp"},
        {"target": "dts-overlay"},
        {"target": "zephyr-conf", "output": "cmake-build/generated/alp.conf"},
    ],
    ids=["bare", "all", "zephyr-board", "dts-overlay", "output"],
)
def test_a_refused_board_writes_nothing_and_reports_the_validators_diagnostics(
    rig, capsys, kwargs
):
    rig.full = REFUSED
    code, env = _generate(capsys, sdk_root=str(rig.sdk), **kwargs)
    assert code == 2
    assert env["data"] == {"schemaVersion": "1", "targets": [], "written": [], "failed": []}
    # What `tan validate` reports for the same verdict, warnings included, each
    # led by where it is (tan-cli#1626).
    verdict = validate_cmd.analyze_validator_output(REFUSED.status, REFUSED.stderr)
    expected = validate_cmd.verdict_issues(verdict, where="board.yaml")
    assert env["issues"] == [i.as_dict() for i in expected]
    assert [(i["code"], i["severity"]) for i in env["issues"]] == [
        ("validate.schema-violation", "warning"),
        ("validate.schema-violation", "error"),
    ]
    assert env["issues"][1]["message"].startswith(
        "board.yaml:2:8: ALP-B003: camera_connectors.CAM0"
    )
    # Not even the parent directory `--output` would have created.
    assert _files(rig.project) == ["board.yaml"]


def test_a_board_elsewhere_is_named_by_the_path_given(rig, capsys):
    """`path:line:col` a terminal or IDE can open from where tan ran."""
    other = rig.project.parent / "other"
    other.mkdir()
    (other / "my.yaml").write_text("som:\n  sku: E1M-AEN801\n", encoding="utf-8")
    rig.full = REFUSED
    code, env = _generate(capsys, sdk_root=str(rig.sdk), board_yaml="../other/my.yaml")
    assert code == 2
    assert env["issues"][1]["message"].startswith("../other/my.yaml:2:8: ALP-B003")


def test_a_refusal_leaves_the_previous_outputs_alone(rig, capsys):
    assert _generate(capsys, sdk_root=str(rig.sdk))[0] == 0
    before = _files(rig.project)
    rig.full = REFUSED
    assert _generate(capsys, sdk_root=str(rig.sdk))[0] == 2
    assert _files(rig.project) == before


def test_text_mode_prints_the_diagnostics(rig, capsys):
    rig.full = REFUSED
    with pytest.raises(typer.Exit):
        generate(
            target="dts-overlay", all_targets=False, core=None, force=False, project=None,
            board_yaml=None, sdk_root=str(rig.sdk), output=None, quiet=True,
            non_interactive=False, output_format="text", verbose=False,
        )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ALP-B003: camera_connectors.CAM0" in captured.err


def test_one_validation_covers_every_target_of_a_run(rig, capsys):
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert code == 0
    assert rig.calls == ["full"]
    assert len(env["data"]["written"]) == len(ALL_EMIT_MODES)
    assert env["issues"] == []


@pytest.mark.parametrize("target", ["ipc-contract-h", "os-topology"])
def test_the_emits_alp_project_does_not_validate_are_not_gated(rig, capsys, target):
    rig.full = rig.diagnostics = REFUSED
    code, env = _generate(capsys, sdk_root=str(rig.sdk), target=target)
    assert (code, env["issues"], rig.calls) == (0, [], [])


@pytest.mark.parametrize("target", ["carrier-netlist", "composed-route-table"])
def test_the_route_table_emits_are_held_to_the_diagnostics_only(rig, capsys, target):
    """alp_project.py serves both without `load_board_yaml`, so a board only
    that loader refuses still gets its route table."""
    rig.full = REFUSED
    assert _generate(capsys, sdk_root=str(rig.sdk), target=target)[0] == 0
    rig.diagnostics = REFUSED
    assert _generate(capsys, sdk_root=str(rig.sdk), target=target)[0] == 2
    assert rig.calls == ["diagnostics", "diagnostics"]


@pytest.mark.parametrize(
    "crash",
    [CRASHED, RuntimeError("boom"), SystemExit("jsonschema is required")],
    ids=["reported", "raised", "sys-exit"],
)
def test_a_validator_crash_is_a_warning_and_the_run_goes_on(rig, capsys, crash):
    rig.full = crash
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert code == 0
    assert env["ok"] is True
    assert len(env["data"]["written"]) == len(ALL_EMIT_MODES)
    assert [(i["code"], i["severity"]) for i in env["issues"]] == [
        ("generate.board-not-validated", "warning")
    ]
    assert "not a verdict on board.yaml" in env["issues"][0]["message"]


@pytest.mark.parametrize("catalogue", ["e1m_modules", "boards", "socs"])
def test_an_incomplete_sdk_is_not_blamed_on_the_board(rig, capsys, catalogue):
    """Without its catalogue every SKU or `preset:` looks unknown."""
    (rig.sdk / "metadata" / catalogue).rmdir()
    run = dict(sdk_root=str(rig.sdk), target="zephyr-conf")
    # A board that passes anyway was judged: nothing to say.
    assert _generate(capsys, **run)[1]["issues"] == []
    rig.full = REFUSED
    code, env = _generate(capsys, **run)
    assert code == 0
    assert [i["code"] for i in env["issues"]] == ["generate.board-not-validated"]
    assert catalogue in env["issues"][0]["message"]


def test_a_refusal_keeps_the_advisory_about_the_sdk_it_used(rig, capsys):
    rig.full = REFUSED
    (rig.project / ".alp").mkdir()
    (rig.project / ".alp" / "sdk-path").write_text(
        json.dumps({"sdkPath": str(rig.project / "gone")}), encoding="utf-8"
    )
    code, env = _generate(capsys)
    assert code == 2
    assert [i["code"] for i in env["issues"]] == [
        "sdk.project-pin-unresolved",
        "validate.schema-violation",
        "validate.schema-violation",
    ]


def test_validator_warnings_do_not_fail_or_clutter_a_run(rig, capsys):
    rig.full = ValidatorRun(
        0, "clean (1 warning(s))\n", "warning[ALP-B009]: minor\n  --> board.yaml:1:1\n"
    )
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert (code, env["issues"]) == (0, [])


def test_a_hardware_revision_refusal_keeps_its_validate_code(rig, capsys):
    rig.full = ValidatorRun(4, "", "FAIL sdk-compat: hw_rev 'zz' is not known\n")
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert code == 2
    assert [i["code"] for i in env["issues"]] == ["validate.hardware-revision-unknown"]


def test_an_itcm_link_refusal_keeps_its_own_code(rig, capsys):
    """tan-cli#1350's coded refusal comes out of `load_board_yaml`, so the gate
    meets it first."""
    rig.full = ValidatorRun(
        1, "", "FAIL consistency: needs m55_he\n", "build.link-itcm-unsupported"
    )
    code, env = _generate(capsys, sdk_root=str(rig.sdk), target="zephyr-conf")
    assert code == 2
    assert [i["code"] for i in env["issues"]] == ["build.link-itcm-unsupported"]


def test_an_undecodable_board_is_the_files_fault_not_the_sdks(rig, capsys):
    (rig.project / "board.yaml").write_bytes(b"som: {sku: \xff}\n")
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert code == 2
    assert [i["code"] for i in env["issues"]] == ["validate.board-yaml-unreadable"]
    assert rig.calls == []


def test_a_refusal_on_a_skewed_sdk_names_the_way_to_the_sdks_own_validator(rig, capsys):
    rig.full = REFUSED
    (rig.sdk / "scripts" / "validate_board_yaml.py").write_text("# other\n", encoding="utf-8")
    code, env = _generate(capsys, sdk_root=str(rig.sdk))
    assert code == 2
    assert env["issues"][-1]["code"] == "validate.sdk-validator-newer"
    assert "TAN_GENERATE_EXECUTOR=subprocess" in env["issues"][-1]["message"]


def test_the_spawned_engine_is_left_to_the_sdks_own_gate(rig, capsys, monkeypatch):
    monkeypatch.setenv(generate_cmd.EXECUTOR_ENV, "subprocess")
    monkeypatch.setattr(generate_cmd, "_planner_python", lambda *_a, **_k: sys.executable)
    (rig.sdk / "scripts" / "alp_project.py").write_text(
        "import sys, pathlib\n"
        "out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "out.write_text('spawned\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    rig.full = REFUSED
    code, _env = _generate(capsys, sdk_root=str(rig.sdk), target="cmake-args")
    assert (code, rig.calls) == (0, [])


# ───────────────────────── against a real alp-sdk ─────────────────────────

needs_sdk = pytest.mark.skipif(SDK is None, reason="set ALP_SDK_ROOT to a real alp-sdk checkout")


def _camera_board(project: Path, *, enable_pad: str = "E1M_GPIO_IO5", **connector) -> Path:
    project.mkdir(exist_ok=True)
    doc = {
        "name": "mine",
        "som": {"sku": "E1M-AEN803"},
        "cores": {"a32_cluster": {"os": "off"}, "m55_he": {"app": "./src"}},
        "populated": {},
        "e1m_routes": {
            "buses": [{"e1m": "E1M_I2C1", "macro": "MY_I2C"}],
            "gpio": [{"e1m": enable_pad, "macro": "MY_CAM_EN", "active_low": True}],
        },
        "camera_connectors": {"CAM0": {
            "refdes": "J1", "csi": "E1M_CSI0", "lanes": 2, "i2c": "MY_I2C",
            "zephyr_shields": ["e1m_evk_rpi_csi"], **connector,
        }},
        "cameras": [{"connector": "CAM0", "module": "innomaker_cam_ov9281"}],
    }
    path = project / "board.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def _alp_project_status(board: Path, target: str, out: Path) -> int:
    return subprocess.run(
        [sys.executable, str(SDK / "scripts" / "alp_project.py"), "--input", str(board),
         "--emit", target, "--core", "m55_he", "--output", str(out)],
        capture_output=True, check=False, stdin=subprocess.DEVNULL, timeout=300,
    ).returncode


@needs_sdk
@pytest.mark.parametrize("target", ["zephyr-board", "dts-overlay"])
@pytest.mark.parametrize(
    ("connector", "text"),
    [
        ({"enable_delay_ms": 50}, "needs `enable`"),
        ({"enable": "MY_CAM_EN", "select": [{"gpio": "MY_CAM_EN", "value": 0}]},
         "also a `select` gpio"),
        ({"enable": "MY_CAM_EN", "enable_pad": "E1M_GPIO_IO12"}, "not an Alif-owned pad"),
    ],
    ids=["delay-without-enable", "enable-is-a-select", "enable-off-the-alif"],
)
def test_the_boards_from_the_issue_are_refused_as_alp_project_refuses_them(
    bound_sdk_root, tmp_path, monkeypatch, capsys, connector, text, target  # noqa: F811
):
    project = tmp_path / "project"
    board = _camera_board(project, **connector)
    monkeypatch.chdir(project)
    code, env = _generate(capsys, sdk_root=str(SDK), target=target, core="m55_he")
    assert code == 2, env
    assert any(
        i["code"] == "validate.schema-violation" and "ALP-B003" in i["message"]
        and text in i["message"]
        for i in env["issues"]
    ), env["issues"]
    assert _files(project) == ["board.yaml"]
    assert _alp_project_status(board, target, tmp_path / "theirs") != 0


@needs_sdk
@pytest.mark.parametrize("target", [None, "carrier-netlist", "dts-overlay"])
def test_a_wrong_type_that_crashes_a_later_pass_is_still_the_boards_fault(
    bound_sdk_root, tmp_path, monkeypatch, capsys, target  # noqa: F811
):
    """`i2c: [MY_I2C]` is unhashable where the camera pass looks it up."""
    project = tmp_path / "project"
    board = _camera_board(project, i2c=["MY_I2C"])
    monkeypatch.chdir(project)
    code, env = _generate(capsys, sdk_root=str(SDK), target=target)
    assert code == 2, env
    assert {i["code"] for i in env["issues"]} == {"validate.schema-violation"}
    assert "ALP-B004" in env["issues"][0]["message"], env["issues"]
    assert _files(project) == ["board.yaml"]
    assert _alp_project_status(board, "carrier-netlist", tmp_path / "theirs") != 0


@needs_sdk
def test_a_crash_on_a_valid_board_is_never_reported_as_clean(
    bound_sdk_root, tmp_path, monkeypatch, capsys  # noqa: F811
):
    def crash(*_args, **_kwargs):
        raise KeyError("new_field")

    monkeypatch.setattr(board_validator, "_xref_pass", crash)
    project = tmp_path / "project"
    board = _camera_board(project)
    monkeypatch.chdir(project)
    _status, _stderr, result = validate_cmd.run_in_process_engine(str(board), SDK)
    assert result.crashed and result.outcome == "failed"
    code, env = _generate(capsys, sdk_root=str(SDK), target="carrier-netlist")
    assert code == 0
    assert [i["code"] for i in env["issues"]] == ["generate.board-not-validated"]


@needs_sdk
def test_a_board_only_the_loader_refuses_still_gets_its_route_table(
    bound_sdk_root, tmp_path, monkeypatch, capsys  # noqa: F811
):
    """`link: itcm` off the M55-HE passes the diagnostics; `load_board_yaml`
    refuses it, under a code of its own."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "board.yaml").write_text(
        "som:\n  sku: E1M-AEN801\npreset: e1m-evk\n"
        "cores:\n  m55_hp:\n    os: zephyr\n    app: ./src\n"
        "diagnostics:\n  link: itcm\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    code, env = _generate(capsys, sdk_root=str(SDK), target="zephyr-conf")
    assert code == 2, env
    assert [i["code"].startswith("build.link-itcm-") for i in env["issues"]] == [True]
    code, env = _generate(capsys, sdk_root=str(SDK), target="carrier-netlist")
    assert (code, env["issues"]) == (0, [])


@needs_sdk
def test_a_valid_board_generates_what_the_renderer_renders_and_says_nothing(
    bound_sdk_root, tmp_path, monkeypatch, capsys  # noqa: F811
):
    project = tmp_path / "project"
    board = _camera_board(project, enable="MY_CAM_EN")
    monkeypatch.chdir(project)
    code, env = _generate(capsys, sdk_root=str(SDK), target="dts-overlay", core="m55_he")
    assert (code, env["issues"]) == (0, [])
    expected = generate_cmd.planner_emit.render(
        "dts-overlay", sdk_root=SDK, board_yaml=board, core="m55_he"
    )
    written = project / "build" / "generated" / "alp.overlay"
    assert written.read_text(encoding="utf-8") == expected
