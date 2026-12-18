# SPDX-License-Identifier: Apache-2.0
"""`tan bootstrap`'s `west zephyr-export` step (tan-cli#1616).

Since Zephyr v4.5.0 the export imports `jsonschema`, so it must run after the
pip installs, and a failure must be reported without failing the run. Every
case drives the real `_run` with `Runner.run` / `Runner.capture` scripted, so
nothing here installs a package or spawns west.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tan.commands import bootstrap_cmd, bootstrap_export
from tan.commands.bootstrap_cmd import HostPython
from tan.core.bootstrap import LINUX, WINDOWS, parse_bootstrap_manifest, zephyr_requirements_hint
from tan.exit_codes import ExitCode
from tests.commands.test_bootstrap_command import (
    PRESENT_TOOL,
    REAL_MANIFEST,
    envelope,
    make_sdk,
    run_tan,
)

FACTS = parse_bootstrap_manifest(REAL_MANIFEST)
CODE = "bootstrap.zephyr-export"
NO_JSONSCHEMA = "ModuleNotFoundError: No module named 'jsonschema'"


def _kind(argv: list[str]) -> str:
    """Which bootstrap step an argv belongs to."""
    for marker in ("zephyr-export", "init", "update", "venv", "-r", "-e", "jsonschema"):
        if marker in argv:
            return marker
    return "other"


def _bootstrap(monkeypatch, tmp_path, *, fail=None, json_mode=True, reuse=False, **flags):
    """Run `_run` with every spawn recorded as `(kind, argv, cwd)` and the kinds
    in `fail` reporting that failure detail. Returns `(outcome, spawns, sdk)`."""
    fail = fail or {}
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    requirements = sdk.parent / FACTS.zephyr_requirements_path
    spawns: list[tuple[str, list[str], Path | None]] = []

    def fake_run(self, argv, cwd=None, **_):  # noqa: ARG001 -- matches Runner.run's shape
        kind = _kind(argv)
        spawns.append((kind, list(argv), cwd))
        if kind == "update" and kind not in fail:
            requirements.parent.mkdir(parents=True, exist_ok=True)
            requirements.write_text("pyyaml\n", encoding="utf-8")
        return fail.get(kind)

    monkeypatch.delenv("ZEPHYR_BASE", raising=False)
    monkeypatch.setattr(bootstrap_cmd.Runner, "run", fake_run)
    monkeypatch.setattr(
        bootstrap_cmd.Runner, "capture", lambda self, argv, cwd=None: FACTS.west_extension_guard
    )
    monkeypatch.setattr(
        bootstrap_cmd, "probe_host_python", lambda _floor: HostPython((sys.executable,), (3, 12))
    )
    if reuse:
        monkeypatch.setattr(
            bootstrap_cmd, "_select_workspace",
            lambda *_a, **_k: bootstrap_cmd.WorkspacePlan(
                reuse=True, adopted=True, adopted_paths=None
            ),
        )
    options = {
        "no_pip": False, "no_west": False, "no_toolchain": True, "no_patches": True,
        "print_env": False, "allow_partial": False, "workspace": None, "dry_run": False,
        **flags,
    }
    outcome, _project, _sdk_info = bootstrap_cmd._run(
        project=str(sdk.parent), board_yaml=None, sdk_root_flag=str(sdk),
        json_mode=json_mode, **options,
    )
    return outcome, spawns, sdk


def _kinds(spawns) -> list[str]:
    return [kind for kind, _, _ in spawns]


def _export_issues(outcome):
    return [issue for issue in outcome.issues if issue.code == CODE]


def test_the_export_runs_once_after_every_pip_install_with_the_venvs_west(monkeypatch, tmp_path):
    outcome, spawns, sdk = _bootstrap(monkeypatch, tmp_path)

    kinds = _kinds(spawns)
    assert kinds[-5:] == ["update", "-r", "jsonschema", "-e", "zephyr-export"]
    assert kinds.count("zephyr-export") == 1
    _, argv, cwd = spawns[-1]
    assert Path(argv[0]).stem == "west" and Path(argv[0]).is_relative_to(sdk.parent / ".venv")
    assert Path(cwd) == sdk.parent
    assert outcome.exit_code == ExitCode.SUCCESS
    assert _export_issues(outcome) == []


def test_a_failed_export_warns_and_the_run_still_completes(monkeypatch, tmp_path):
    outcome, spawns, sdk = _bootstrap(
        monkeypatch, tmp_path, fail={"zephyr-export": NO_JSONSCHEMA}
    )

    assert outcome.exit_code == ExitCode.SUCCESS
    assert "bootstrap: complete." in outcome.text
    [issue] = _export_issues(outcome)
    assert issue.severity == "warning"
    assert "Zephyr CMake package is not registered" in issue.message
    assert "`tan build` works without it" in issue.message
    assert "plain CMake" in issue.message and "ZEPHYR_BASE" in issue.message
    assert NO_JSONSCHEMA in issue.message
    # The retry: this venv's own west, and the directory to run it from.
    west = bootstrap_cmd._native(spawns[-1][1][0])
    assert west in issue.message and "zephyr-export` from " in issue.message
    assert f"from {bootstrap_cmd._native(sdk.parent)}." in issue.message


def test_a_failed_export_is_visible_in_text_mode(monkeypatch, tmp_path, capsys):
    # `""` is what `Runner.run` returns for a failure whose output already streamed.
    outcome, _, _ = _bootstrap(
        monkeypatch, tmp_path, fail={"zephyr-export": ""}, json_mode=False
    )

    err = capsys.readouterr().err
    assert "Registering the Zephyr CMake package (west zephyr-export)" in err
    assert "Zephyr CMake package is not registered" in err
    assert "Captured output" not in err
    assert outcome.exit_code == ExitCode.SUCCESS


def test_a_failed_pip_phase_still_tries_the_export_and_keeps_its_own_verdict(
    monkeypatch, tmp_path
):
    outcome, spawns, _ = _bootstrap(
        monkeypatch, tmp_path, fail={"-r": "pip broke", "zephyr-export": NO_JSONSCHEMA}
    )

    assert _kinds(spawns)[-1] == "zephyr-export"
    assert outcome.exit_code == ExitCode.RUNTIME_FAILURE  # from the requirements, as before
    severities = {issue.code: issue.severity for issue in outcome.issues}
    assert severities["bootstrap.zephyr-requirements"] == "error"
    assert severities[CODE] == "warning"
    [incomplete] = [line for line in outcome.text if "INCOMPLETE" in line]
    assert "zephyr-export" not in incomplete


def test_no_pip_still_exports_because_the_venv_may_already_have_the_packages(
    monkeypatch, tmp_path
):
    outcome, spawns, _ = _bootstrap(
        monkeypatch, tmp_path, no_pip=True, fail={"zephyr-export": NO_JSONSCHEMA}
    )

    assert _kinds(spawns)[-2:] == ["update", "zephyr-export"]
    [issue] = _export_issues(outcome)
    assert "run `tan bootstrap` without `--no-pip`" in issue.message
    assert outcome.exit_code == ExitCode.SUCCESS


def test_a_reused_workspace_is_not_exported(monkeypatch, tmp_path):
    _, spawns, _ = _bootstrap(monkeypatch, tmp_path, reuse=True)

    assert "-e" in _kinds(spawns)  # the pip phase did run
    assert "zephyr-export" not in _kinds(spawns)


def test_no_west_skips_the_export(monkeypatch, tmp_path):
    _, spawns, _ = _bootstrap(monkeypatch, tmp_path, no_west=True)

    assert "-e" in _kinds(spawns)
    assert "zephyr-export" not in _kinds(spawns)


def test_a_failed_west_update_stops_before_the_export(monkeypatch, tmp_path):
    outcome, spawns, _ = _bootstrap(monkeypatch, tmp_path, fail={"update": "no network"})

    assert outcome.exit_code != ExitCode.SUCCESS
    assert "zephyr-export" not in _kinds(spawns)


@pytest.mark.parametrize(
    ("flags", "exported"), [((), True), (("--no-pip",), True), (("--no-west",), False)]
)
def test_the_dry_run_plan_matches(tmp_path, flags, exported):
    sdk = make_sdk(tmp_path, tools=[PRESENT_TOOL])
    env = envelope(
        run_tan(
            "bootstrap", "--dry-run", "--no-toolchain", *flags, "--format", "json",
            "--sdk-root", str(sdk), cwd=sdk.parent,
        )
    )

    planned = env["data"]["plannedCommands"]
    assert [i for i, cmd in enumerate(planned) if cmd.endswith("zephyr-export")] == (
        [len(planned) - 1] if exported else []
    )
    assert CODE not in [issue["code"] for issue in env["issues"]]


def test_the_retry_command_can_be_pasted():
    retry = bootstrap_export._retry_command
    assert retry(["/ws/.venv/bin/west", "zephyr-export"], is_windows=False) == (
        "/ws/.venv/bin/west zephyr-export"
    )
    assert retry(["/my ws/.venv/bin/west", "zephyr-export"], is_windows=False) == (
        "'/my ws/.venv/bin/west' zephyr-export"
    )
    assert retry([r"C:\ws\west.exe", "zephyr-export"], is_windows=True) == (
        r"C:\ws\west.exe zephyr-export"
    )
    assert retry([r"C:\my ws\west.exe", "zephyr-export"], is_windows=True) == (
        r'& "C:\my ws\west.exe" zephyr-export'
    )


@pytest.mark.parametrize("host", [LINUX, WINDOWS])
def test_the_requirements_hint_names_hidapi_only_as_a_possible_cause(host):
    hint = zephyr_requirements_hint(host)
    assert "usually a package with no prebuilt wheel" in hint
    assert "some alp-sdk versions install" in hint
    assert "usually `hidapi`" not in hint
    if host == LINUX:
        assert "build-essential" in hint and "libusb-1.0-0-dev" in hint
