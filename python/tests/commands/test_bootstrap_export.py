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
    assert "could not be registered as a CMake package" in issue.message
    assert "an earlier registration, if any, is unchanged" in issue.message
    assert "`tan build` does not use the registration" in issue.message
    assert "If a Python module is missing, `tan build` can fail too" in issue.message
    assert "plain CMake" in issue.message and "ZEPHYR_BASE" in issue.message
    assert issue.message.endswith(f"Captured output: {NO_JSONSCHEMA}")
    # The retry: this venv's own west, the directory to run it from, the shell.
    is_windows = sys.platform == "win32"
    west = bootstrap_cmd._native(spawns[-1][1][0])
    retry = bootstrap_export._retry_command(west, ["zephyr-export"], is_windows=is_windows)
    shell = " in PowerShell" if is_windows else ""
    assert f"retry from {bootstrap_cmd._native(sdk.parent)}{shell}: `{retry}`." in issue.message


def test_a_failed_export_is_visible_in_text_mode(monkeypatch, tmp_path, capsys):
    # `""` is what `Runner.run` returns for a failure whose output already streamed.
    outcome, _, _ = _bootstrap(
        monkeypatch, tmp_path, fail={"zephyr-export": ""}, json_mode=False
    )

    err = capsys.readouterr().err
    assert "Registering the Zephyr CMake package (west zephyr-export)" in err
    assert "could not be registered as a CMake package" in err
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
    assert "re-run `tan bootstrap` (without `--no-pip`)" in issue.message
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


#: What west 1.6 prints when `zephyr-export` cannot import `jsonschema`, from a
#: CI log with the paths shortened: the cause comes first, then two tracebacks
#: of west's own error handling.
WEST_IMPORT_FAILURE = f"""\
Traceback (most recent call last):
  File "/ws/.venv/lib/python3.12/site-packages/west/commands.py", line 565, in __call__
    mod = _commands_module_from_file(self.py_file)
          ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/ws/.venv/lib/python3.12/site-packages/west/commands.py", line 718, in _commands_module_from_file
    spec.loader.exec_module(mod)
  File "<frozen importlib._bootstrap_external>", line 999, in exec_module
  File "<frozen importlib._bootstrap>", line 488, in _call_with_frames_removed
  File "/ws/zephyr/scripts/west_commands/export.py", line 10, in <module>
    from build_helpers import forward_logging_to_west
  File "/ws/zephyr/scripts/west_commands/build_helpers.py", line 125, in <module>
    from domains import Domains  # noqa: E402
    ^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/ws/zephyr/scripts/pylib/build_helpers/domains.py", line 15, in <module>
    import jsonschema
{NO_JSONSCHEMA}

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 584, in run_command
    self.run_extension(args.command, argv)
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 708, in run_extension
    self.cmd = self.extensions[name].factory()
               ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/ws/.venv/lib/python3.12/site-packages/west/commands.py", line 567, in __call__
    raise ExtensionCommandError(
west.commands.ExtensionCommandError

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/ws/.venv/bin/west", line 6, in <module>
    sys.exit(main())
             ^^^^^^
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 1199, in main
    app.run(argv or sys.argv[1:])
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 278, in run
    self.run_command(argv, early_args)
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 628, in run_command
    self.handle_extension_command_error(ece)
  File "/ws/.venv/lib/python3.12/site-packages/west/app/main.py", line 454, in handle_extension_command_error
    self.cmd.err(msg, fatal=True)
    ^^^^^^^^^^^^
AttributeError: 'NoneType' object has no attribute 'err'
"""


@pytest.mark.parametrize(
    ("output", "reported"),
    [
        (WEST_IMPORT_FAILURE, NO_JSONSCHEMA),
        # No traceback: the last four lines, as for every other step.
        ("one\ntwo\nthree\nfour\nFATAL ERROR: cmake failed\n",
         "two | three | four | FATAL ERROR: cmake failed"),
    ],
)
def test_the_json_warning_names_the_cause_from_the_real_child_output(
    monkeypatch, tmp_path, output, reported
):
    """A real child through the real `Runner.run` and `capture_tail`: their
    default four lines end in west's unrelated `AttributeError`."""
    (tmp_path / "output.txt").write_text(output, encoding="utf-8")
    child = "import sys; sys.stderr.write(open('output.txt', encoding='utf-8').read()); sys.exit(1)"
    monkeypatch.setattr(bootstrap_cmd, "_west_argv", lambda _v, _a: [sys.executable, "-c", child])
    ws = bootstrap_cmd.Workspace(
        is_windows=False, facts=FACTS, repo_root=tmp_path / "alp-sdk", workspace_dir=tmp_path,
        venv_dir=tmp_path / ".venv",
    )
    venv = bootstrap_cmd.VenvBin(tmp_path / "python", tmp_path / "west", "bin")
    log = bootstrap_cmd.Log(json_mode=True)

    bootstrap_export.export_phase(ws, venv, log, bootstrap_cmd.Runner(json=True), pin="4.5.0")

    [(code, message)] = log.warnings
    assert code == "zephyr-export"
    assert message.endswith(f" Captured output: {reported}")
    assert "AttributeError" not in message


@pytest.mark.parametrize(
    ("directory", "quoted"),
    [
        ("ws", "ws"),
        ("my ws", "my ws"),
        ("R&D", "R&D"),
        ("O'Neil", "O''Neil"),
        ("O\u2019Neil", "O\u2019\u2019Neil"),  # PowerShell treats a curly quote the same
        ("a(b)", "a(b)"),
        ("a$b", "a$b"),
    ],
)
def test_the_windows_retry_command_is_quoted_for_powershell(directory, quoted):
    program = f"C:\\{directory}\\west.exe"
    assert bootstrap_export._retry_command(program, ["zephyr-export"], is_windows=True) == (
        f"& 'C:\\{quoted}\\west.exe' zephyr-export"
    )


def test_the_posix_retry_command_is_quoted_for_a_shell():
    retry = bootstrap_export._retry_command
    assert retry("/ws/.venv/bin/west", ["zephyr-export"], is_windows=False) == (
        "/ws/.venv/bin/west zephyr-export"
    )
    assert retry("/my ws/.venv/bin/west", ["zephyr-export"], is_windows=False) == (
        "'/my ws/.venv/bin/west' zephyr-export"
    )


@pytest.mark.parametrize("host", [LINUX, WINDOWS])
def test_the_requirements_hint_names_hidapi_only_as_a_possible_cause(host):
    hint = zephyr_requirements_hint(host)
    assert "usually a package with no prebuilt wheel" in hint
    assert "some alp-sdk versions install" in hint
    assert "usually `hidapi`" not in hint
    if host == LINUX:
        assert "build-essential" in hint and "libusb-1.0-0-dev" in hint
