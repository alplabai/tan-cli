# SPDX-License-Identifier: Apache-2.0
"""`tan build` validates board.yaml before it plans (tan-cli#1626).

The first half is hermetic: a stand-in validator, planner and dispatch pin the
wiring. The second runs the issue's boards against a real alp-sdk checkout
(`ALP_SDK_ROOT`) and holds `tan build` to what `tan validate` reports.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

from tan import planner_root
from tan.commands import build_cmd, flash_cmd, validate_cmd
from tan.commands.build_cmd import build
from tan.commands.run_cmd import run
from tan.commands.validate_cmd import validate
from tan.core import board_validator, board_validator_run
from tan.core.board_validator_run import ValidatorRun
from tests.commands.test_generate_validation import CLEAN, CRASHED, REFUSED, _camera_board, _files
from tests.planner._baremetal_support import SDK, bound_sdk_root  # noqa: F401

PLAN = {
    "schemaVersion": 1, "generatedBy": "alp_orchestrate", "boardYaml": "board.yaml",
    "sku": "E1M-AEN801", "buildRoot": "build", "slices": [], "warnings": [],
    "sharedArtefacts": [{"path": "build/shared.h", "contents": "x\n"}],
}

_APP = typer.Typer(add_completion=False)
for _name, _fn in (("build", build), ("run", run), ("validate", validate)):
    _APP.command(_name)(_fn)


def _tan(*argv: str) -> tuple[int, dict]:
    result = CliRunner().invoke(_APP, [*argv, "--format", "json"])
    return result.exit_code, json.loads(result.stdout)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A project, a marker-only SDK, and a validator whose answer the test sets
    through `rig.verdict`. `rig.calls` is the order things ran in."""

    class Rig:
        project = tmp_path / "project"
        sdk = tmp_path / "alp-sdk"
        verdict = CLEAN
        plan_error = None

        def tan(self, *argv):
            return _tan(*argv, "--sdk-root", str(self.sdk))

    rig = Rig()
    rig.calls = []
    rig.project.mkdir()
    (rig.project / "board.yaml").write_text("som:\n  sku: E1M-AEN801\n", encoding="utf-8")
    (rig.sdk / "scripts").mkdir(parents=True)
    (rig.sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    for name in ("e1m_modules", "boards", "socs", "schemas"):
        (rig.sdk / "metadata" / name).mkdir(parents=True)
    (rig.sdk / "metadata" / "schemas" / "board.schema.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(rig.project)

    def validator(_board, _sdk):
        rig.calls.append("validate")
        if isinstance(rig.verdict, BaseException):
            raise rig.verdict
        return rig.verdict

    def emit(_mode, **_kwargs):
        rig.calls.append("plan")
        if rig.plan_error is not None:
            raise rig.plan_error
        return json.dumps(PLAN)

    def dispatch(*_args, **_kwargs):
        rig.calls.append("dispatch")
        return [], []

    monkeypatch.setattr(board_validator_run, "run_board_validator", validator)
    monkeypatch.setattr(planner_root, "emit", emit)
    monkeypatch.setattr(build_cmd, "_dispatch", dispatch)
    return rig


@pytest.mark.parametrize(
    "argv",
    [
        ["build"],
        ["build", "--materialise"],
        ["build", "--execute"],
        ["build", "--native", "--pristine"],
        ["build", "-D", "CONFIG_X=y"],
        ["build", "--build-root", "elsewhere"],
        ["run"],
        ["run", "--flash", "--confirm"],
    ],
    ids=" ".join,
)
def test_a_refused_board_runs_nothing_and_reports_the_validators_diagnostics(
    rig, monkeypatch, argv
):
    monkeypatch.setattr(flash_cmd, "_run", lambda **_kw: pytest.fail("flashed a refused board"))
    rig.verdict = REFUSED
    code, env = rig.tan(*argv)
    assert code == env["exitCode"] == 2
    assert env["ok"] is False
    # The shape every other coded build refusal has.
    assert env["data"] is None
    # Exactly what `tan validate` reports for the same verdict, warnings included.
    verdict = validate_cmd.analyze_validator_output(REFUSED.status, REFUSED.stderr)
    assert env["issues"] == [i.as_dict() for i in validate_cmd.verdict_issues(verdict)]
    assert rig.calls == ["validate"]
    assert _files(rig.project) == ["board.yaml"]


def test_a_refusal_leaves_the_previous_build_alone(rig):
    assert rig.tan("build", "--materialise")[0] == 0
    before = _files(rig.project)
    assert "build/shared.h" in before
    rig.verdict = REFUSED
    assert rig.tan("build", "--pristine")[0] == 2
    assert _files(rig.project) == before


def test_text_mode_prints_the_diagnostics(rig):
    rig.verdict = REFUSED
    result = CliRunner().invoke(_APP, ["build", "--sdk-root", str(rig.sdk)])
    assert (result.exit_code, result.stdout) == (2, "")
    assert "ALP-B003: camera_connectors.CAM0" in result.stderr


@pytest.mark.parametrize(
    ("argv", "ran"),
    [
        (["build", "--materialise"], ["validate", "plan"]),
        (["build"], ["validate", "plan", "dispatch"]),
    ],
    ids=["materialise", "native"],
)
def test_a_good_board_is_validated_once_and_its_warnings_stay_with_validate(rig, argv, ran):
    rig.verdict = ValidatorRun(
        0, "clean (1 warning(s))\n", "warning[ALP-B009]: minor\n  --> board.yaml:1:1\n"
    )
    code, env = rig.tan(*argv)
    assert (code, env["issues"], rig.calls) == (0, [], ran)


@pytest.mark.parametrize("flags", [[], ["--materialise"], ["--execute"]], ids=" ".join)
def test_a_ready_plan_is_not_judged_by_the_board_beside_it(rig, flags):
    rig.verdict = REFUSED
    (rig.project / "plan.json").write_text(json.dumps(PLAN), encoding="utf-8")
    code, env = rig.tan("build", "--plan-from", "plan.json", *flags)
    assert (code, env["issues"]) == (0, [])
    assert "validate" not in rig.calls


def test_a_plain_zephyr_build_has_no_board_to_judge(rig, monkeypatch):
    monkeypatch.setattr(build_cmd, "_plain_core_id", lambda *_a: None)
    monkeypatch.setattr(
        build_cmd, "plain_zephyr_plan", lambda *_a, **_k: json.dumps(PLAN)
    )
    rig.verdict = REFUSED
    (rig.project / "board.yaml").unlink()
    code, env = rig.tan("build", "--board", "native_sim")
    assert (code, env["issues"], rig.calls) == (0, [], ["dispatch"])


@pytest.mark.parametrize("argv", [["build"], ["build", "--materialise"], ["run"]], ids=" ".join)
@pytest.mark.parametrize(
    "crash",
    [CRASHED, RuntimeError("boom"), SystemExit("jsonschema is required")],
    ids=["reported", "raised", "sys-exit"],
)
def test_a_validator_crash_is_a_warning_and_the_build_goes_on(rig, crash, argv):
    rig.verdict = crash
    code, env = rig.tan(*argv)
    assert (code, env["ok"]) == (0, True)
    assert "build/shared.h" in _files(rig.project)
    assert [(i["code"], i["severity"]) for i in env["issues"]] == [
        ("build.board-not-validated", "warning")
    ]
    assert "not a verdict on board.yaml" in env["issues"][0]["message"]


@pytest.mark.parametrize("catalogue", ["e1m_modules", "boards", "socs"])
def test_an_incomplete_sdk_is_not_blamed_on_the_board(rig, catalogue):
    (rig.sdk / "metadata" / catalogue).rmdir()
    rig.verdict = REFUSED
    code, env = rig.tan("build", "--materialise")
    assert code == 0
    assert [i["code"] for i in env["issues"]] == ["build.board-not-validated"]
    assert catalogue in env["issues"][0]["message"]


def test_a_planner_that_fails_on_the_same_sdk_keeps_its_answer_and_the_warning(rig):
    rig.verdict = CRASHED
    rig.plan_error = KeyError("not in this metadata")
    code, env = rig.tan("build")
    assert code == 1
    assert [i["code"] for i in env["issues"]] == [
        "build.plan-unavailable", "build.board-not-validated",
    ]


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (ValidatorRun(4, "", "FAIL sdk-compat: hw_rev 'zz' is not known\n"),
         "validate.hardware-revision-unknown"),
        (ValidatorRun(1, "", "FAIL consistency: needs m55_he\n", "build.link-itcm-unsupported"),
         "build.link-itcm-unsupported"),
    ],
    ids=["hw-rev", "link-itcm"],
)
def test_a_refusal_with_a_code_of_its_own_keeps_it(rig, verdict, expected):
    rig.verdict = verdict
    code, env = rig.tan("build")
    assert code == 2
    assert [i["code"] for i in env["issues"]] == [expected]


def test_setup_refusals_come_before_the_verdict(rig):
    """No file to judge, or no alp-sdk to judge it with: not the board's fault."""
    rig.verdict = REFUSED
    rig.plan_error = FileNotFoundError("gone.yaml")
    code, env = rig.tan("build", "--board-yaml", "gone.yaml")
    assert (code, [i["code"] for i in env["issues"]]) == (1, ["build.plan-unavailable"])
    (rig.sdk / "metadata" / "schemas" / "board.schema.json").unlink()
    code, env = rig.tan("build")
    assert (code, [i["code"] for i in env["issues"]]) == (1, ["build.plan-unavailable"])
    assert "validate" not in rig.calls


def test_an_undecodable_board_is_the_files_fault(rig):
    (rig.project / "board.yaml").write_bytes(b"som: {sku: \xff}\n")
    code, env = rig.tan("build")
    assert code == 2
    assert [i["code"] for i in env["issues"]] == ["validate.board-yaml-unreadable"]
    assert rig.calls == []


def test_a_refusal_on_a_skewed_sdk_points_at_tan_validate(rig):
    """`tan build` has no engine switch, so it must not offer one."""
    rig.verdict = REFUSED
    (rig.sdk / "scripts" / "validate_board_yaml.py").write_text("# other\n", encoding="utf-8")
    _code, env = rig.tan("build")
    assert env["issues"][-1]["code"] == "validate.sdk-validator-newer"
    assert "run `tan validate` with TAN_VALIDATE_ENGINE=subprocess" in env["issues"][-1]["message"]


# ───────────────────────── against a real alp-sdk ─────────────────────────

needs_sdk = pytest.mark.skipif(SDK is None, reason="set ALP_SDK_ROOT to a real alp-sdk checkout")


@needs_sdk
@pytest.mark.parametrize(
    "argv", [["build"], ["build", "--materialise"], ["run"]], ids=" ".join
)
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
def test_the_boards_from_the_issue_are_refused_as_tan_validate_refuses_them(
    bound_sdk_root, tmp_path, monkeypatch, connector, text, argv  # noqa: F811
):
    project = tmp_path / "project"
    _camera_board(project, **connector)
    monkeypatch.chdir(project)
    code, env = _tan(*argv, "--sdk-root", str(SDK))
    assert (code, env["data"]) == (2, None), env
    assert any("ALP-B003" in i["message"] and text in i["message"] for i in env["issues"])
    assert _files(project) == ["board.yaml"]
    code, verdict = _tan("validate", "--sdk-root", str(SDK))
    assert code == 2

    # The skew advisory, if this checkout draws one, names each command's own way out.
    def findings(document):
        return [i for i in document["issues"] if i["code"] != "validate.sdk-validator-newer"]

    assert findings(env) == findings(verdict)


@pytest.fixture
def any_host_python(monkeypatch):
    """`build.host-python-unsuitable` is about the machine (no `west` there)."""
    monkeypatch.setattr(build_cmd, "_host_python_issues", lambda *_a: [])


@needs_sdk
def test_a_valid_board_still_materialises_and_says_nothing(
    bound_sdk_root, any_host_python, tmp_path, monkeypatch  # noqa: F811
):
    project = tmp_path / "project"
    _camera_board(project, enable="MY_CAM_EN")
    monkeypatch.chdir(project)
    code, env = _tan("build", "--materialise", "--sdk-root", str(SDK))
    assert (code, env["issues"]) == (0, [])
    assert env["data"]["written"]
    assert set(env["data"]["written"]) <= set(_files(project))


@needs_sdk
def test_a_crash_on_a_valid_board_still_builds_with_the_warning(
    bound_sdk_root, any_host_python, tmp_path, monkeypatch  # noqa: F811
):
    def crash(*_args, **_kwargs):
        raise KeyError("new_field")

    monkeypatch.setattr(board_validator, "_xref_pass", crash)
    project = tmp_path / "project"
    _camera_board(project)
    monkeypatch.chdir(project)
    code, env = _tan("build", "--materialise", "--sdk-root", str(SDK))
    assert code == 0, env
    assert env["data"]["written"]
    assert [i["code"] for i in env["issues"]] == ["build.board-not-validated"]
