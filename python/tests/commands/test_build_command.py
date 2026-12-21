# SPDX-License-Identifier: Apache-2.0
"""``tan build`` end to end, driven as a real subprocess.

Every case here spawns ``python -m tan`` rather than calling the command
function, for the same reason ``crates/tan-cli/tests/contract.rs`` spawns
``CARGO_BIN_EXE_tan``: the load-bearing part of this command is not its return
value but its *framing* -- one JSON document on stdout and nothing else, the
exit code, and the guarantee that no failure escapes as a traceback. An
in-process call exercises none of those.

The plan fixtures are the REAL ones the Rust parity harness uses
(``tests/parity/oracle/*.build-plan.json`` at the repo root, captured from a
live ``alp_orchestrate --emit build-plan``), not hand-written stand-ins --
``multicore_rpmsg-v2n``, with its Zephyr slice's command nulled and a matching
``warnings[]`` entry added (``board_tree_missing_plan``), is the shape the
ordering/skip cases need: two slices, one with ``command: null``. Only
the case that must actually SPAWN something uses a synthetic plan, because it
needs a tool that exists on every host (``sys.executable``).

**Every case names its MODE.** ``--plan-from`` is a plan SOURCE, not a build
trigger: on its own -- and with ``--native`` too, which does NOT override it --
it shows the plan and writes nothing (v0.4.1's implied ``--plan``),
``--materialise`` writes and stops, and ``--execute`` (this port's own added
flag, which v0.4.1 has no equivalent of) writes and then dispatches. A case
that dropped its mode flag would silently stop testing what its name says --
so the write cases carry ``--materialise``, the dispatch cases carry
``--execute``, and the gate cases in the ``--plan-from`` section below pin the
modes themselves against the captured oracle measurements.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Reused rather than re-derived (`test_sdk_onboarding_dead_end.py` already
# sets this precedent): the exact real-bootstrap, real-relocation, one-shared-
# HOME two-project sequence `test_a_second_projects_relocation_does_not_
# silently_repoint_the_first` uses to make a SECOND project's bootstrap
# actually overwrite the shared `~/.alp/sdk-default`. `run_tan` is aliased --
# this module already defines its own module-level `run_tan` below, with a
# narrower signature (no `env_extra`) that every OTHER case here relies on;
# `envelope_of` (this module's own) parses the bootstrap helper's output fine.
from tests.commands.test_bootstrap_command import PRESENT_TOOL, codes, make_sdk
from tests.commands.test_bootstrap_command import run_tan as run_tan_with_env

#: ``python/`` -- pinned onto the child's PYTHONPATH so ``python -m tan``
#: resolves from a scratch cwd without a ``pip install``.
PACKAGE_ROOT = Path(__file__).resolve().parents[2]

#: Repo root; the captured real plans live under ``tests/parity/oracle/``.
REPO_ROOT = PACKAGE_ROOT.parent
ORACLE_PLANS = REPO_ROOT / "tests" / "parity" / "oracle"


def real_plan(name: str) -> dict:
    """Load a captured real build plan by name. A missing fixture RAISES --
    a silently skipped case would let this suite certify nothing."""
    path = ORACLE_PLANS / f"{name}.build-plan.json"
    if not path.is_file():
        raise RuntimeError(
            f"missing oracle plan {path}; this suite is grounded in the real "
            "captured plans and must not fall back to a synthetic one"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def run_tan(*argv, cwd, scrub_path=False, env_overrides=None):
    """Spawn the port. ``scrub_path`` empties ``PATH`` so no plan tool
    (``west``/``bitbake``) can possibly resolve -- a slice must then take the
    ``executionPolicy.missingTool`` branch instead of launching a real
    multi-minute Zephyr/Yocto build on whichever developer machine runs this.

    ``env_overrides`` sets (or, on a ``None`` value, DELETES) variables in the
    child's environment. Needed from tan-cli#547 on: ``${TOOLCHAIN_ROOT}``
    resolution reads ``ZEPHYR_SDK_INSTALL_DIR`` and scans ``$HOME``, and a
    test that wants a specific host shape has to build it in the CHILD --
    ``monkeypatch.setenv`` in the parent reaches the child only because
    ``os.environ`` is copied here, which is exactly what this makes explicit
    rather than incidental."""
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(PACKAGE_ROOT), *([p] if (p := os.environ.get("PYTHONPATH")) else [])]
        ),
    }
    for key, value in (env_overrides or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    if scrub_path:
        env["PATH"] = ""
    return subprocess.run(
        [sys.executable, "-m", "tan", *argv],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        env=env,
    )


def envelope_of(proc):
    """Parse the ONE envelope stdout is allowed to carry, with the failure
    message a bare ``json.loads`` would not give."""
    assert proc.stdout.strip(), f"no envelope on stdout; stderr was:\n{proc.stderr}"
    try:
        return json.loads(proc.stdout)
    except ValueError as err:  # noqa: TRY003 -- diagnostic, not control flow
        raise AssertionError(
            f"stdout is not exactly one JSON document ({err})\nstdout:\n{proc.stdout}"
        ) from err


def assert_built_but_no_manifest(proc, env):
    """tan-cli#1664: a scratch plan resolves no alp-sdk checkout, so every
    slice can build and the build still fails, on the `system-manifest.yaml`
    write alone. Pins that the manifest error is the ONLY error, so a test
    about something else keeps proving that the rest of the build was fine."""
    assert proc.returncode == 1, env
    assert env["ok"] is False and env["exitCode"] == 1, env
    errors = [i["code"] for i in env["issues"] if i["severity"] == "error"]
    assert errors == ["build.manifest-write-failed"], env["issues"]


def write_plan(directory: Path, plan: dict) -> Path:
    path = directory / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8", newline="")
    return path


@pytest.fixture
def project(tmp_path):
    """A scratch project root: the build root slices run under."""
    root = tmp_path / "proj"
    root.mkdir()
    return root


# --- the two-slice case the ordering contract is stated on ------------------

#: A slice command that asserts every path handed to it already exists, and
#: prints what it found. Run as the FIRST slice's tool, it is the direct
#: observation of I-20: the process that checks is the first thing this
#: command ever spawns, so anything it sees was written before dispatch began.
ARTEFACT_PROBE = (
    "import sys;"
    "missing=[p for p in sys.argv[1:] if not __import__('os').path.exists(p)];"
    "print('\\n'.join('present '+p for p in sys.argv[1:] if p not in missing));"
    "print('\\n'.join('MISSING '+p for p in missing));"
    "sys.exit(1 if missing else 0)"
)


def two_slice_plan(probe_args):
    """Two slices: one that really runs (the artefact probe) and one carrying
    ``command: null`` plus its matching ``warnings[]`` entry -- I-11's shape.
    Slice order is `sorted(coreId)` as the SDK emits it (I-06); `aaa_probe`
    sorts first, so the probe IS the first dispatch.

    Backend is ``baremetal``, not ``zephyr``: this fixture is dispatch/policy/
    envelope scaffolding across the whole file, and the probe tool never
    loads real Zephyr CMake boilerplate -- a `zephyr` backend here would trip
    the tan-cli#309 guard and report the probe slice `failed` on every case
    that expects it `ok`. `backend` is the ONLY field that does that -- the
    guard branches on `sl.backend` alone (`build/execute.py`), and the `cwd`
    it inspects comes from `sl.command.cwd`, not from `buildDir`. `buildDir`
    and `toolchain.id` were matched to it purely so the fixture does not read
    as three different backends at once; both are inert here (nothing reads
    `toolchain`, and `build_dir` reaches only token substitution and the
    post-build manifest). The ``-zephyr`` suffix kept in the `configArtefacts` path
    strings below is a separate, cosmetic naming convention -- several cases
    elsewhere in this file assert those exact path literals, so they are
    left as-is; it carries no Zephyr meaning of its own."""
    def slice_(core_id, command, artefacts):
        return {
            "coreId": core_id,
            "backend": "baremetal",
            "buildDir": f"build/{core_id}",
            "appDir": None,
            "configArtefacts": artefacts,
            "toolchain": {"id": "baremetal"},
            "artifacts": {"elf": None},
            "debug": {"console": "rtt"},
            "command": command,
            "env": {},
            "envAppendPath": {},
        }

    return {
        "schemaVersion": 1,
        "generatedBy": "tests/commands/test_build_command.py",
        "boardYaml": "board.yaml",
        "sku": "E1M-TEST",
        "buildRoot": "build",
        "executionPolicy": {
            "unknownBackend": "fail",
            "missingTool": "skip",
            "nullCommand": "skip",
        },
        "sharedArtefacts": [
            {"path": "build/generated/alp/system_ipc.h", "contents": "/* shared */\n"}
        ],
        "slices": [
            slice_(
                "aaa_probe",
                {"tool": sys.executable, "args": ["-c", ARTEFACT_PROBE, *probe_args], "cwd": None},
                [{"path": "build/aaa_probe-zephyr/alp.conf", "contents": "CONFIG_A=y\n"}],
            ),
            slice_(
                "zzz_nocmd",
                None,
                [{"path": "build/zzz_nocmd-zephyr/alp.conf", "contents": "CONFIG_Z=y\n"}],
            ),
        ],
        "warnings": [
            {
                "code": "no-command",
                "coreId": "zzz_nocmd",
                "message": "no build command for core 'zzz_nocmd'",
            }
        ],
    }


#: Everything the plan promises will be on disk. The probe is handed ALL of
#: them -- including the OTHER slice's config artefact, which is the half of
#: I-20 a per-slice "materialise just before you run me" implementation would
#: still get wrong.
ALL_ARTEFACTS = (
    "build/generated/alp/system_ipc.h",
    "build/aaa_probe-zephyr/alp.conf",
    "build/zzz_nocmd-zephyr/alp.conf",
)


def test_a_two_slice_plan_reports_one_executed_and_one_skipped(project):
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert env["command"] == "build"
    assert_built_but_no_manifest(proc, env)

    slices = env["data"]["slices"]
    assert [s["coreId"] for s in slices] == ["aaa_probe", "zzz_nocmd"]
    assert slices[0]["status"] == "ok"
    assert slices[1]["status"] == "skipped"


def _one_slice_plan(tool: str) -> dict:
    """A single, real slice naming `tool` by whatever identity the caller
    gives it (bare or absolute) -- minimal scaffolding for the
    `resolvedTool` cases below, which need to control the exact `tool`
    string rather than reuse `two_slice_plan`'s fixed `sys.executable`. The
    exit code is controlled entirely by the SPAWNED SCRIPT
    (`_write_dualtool_script`'s own `exit_code`), not by anything here --
    tan-cli#510 review round 3, NIT: this used to take its own `exit_code`
    parameter that nothing in the plan ever consumed, reading as if it
    governed the outcome when it was silently discarded."""
    return {
        "schemaVersion": 1,
        "generatedBy": "tests/commands/test_build_command.py",
        "boardYaml": "board.yaml",
        "sku": "E1M-TEST",
        "buildRoot": "build",
        "executionPolicy": {"unknownBackend": "fail", "missingTool": "skip", "nullCommand": "skip"},
        "sharedArtefacts": [],
        "slices": [
            {
                "coreId": "only",
                "backend": "baremetal",
                "buildDir": "build/only",
                "appDir": None,
                "configArtefacts": [],
                "toolchain": {"id": "baremetal"},
                "artifacts": {"elf": None},
                "debug": {"console": "rtt"},
                "command": {"tool": tool, "args": [], "cwd": None},
                "env": {},
                "envAppendPath": {},
            }
        ],
        "warnings": [],
    }


def _write_dualtool_script(directory: Path, exit_code: int) -> str:
    """A real, minimal executable named `tan510dualtool[.bat]`, resolvable
    off `PATH` by that bare identity -- distinct from `sys.executable`
    (already absolute, so `tool == resolved_tool` and `resolvedTool` would
    be suppressed by construction) specifically so resolution lands on a
    DIFFERENT string than the plan named."""
    if os.name == "nt":
        path = directory / "tan510dualtool.bat"
        path.write_text(f"@exit /b {exit_code}\r\n", encoding="utf-8")
    else:
        path = directory / "tan510dualtool"
        path.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
        os.chmod(path, 0o755)
    return path.stem if os.name == "nt" else path.name


def test_resolved_tool_is_reported_in_json_but_not_in_text_on_success(
    project, tmp_path, monkeypatch
):
    """tan-cli#510 review, MAJOR 1: `data.slices[].resolvedTool` is a NEW,
    additive field -- always present -- carrying the absolute path a bare
    identity resolved to; on a SUCCESS it must add nothing to default text
    (only `data.slices[].reason`/the manifest's `reason:` would be
    corrupted by that, which is exactly what the review's round-1 finding
    was)."""
    tool_dir = tmp_path / "toolbin"
    tool_dir.mkdir()
    tool_name = _write_dualtool_script(tool_dir, 0)
    monkeypatch.setenv("PATH", str(tool_dir))

    plan = write_plan(project, _one_slice_plan(tool_name))
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)
    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    slice_ = env["data"]["slices"][0]
    assert slice_["status"] == "ok"
    assert "reason" not in slice_
    assert slice_["resolvedTool"] is not None
    assert slice_["resolvedTool"] != tool_name
    assert Path(slice_["resolvedTool"]).is_absolute()

    text_proc = run_tan("build", "--plan-from", str(plan), "--execute", cwd=project)
    # The precise appended-note shape, not a bare "resolved" substring: the
    # post-build manifest write's OWN best-effort failure note (no alp-sdk
    # checkout resolves for this scratch `board.yaml`) legitimately contains
    # the word "resolved" too, and is not what this test is about.
    assert "resolved to `" not in text_proc.stderr, text_proc.stderr


def test_resolved_tool_note_appears_in_default_text_only_on_failure(project, tmp_path, monkeypatch):
    """tan-cli#510 review, MAJOR 1's other half: shown in default text for a
    FAILED slice (never folded into `reason` -- see `_text_recap`'s own
    docstring), so a customer reading plain stderr output, not just the JSON
    envelope, can see which binary actually ran."""
    tool_dir = tmp_path / "toolbin"
    tool_dir.mkdir()
    tool_name = _write_dualtool_script(tool_dir, 7)
    monkeypatch.setenv("PATH", str(tool_dir))

    plan = write_plan(project, _one_slice_plan(tool_name))
    proc = run_tan("build", "--plan-from", str(plan), "--execute", cwd=project)
    assert "failed: only" in proc.stderr
    assert "resolved to `" in proc.stderr, proc.stderr


def test_every_artefact_is_on_disk_before_the_first_slice_is_spawned(project):
    # I-20. The probe IS the first slice dispatched; it exits non-zero the
    # moment any artefact -- shared, its own, or the OTHER slice's -- is not
    # yet on disk, which turns a late materialise into a failed slice and a
    # non-zero build.
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    assert env["data"]["slices"][0]["status"] == "ok", env

    # The probe's own report, proving it actually looked rather than passing
    # vacuously on an empty argv.
    assert "MISSING" not in proc.stderr, proc.stderr
    for artefact in ALL_ARTEFACTS:
        assert f"present {artefact}" in proc.stderr, proc.stderr


def test_the_ordering_probe_can_actually_fail(project):
    # A check that cannot go red is not evidence. Point the probe at a path
    # the plan never materialises: the slice must fail and the build exit 1.
    plan = write_plan(project, two_slice_plan(("build/never-written.conf",)))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["data"]["slices"][0]["status"] == "failed"
    assert any(i["code"] == "build.slice-failed" for i in env["issues"]), env["issues"]


def test_slice_output_goes_to_stderr_and_stdout_stays_one_envelope(project):
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    # `json.loads` on the WHOLE of stdout: a second document, a log line or a
    # stray progress byte all fail here, which is exactly the break that
    # renders nothing in the extension.
    envelope_of(proc)
    assert "present " in proc.stderr, "slice output must be on stderr, not swallowed"


# --- the real captured plans ------------------------------------------------


def board_tree_missing_plan() -> dict:
    """The real ``multicore_rpmsg-v2n`` plan with its Zephyr slice (`m33_sm`)
    in the state the planner reports for a core whose board tree is absent:
    ``command: null`` plus a ``board-tree-missing`` warning naming why."""
    plan = real_plan("multicore_rpmsg-v2n")
    m33 = next(s for s in plan["slices"] if s["coreId"] == "m33_sm")
    m33["command"] = None
    plan["warnings"] = [
        {
            "code": "board-tree-missing",
            "coreId": "m33_sm",
            "message": (
                "SoM 'E1M-V2N101' core 'm33_sm' wants Zephyr board "
                "'alp_e1m_v2n101_m33_sm', which has no tree under "
                "zephyr/boards/alp/ -- board bring-up for this target has not "
                "happened yet."
            ),
        }
    ]
    return plan


def test_a_null_command_slice_survives_with_its_warning(project):
    # I-11, on the real plan that has this shape: `m33_sm` carries `command:
    # null` plus a `board-tree-missing` warning naming why. Neither the slice
    # nor the warning may be dropped. `a55_cluster` carries a REAL `bitbake`
    # command, which also skips under `scrub_path`, so the envelope is a
    # coded refusal now -- see `test_a_wholly_skipped_build_refuses_not_
    # reports_success` for the dedicated coverage of that half; this test
    # stays about I-11 alone.
    #
    # tan-cli#483: `m33_sm` ALSO carries an `appDir` that does not exist on
    # this machine (`/srv/alp-sdk/examples/multicore/rpmsg-v2n/m33_sm`,
    # captured on the machine that produced this fixture) -- but
    # `_missing_app_dirs` is guarded on `command is not None` (review round:
    # nothing was ever going to dispatch for a slice the planner already
    # refused a command for, so its unread `app:` must not become the
    # reported reason instead of `board-tree-missing`), and `m33_sm`'s command
    # IS null -- so this stays exactly the pre-#483 shape, unaffected.
    plan_doc = board_tree_missing_plan()
    plan = write_plan(project, plan_doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json",
        cwd=project, scrub_path=True,
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False

    slices = env["data"]["slices"]
    assert [s["coreId"] for s in slices] == ["a55_cluster", "m33_sm"]
    m33 = next(s for s in slices if s["coreId"] == "m33_sm")
    assert m33["status"] == "skipped"
    assert not any(i["code"] == "build.app-dir-missing" for i in env["issues"])

    warnings = env["data"]["warnings"]
    assert [w["code"] for w in warnings] == ["board-tree-missing"]
    assert warnings[0]["coreId"] == "m33_sm"


def test_a_plan_warning_reaches_issues_and_text_not_only_data_warnings(project):
    """tan-cli#1000, on the same real plan as the test above.

    `data.warnings` (asserted there) was the ONLY place this message reached.
    A human sees text and a consumer branches on `issues[]`, so the cause was
    invisible in both. This is the end-to-end half of the fix: the unit tests
    in `test_build_plan_warnings_visible.py` cover `_plan_warning_issues`
    itself, but only a real run proves it is actually WIRED into `_build`'s
    issue chain -- delete the `issues.extend(_plan_warning_issues(...))` line
    and those unit tests stay green while this one goes red.
    """
    plan = write_plan(project, board_tree_missing_plan())

    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json",
        cwd=project, scrub_path=True,
    )
    env = envelope_of(proc)
    promoted = [i for i in env["issues"] if i["code"] == "build.plan-warning"]
    assert len(promoted) == 1, env["issues"]
    assert promoted[0]["severity"] == "warning"
    assert "board-tree-missing" in promoted[0]["message"]
    assert "m33_sm" in promoted[0]["message"]

    text_proc = run_tan(
        "build", "--plan-from", str(plan), "--execute",
        cwd=project, scrub_path=True,
    )
    assert "board-tree-missing" in text_proc.stderr, text_proc.stderr


#: The synthetic three-slice, all-tools-missing shape both tests below need
#: -- coreIds/backends/tool names mirroring the real `multicore_rpmsg-aen`
#: fixture these tests used before tan-cli#483, but with `appDir: null`
#: throughout so neither test's result depends on whether `/srv/alp-sdk`
#: (the SDK path baked into that fixture's own `appDir`s, see
#: `tests/parity/oracle/ORACLE-PROVENANCE.txt`) happens to exist on the host
#: running the suite -- a CI container or maintainer box that mounts the SDK
#: there would silently flip these slices back to a DIFFERENT status than a
#: host without it, which is exactly the host-dependence a test must not
#: have.
def _three_core_missing_tool_plan() -> dict:
    return _app_dir_plan(
        _app_dir_slice(
            "a32_cluster", "yocto", None,
            command={"tool": "bitbake", "args": ["alp-image-edge"], "cwd": None},
        ),
        _app_dir_slice(
            "m55_he", "zephyr", None,
            command={"tool": "west", "args": ["build", "-b", "b1", "app"], "cwd": None},
        ),
        _app_dir_slice(
            "m55_hp", "zephyr", None,
            command={"tool": "west", "args": ["build", "-b", "b2", "app"], "cwd": None},
        ),
    )


def test_no_slice_is_filtered_out_however_few_cores_the_customer_named(project):
    # I-04. The planner fans out over the SoC's cores; this AEN-shaped plan
    # carries three slices, one of them a Yocto slice on the A-cluster the
    # customer's board.yaml need never have mentioned. The CLI must report
    # all three -- this test stays about I-04 (all three slices present,
    # none filtered), not about what each one's status is (that's
    # `test_a_wholly_skipped_build_refuses_not_reports_success` below).
    #
    # tan-cli#483: synthetic, not `real_plan("multicore_rpmsg-aen")` -- see
    # `_three_core_missing_tool_plan`'s own docstring for why the captured
    # fixture can no longer serve this test host-independently.
    plan = write_plan(project, _three_core_missing_tool_plan())
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json",
        cwd=project, scrub_path=True,
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False
    slices = env["data"]["slices"]
    assert [s["coreId"] for s in slices] == ["a32_cluster", "m55_he", "m55_hp"]
    assert [s["backend"] for s in slices] == ["yocto", "zephyr", "zephyr"]
    assert all(s["status"] == "skipped" for s in slices), slices


# --- tan-cli#283: zero-built is a refusal, a partial build still succeeds ---


def test_a_wholly_skipped_build_refuses_not_reports_success(project):
    """The exact tan-cli#283 repro: every slice skipped for a missing tool
    (`bitbake`/`west` absent from `scrub_path`'s emptied PATH) used to
    report `ok: true, exitCode: 0, issues: []` -- a JSON consumer could not
    tell that from a real build. Now a coded refusal: `exitCode` 1,
    `ok: false`, `build.nothing-built` plus one `build.missing-tool` issue
    PER skipped slice, each naming its tool.

    Shares `_three_core_missing_tool_plan` with the I-04 test above (see its
    docstring): a SYNTHETIC plan, not `real_plan("multicore_rpmsg-aen")`
    (this test's plan before tan-cli#483), because the captured fixture's
    own zephyr slices carry a real `appDir` from the machine that captured
    them and can no longer be trusted to produce an ALL-skipped result on an
    arbitrary host."""
    plan = write_plan(project, _three_core_missing_tool_plan())
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json",
        cwd=project, scrub_path=True,
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False
    assert env["exitCode"] == 1

    codes = [i["code"] for i in env["issues"]]
    assert codes[0] == "build.nothing-built", env["issues"]
    assert codes.count("build.missing-tool") == 3, env["issues"]

    missing_tool_issues = [i for i in env["issues"] if i["code"] == "build.missing-tool"]
    assert any("bitbake" in i["message"] and "a32_cluster" in i["message"]
               for i in missing_tool_issues), missing_tool_issues
    assert any("west" in i["message"] and "m55_he" in i["message"]
               for i in missing_tool_issues), missing_tool_issues
    assert any("west" in i["message"] and "m55_hp" in i["message"]
               for i in missing_tool_issues), missing_tool_issues
    assert all(i["severity"] == "warning" for i in missing_tool_issues), missing_tool_issues


def test_a_partial_build_where_only_some_slices_are_skipped_still_reports_ok(project):
    """A build where one slice's tool is present and runs while another
    names a tool missing from the host must NOT need a flag: at least one
    slice built, so the slices raise no error -- but the skipped slice(s) still
    land in `issues[]`, naming their missing tool, so a consumer reading
    only `issues[]` can still tell "2 of 3" from "3 of 3". The only error is
    the scratch plan's missing system-manifest (tan-cli#1664)."""
    plan_doc = two_slice_plan(ALL_ARTEFACTS)
    # Swap the null-command second slice for a real one naming a tool that
    # cannot exist on any host, so it takes the missing-tool branch (not the
    # null-command one) while the first slice (sys.executable) still runs.
    plan_doc["slices"][1]["command"] = {
        "tool": "definitely-not-a-real-tool-tan-cli-283",
        "args": [],
        "cwd": None,
    }
    plan = write_plan(project, plan_doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)

    statuses = {s["coreId"]: s["status"] for s in env["data"]["slices"]}
    assert statuses == {"aaa_probe": "ok", "zzz_nocmd": "skipped"}, env["data"]

    assert not any(i["code"] == "build.nothing-built" for i in env["issues"]), env["issues"]
    missing_tool = [i for i in env["issues"] if i["code"] == "build.missing-tool"]
    assert len(missing_tool) == 1, env["issues"]
    assert "definitely-not-a-real-tool-tan-cli-283" in missing_tool[0]["message"]
    assert "zzz_nocmd" in missing_tool[0]["message"]
    assert missing_tool[0]["severity"] == "warning"


def test_text_mode_summary_line_cannot_be_scrolled_past(project):
    """`tan build --format text` (the default) prints one status line per
    slice, then a summary line naming built-vs-total -- tan-cli#283's human-
    path half, so the all-skipped repro's own text-mode transcript (the
    original bug report) is not just three easy-to-miss `skipped:` lines with
    a `0` exit code nowhere in sight."""
    plan = write_plan(project, real_plan("multicore_rpmsg-aen"))
    proc = run_tan("build", "--plan-from", str(plan), "--execute", cwd=project, scrub_path=True)

    assert proc.returncode == 1, proc.stderr
    lines = proc.stderr.splitlines()
    assert "0 of 3 slice(s) built" in lines, proc.stderr


def declared_artefacts(plan_doc: dict) -> list[str]:
    """Every path the plan itself says will be written, in materialise order
    (shared first, then per slice). Read out of the fixture rather than
    hardcoded, so a re-captured plan cannot leave these cases asserting paths
    the SDK no longer emits."""
    paths = [a["path"] for a in plan_doc["sharedArtefacts"]]
    for sl in plan_doc["slices"]:
        paths.extend(a["path"] for a in sl["configArtefacts"])
    assert paths, "fixture carries no artefacts; these cases would pass vacuously"
    return paths


# --- the `--plan-from` mode gate (measured against the v0.4.1 oracle) --------
#
# ORACLE MEASUREMENTS, re-taken in FRESH temp dirs against the shipped
# `tan 0.4.1-dev` binary on this same `multicore_rpmsg-aen` fixture:
#
#   build --plan-from p.json                -> rc 0, 0 files, data = the plan
#   build --plan-from p.json --native       -> rc 0, 0 files, data = the plan
#   build --plan-from p.json --materialise  -> rc 0, 6 files,
#                                              data = {schemaVersion, baseDir, written}
#
# All three are pinned below as PARITY assertions. `--execute` (the section
# after) is this port's own added flag and deliberately has no oracle row.


@pytest.mark.parametrize("also", [(), ("--native",)], ids=["bare", "with-native"])
def test_plan_from_shows_the_plan_and_writes_nothing_even_with_native(project, also):
    """ORACLE-PARITY ASSERTION. Do NOT "fix" this by making ``--native`` win.

    v0.4.1's ``--plan-from`` help says "Implies ``--plan``", and the oracle
    means it -- against an EXPLICIT ``--native`` too. Both rows above: rc=0,
    ZERO files, ``data`` IS the plan.

    Two earlier revisions of this port each broke one of those rows. First a
    bare ``--plan-from`` materialised AND dispatched, so a v0.4.1 script that
    only ever INSPECTED a plan silently wrote six files into the customer's
    tree. Then ``--native`` was given precedence, so ``--plan-from --native``
    -- which also wrote nothing under v0.4.1 -- wrote six files and ran the
    slices. Same class of surprise, same answer: a v0.4.1 argv keeps its
    v0.4.1 meaning. The capability the second revision was reaching for is
    real, and is now ``--execute`` (next section) -- a flag of its own, not a
    redefinition of an argv that already meant something else.
    """
    plan_doc = real_plan("multicore_rpmsg-aen")
    plan = write_plan(project, plan_doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), *also, "--format", "json",
        cwd=project, scrub_path=True,
    )

    env = envelope_of(proc)
    assert proc.returncode == 0, env
    # Not "no build/ dir" -- NOTHING new on disk beside the plan file itself.
    assert sorted(p.name for p in project.iterdir()) == ["plan.json"], sorted(
        str(p.relative_to(project)) for p in project.rglob("*")
    )
    # `data` is the plan, verbatim: same keys, same order, same values. The
    # oracle passes the document straight through rather than round-tripping
    # it through its own structs (measured: an unknown top-level key survives
    # into `data`), so a consumer reading a newer SDK's plan through
    # `tan build --plan-from` loses nothing.
    assert env["data"] == plan_doc
    assert list(env["data"]) == list(plan_doc)


def test_plan_from_with_materialise_writes_the_plans_files_and_stops(project):
    """The oracle's ``--materialise``: rc=0, the plan's six files on disk, and
    ``data`` = ``{schemaVersion, baseDir, written}`` -- no ``slices``, because
    nothing is dispatched. This is where the port's write path now lives."""
    plan_doc = real_plan("multicore_rpmsg-aen")
    plan = write_plan(project, plan_doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--materialise", "--format", "json",
        cwd=project, scrub_path=True,
    )

    env = envelope_of(proc)
    assert proc.returncode == 0, env
    assert list(env["data"]) == ["schemaVersion", "baseDir", "written"], env["data"]

    expected = declared_artefacts(plan_doc)
    assert env["data"]["written"] == expected
    for rel in expected:
        assert (project / rel).is_file(), f"{rel} was not materialised"
    # Materialise is not a build: the executor never ran, so the envelope
    # carries no slice results to mistake for one.
    assert "slices" not in env["data"]


# --- `--execute`: this port's own addition, not a v0.4.1 flag ---------------
#
# The oracle cannot dispatch a plan read from a file AT ALL -- `--plan-from`'s
# implied `--plan` outranks `--native` there (pinned above). That is a
# LIMITATION of v0.4.1, not a contract: taking a pinned, reviewed plan and
# running it reproducibly is an ordinary hermetic-CI request. `--execute`
# serves it without touching what any v0.4.1 argv means, which is exactly why
# these cases have no oracle row to match and must not be "fixed" into one.


def test_execute_materialises_and_dispatches_a_file_supplied_plan(project):
    plan_doc = two_slice_plan(ALL_ARTEFACTS)
    plan = write_plan(project, plan_doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    # Materialised: `--execute` IMPLIES writing -- nothing can run that was
    # never written, so the caller does not also have to pass `--materialise`
    # (and passing both is refused, below).
    for rel in declared_artefacts(plan_doc):
        assert (project / rel).is_file(), f"{rel} was not materialised"
    # AND dispatched -- the half `--materialise` stops short of, and the half
    # the oracle has no argv for at all: the probe slice really ran.
    statuses = {s["coreId"]: s["status"] for s in env["data"]["slices"]}
    assert statuses == {"aaa_probe": "ok", "zzz_nocmd": "skipped"}, env["data"]


def test_execute_reports_the_ordinary_build_shape_not_a_fourth_one(project):
    """``--execute``'s ``data`` is the SAME shape a plain ``tan build``
    returns -- ``{schemaVersion, baseDir, slices, warnings}``. It IS a native
    build; only the plan's SOURCE differs, so no consumer should have to
    switch on a fourth ``data`` shape just to read slice outcomes.

    ``written`` is deliberately absent rather than merged in from
    ``--materialise``: it would be byte-for-byte the pinned plan's own
    declared artefact paths, which the one caller who supplied that file
    already holds.
    """
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert list(env["data"]) == ["schemaVersion", "baseDir", "slices", "warnings"], env["data"]
    # `ok`/`exitCode` agree with each other and with the process; a failed
    # build keeps the same `data` shape.
    assert_built_but_no_manifest(proc, env)


def test_execute_without_plan_from_changes_nothing(project):
    # `--execute` only overrides the `--plan` IMPLIED by `--plan-from`; with no
    # plan file the run already builds, so the flag must be a no-op rather than
    # a second code path. Whatever a bare `tan build` does in this scratch tree
    # (no SDK resolves here, so: refuses), `--execute` must do identically.
    bare = run_tan("build", "--format", "json", cwd=project)
    with_execute = run_tan("build", "--execute", "--format", "json", cwd=project)
    assert bare.returncode == with_execute.returncode, (bare.stdout, with_execute.stdout)
    assert envelope_of(bare)["issues"] == envelope_of(with_execute)["issues"]


def test_execute_with_materialise_is_a_coded_refusal_not_a_precedence_win(project):
    """Two different answers to "what does this run leave behind": one stops
    after writing, one goes on to dispatch. Letting either win silently is the
    exact defect ``--execute`` exists to replace, so the pair is refused with
    its own code at exit 2 -- this CLI's position for an invalid invocation,
    the same one ``--format bogus`` takes."""
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--materialise",
        "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert env["command"] == "build"
    assert env["ok"] is False
    assert env["exitCode"] == 2
    assert [i["code"] for i in env["issues"]] == ["build.conflicting-flags"], env["issues"]
    # Refused before any work: neither mode half-ran.
    assert not (project / "build").exists()
    assert "Traceback" not in proc.stderr


def test_execute_with_a_retired_flag_is_refused_as_retired(project):
    """The other conflicting shape. ``--plan`` is retired (superseded by
    ``--plan-from``, tan-cli#427), so it cannot be honoured in ANY
    combination -- the retirement is the accurate answer and is checked
    FIRST, ahead of the conflict pair above. Still a coded refusal, still
    never a silent precedence win."""
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--plan",
        "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert [i["code"] for i in env["issues"]] == ["build.flag-retired"], env["issues"]
    assert "--plan-from" in env["issues"][0]["message"]
    assert not (project / "build").exists()


def test_execute_with_the_no_auto_bootstrap_flag_is_refused_as_retired(project):
    """Same precedence as the case above, for the flag tan-cli#427 retired
    LAST and for a different reason.

    ``--plan`` above is retired as SUPERSEDED (``--plan-from`` replaced it);
    ``--no-auto-bootstrap`` is retired because `tan build` has no implicit
    bootstrap for it to switch off. Different reasons, same contract -- so
    this pins that the newly-retired flag takes the retirement path in the
    ``--execute`` combination too, rather than the retirement being wired up
    only for the three that were superseded.

    It also pins that the answer moved: this flag used to refuse at exit 1
    with ``cli.command-deferred``, and that code no longer has any emission
    site in the tree -- it stays in ``contract/issue-codes.json`` at
    ``status: "retired"`` (RESERVED, never reused for a different verdict),
    but nothing in ``python/`` emits it any more.
    """
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--no-auto-bootstrap",
        "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert [i["code"] for i in env["issues"]] == ["build.flag-retired"], env["issues"]
    assert "run `tan bootstrap` yourself" in env["issues"][0]["message"]
    assert not (project / "build").exists()


# --- every failure is an envelope, never a traceback ------------------------


def test_a_missing_plan_file_is_a_coded_envelope(project):
    proc = run_tan(
        "build", "--plan-from", str(project / "nope.json"), "--format", "json", cwd=project
    )
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["ok"] is False
    assert [i["code"] for i in env["issues"]] == ["build.plan-unavailable"]
    assert "Traceback" not in proc.stderr


def test_a_deleted_working_directory_still_produces_an_envelope(tmp_path, monkeypatch):
    """tan-cli#488 defect 8: the resolution prologue (`Path.cwd()` through
    `resolve_sdk_root_ladder`) used to run OUTSIDE the `try`/`except` that
    turns a raise into the `build.internal-failure` envelope -- reachable
    whenever the working directory is removed out from under the process (a
    cleanup script racing a `tan build` run in the same shell). Reproduced
    exactly as the CLI sees it: chdir into a directory, delete it, then spawn
    the real subprocess with no explicit `cwd=` so it inherits the deleted
    one, mirroring `doctor_cmd`'s identical regression test.

    That real-deletion repro is POSIX-only by construction, not a test gap:
    a directory that is any process's current working directory holds an
    implicit handle the Windows kernel will not let ANY process -- including
    the one sitting in it -- remove (`shutil.rmtree` raises `PermissionError:
    [WinError 32] The process cannot access the file because it is being used
    by another process`, before a subprocess is ever spawned). POSIX's rmdir
    has no such restriction, which is the whole premise this test exercises.
    On Windows the state genuinely cannot be constructed, so this reproduces
    the SAME guarded code path -- `build_cmd.build`'s `Path.cwd()` resolution
    prologue turning a raise into `build.internal-failure` -- through a direct
    in-process invocation with `Path.cwd` mocked to raise instead, matching
    `doctor_cmd`/`validate_cmd`/`flash_cmd`'s sibling tests for the identical
    defect. The property under test (the guard's own behaviour) is platform-
    independent even though the real-deletion construction is not.
    """
    if os.name == "nt":
        import typer
        from typer.testing import CliRunner

        from tan.commands import build_cmd

        def raise_gone():
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr(build_cmd.Path, "cwd", staticmethod(raise_gone))
        app = typer.Typer()
        app.command("build")(build_cmd.build)
        result = CliRunner().invoke(app, ["--format", "json"])

        env_doc = json.loads(result.stdout)
        assert env_doc["ok"] is False
        assert result.exit_code == env_doc["exitCode"] == 5, env_doc
        assert env_doc["project"] == {"root": None, "boardYaml": None}, env_doc
        assert any(
            i["code"] == "build.internal-failure" for i in env_doc["issues"]
        ), env_doc["issues"]
        return

    gone = tmp_path / "gone_dir_build"
    gone.mkdir()
    prev_cwd = os.getcwd()
    os.chdir(gone)
    try:
        shutil.rmtree(gone)
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(PACKAGE_ROOT), *([p] if (p := os.environ.get("PYTHONPATH")) else [])]
            ),
        }
        proc = subprocess.run(
            [sys.executable, "-m", "tan", "build", "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    finally:
        os.chdir(prev_cwd)

    env_doc = envelope_of(proc)
    assert env_doc["ok"] is False
    assert proc.returncode == env_doc["exitCode"] == 5, env_doc
    assert env_doc["project"] == {"root": None, "boardYaml": None}, env_doc
    assert any(i["code"] == "build.internal-failure" for i in env_doc["issues"]), env_doc["issues"]
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize(
    "encode",
    [
        # What Windows PowerShell 5.1 actually writes for `tan build --plan
        # --format json > plan.json`: UTF-16 with a BOM, whose leading 0xFF is
        # not valid UTF-8.
        lambda doc: json.dumps(doc).encode("utf-16"),
        # A lone invalid byte anywhere in the file -- a truncated download, a
        # file mangled by a transfer.
        lambda doc: b"\xff" + json.dumps(doc).encode("utf-8"),
    ],
    ids=["utf-16-bom", "invalid-byte"],
)
def test_an_undecodable_plan_file_is_a_bad_input_not_a_tan_bug(project, encode):
    # `UnicodeDecodeError` is a ValueError, NOT an OSError, so the original
    # `except OSError` around `read_text` missed it and the catch-all reported
    # a bad INPUT as `build.internal-failure` at exit 5 -- tan blaming itself
    # for a file it was handed.
    #
    # Not an exotic path: `--plan-from` is the replay half of the
    # capture-then-replay loop whose capture half is the redirect above. Rust
    # answers `build.plan-unavailable` at exit 1.
    plan = project / "plan.json"
    plan.write_bytes(encode(two_slice_plan(ALL_ARTEFACTS)))
    proc = run_tan("build", "--plan-from", str(plan), "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-unavailable"]
    assert "Traceback" not in proc.stderr


def _mutate(doc, path, value):
    """Set a dotted `path` inside a plan doc, so a case can name the field it
    breaks instead of rebuilding the whole document."""
    node = doc
    *parents, leaf = [int(k) if k.isdigit() else k for k in path.split(".")]
    for key in parents:
        node = node[key]
    node[leaf] = value
    return doc


@pytest.mark.parametrize(
    "field,value",
    [
        # `enumerate(raw["slices"])` on a scalar -> TypeError -> exit 5.
        ("slices", 5),
        ("slices", {"m33": {}}),
        # A slice that is not an object: `"coreId" not in 5` -> TypeError.
        ("slices.0", 5),
        # The forward-compatibility trap: `PolicyAction(raw)` -> ValueError.
        # The day the SDK adds a fourth action, EVERY build on that SDK
        # reported a tan bug instead of a coded refusal.
        ("executionPolicy.missingTool", "retry"),
        ("executionPolicy", "skip-everything"),
        # `warnings` is copied verbatim to `data.warnings`: a consumer doing
        # `data.warnings ?? []` then `.map()` breaks on a string.
        ("warnings", "oops"),
        # Scalars Rust types as String. `boardYaml` as an int reaches
        # `str.replace` in the token pass; an unhashable `backend` reaches
        # `in KNOWN_BACKENDS`. Both were AttributeError/TypeError at exit 5.
        ("boardYaml", 7),
        ("sdkCommit", 12345),
        ("slices.0.backend", ["zephyr"]),
        ("slices.0.coreId", None),
    ],
    ids=lambda v: str(v)[:24],
)
def test_a_structurally_broken_plan_is_refused_not_reported_as_a_tan_bug(project, field, value):
    # Every one of these used to land in the exit-5 `build.internal-failure`
    # catch-all -- tan blaming itself for a plan it was handed. Rust's serde
    # refuses each as `build.plan-invalid` at exit 1, and so must this: the
    # guard belongs at the shared parse site, not in each caller.
    plan = write_plan(project, _mutate(two_slice_plan(ALL_ARTEFACTS), field, value))
    proc = run_tan("build", "--plan-from", str(plan), "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-invalid"], env["issues"]
    assert "Traceback" not in proc.stderr


def test_an_unparseable_plan_exits_1_not_2(project):
    # DO NOT "fix" this to 2. A plan that will not parse reads like a
    # validation failure, but the shipped binary reports RuntimeFailure --
    # `crates/tan-cli/src/commands/build/plan_modes.rs:140-146` and
    # `native.rs:110-116` -- and the exit ladder is frozen for this port.
    # The consumer makes the difference load-bearing rather than cosmetic:
    # `alp-sdk-vscode/src/alpCli/service.ts:253-259` renders exit 2 as
    # `severity: "warning"` and exit 1 as `"error"`, so 2 would show a plan
    # that cannot be built as a yellow banner instead of a failure.
    plan = project / "plan.json"
    plan.write_text("{not json at all", encoding="utf-8", newline="")
    proc = run_tan("build", "--plan-from", str(plan), "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert env["exitCode"] == 1
    assert [i["code"] for i in env["issues"]] == ["build.plan-invalid"]
    assert "Traceback" not in proc.stderr


def test_an_unknown_plan_path_mode_exits_1_from_the_substitution_pass_too(project):
    # The SAME `build.plan-invalid` code, raised by a different module
    # (`token_substitution.py`, not `build_plan.py`). One code must not mean
    # two different exit codes depending on which module raised it.
    #
    # `--materialise`, because the substitution pass only runs for a mode that
    # puts something on disk or in an argv -- the oracle shows a `planPathMode:
    # legacy` plan at exit 0 under a bare `--plan-from` (measured) and only
    # refuses it once asked to materialise it.
    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["planPathMode"] = "legacy"
    plan = write_plan(project, doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--materialise", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-invalid"]


def test_an_unsupported_schema_version_is_refused_not_hand_ported(project):
    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["schemaVersion"] = 2
    plan = write_plan(project, doc)
    proc = run_tan("build", "--plan-from", str(plan), "--format", "json", cwd=project)

    env = envelope_of(proc)
    # Exit 1 for the same reason as the case above: a refused schemaVersion
    # takes Rust's `build.plan-invalid` ladder position, not `validate`'s.
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-unsupported-schema"]


def test_a_tokened_plan_with_no_sdk_refuses_and_writes_nothing(project):
    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["planPathMode"] = "tokened"
    doc["sharedArtefacts"] = [
        {"path": "build/generated/alp/system_ipc.h", "contents": "SDK=${SDK_ROOT}\n"}
    ]
    plan = write_plan(project, doc)
    proc = run_tan(
        "build",
        "--plan-from",
        str(plan),
        "--materialise",
        "--board-yaml",
        "board.yaml",
        "--format",
        "json",
        cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.sdk-root-unresolved"]
    # Substituting an unresolved ${SDK_ROOT} with "" would sail past the
    # leftover-token guard; nothing may reach disk instead.
    assert not (project / "build" / "generated" / "alp" / "system_ipc.h").exists()


def test_the_default_invocation_substitutes_an_absolute_project_root(project, tmp_path):
    """`cd <project> && tan build` -- the documented happy path, with no
    `--board-yaml` and no `--build-root`.

    ${PROJECT_ROOT} must come out ABSOLUTE. It is substituted here but CONSUMED
    somewhere else entirely: a slice runs its command in `<root>/build/<slice>`,
    and Zephyr resolves `-DEXTRA_CONF_FILE` against the APPLICATION source dir,
    which for a stock-shim slice is inside the SDK checkout. While these
    defaults were kept in their as-passed form, ${PROJECT_ROOT} resolved to the
    literal `"."` and a real `tan build` in exactly this shape produced
    `<sdk>/firmware/alp-stock-shim/./build/<slice>/alp.conf: File not found`
    and `ERROR: . doesn't contain a CMakeLists.txt` -- every zephyr slice dead,
    on the one invocation a customer actually types.
    """
    sdk = tmp_path / "sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")

    doc = two_slice_plan(())
    doc["planPathMode"] = "tokened"
    doc["sharedArtefacts"] = []
    # Only the `command: null` slice, so this case spawns nothing at all; its
    # config artefact is the readout of what ${PROJECT_ROOT} became.
    doc["slices"] = [doc["slices"][1]]
    doc["slices"][0]["configArtefacts"] = [
        {"path": "build/zzz_nocmd-zephyr/alp.conf", "contents": "ROOT=${PROJECT_ROOT}\n"}
    ]
    plan = write_plan(project, doc)

    proc = run_tan(
        "build", "--plan-from", str(plan), "--materialise", "--sdk-root", str(sdk),
        "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 0, env
    written = (project / "build" / "zzz_nocmd-zephyr" / "alp.conf").read_text(encoding="utf-8")
    root = written.split("=", 1)[1].strip()
    assert Path(root).is_absolute(), f"${{PROJECT_ROOT}} must be absolute, got {root!r}"
    # Both sides of the divergence guard resolve together, so they stay
    # lexically equal -- resolving only one is how that guard starts firing on
    # a project that is perfectly fine.
    assert env["project"]["root"] == root


def test_relative_board_yaml_anchors_on_project_not_the_real_cwd(project):
    """`--project app --board-yaml board.yaml` must resolve `board.yaml`
    relative to `<cwd>/app` (the `--project`-joined workspace root), NEVER the
    real cwd -- matching the Rust oracle's `resolve_board_yaml_path`
    (`crates/tan-core/src/project.rs:198-208`, which joins a relative
    configured path onto `workspace_root`).

    A board.yaml sits in BOTH the real cwd and `app/` here, so a re-anchor
    onto the real cwd (the pre-fix bug: `_abs_posix` is purely lexical
    `os.path.abspath`, which anchors on `os.getcwd()`) would silently resolve
    to the WRONG one without any error -- planning and building the wrong
    project. Verified against the oracle in exactly this shape: `tan --project
    app build --board-yaml board.yaml --format json` reports `project.root` /
    `project.boardYaml` under `<cwd>/app`, not `<cwd>`.
    """
    app = project / "app"
    app.mkdir()
    (app / "board.yaml").write_text("som:\n  sku: E1M-TEST-APP\n", encoding="utf-8")
    # The decoy: a DIFFERENT board.yaml in the real cwd, so a re-anchor onto it
    # would silently succeed instead of loudly failing.
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST-CWD-DECOY\n", encoding="utf-8")

    proc = run_tan(
        "--project", "app", "build", "--board-yaml", "board.yaml", "--format", "json",
        cwd=project,
    )
    env = envelope_of(proc)
    # No SDK is configured, so this refuses at the planning step -- but
    # `project` is resolved and reported BEFORE that refusal (build_cmd.build),
    # which is exactly the field this anchor bug corrupted.
    assert env["issues"][0]["code"] == "build.plan-unavailable", env
    # `os.path.abspath`, not `.resolve()`: matches `_abs_posix`, which is
    # deliberately lexical (see its docstring) so a symlinked tmp dir cannot
    # make this assertion diverge from what the command itself computes.
    expected_root = os.path.abspath(str(app)).replace("\\", "/")
    assert env["project"]["root"] == expected_root, env["project"]
    assert env["project"]["boardYaml"] == f"{expected_root}/board.yaml", env["project"]


def test_an_unwritable_build_root_is_a_write_failure(project):
    doc = two_slice_plan(ALL_ARTEFACTS)
    # A shared artefact whose parent directory is an existing FILE: mkdir of
    # the parent raises OSError on every platform.
    (project / "blocker").write_text("", encoding="utf-8", newline="")
    doc["sharedArtefacts"] = [{"path": "blocker/system_ipc.h", "contents": "x\n"}]
    plan = write_plan(project, doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--materialise", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert proc.returncode == 3, env
    assert [i["code"] for i in env["issues"]] == ["build.materialise-failed"]
    assert "Traceback" not in proc.stderr


def test_an_artefact_escaping_the_build_root_is_refused(project):
    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["sharedArtefacts"] = [{"path": "../escaped.h", "contents": "x\n"}]
    plan = write_plan(project, doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--materialise", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert proc.returncode == 3, env
    assert [i["code"] for i in env["issues"]] == ["build.materialise-failed"]
    assert not (project.parent / "escaped.h").exists()


def test_an_unknown_backend_is_named_and_fails_by_default(project):
    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["slices"][0]["backend"] = "native"
    plan = write_plan(project, doc)
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project
    )

    env = envelope_of(proc)
    assert proc.returncode == 1, env
    backend_issue = next(i for i in env["issues"] if i["code"] == "build.unknown-backend")
    assert backend_issue["severity"] == "error"
    assert "native" in backend_issue["message"]
    # Never dropped -- still reported, as failed.
    assert env["data"]["slices"][0]["status"] == "failed"


def test_no_plan_and_no_sdk_is_a_coded_envelope_not_a_traceback(project):
    # The planner path with nothing to plan from. The message must name the
    # way out, and the failure must still be an envelope.
    proc = run_tan("build", "--format", "json", cwd=project)
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-unavailable"]
    assert "--sdk-root" in env["issues"][0]["message"]
    assert "Traceback" not in proc.stderr


def test_an_unresolvable_explicit_sdk_root_is_treated_as_no_sdk_at_all(project):
    # tan-cli#257/#258: a bogus `--sdk-root` used to be carried straight
    # through as `sdk.sourceTier: "sdkRootFlag"` (`resolve_sdk_root_ladder`
    # reports an explicit flag UNVALIDATED, by design, for callers that only
    # report the tier), reach `_emit_plan` as a non-None `sdk_root`, and get
    # refused for the NEXT missing thing instead -- `no board.yaml found`,
    # in a directory with no board.yaml either -- with an extra `sdk` key the
    # oracle never emits on this path. Measured against the oracle
    # (`target/debug/tan.exe build --sdk-root ./nowhere --format json`): it
    # refuses with `build.plan-unavailable` "no alp-sdk checkout found", exit
    # 1, and no `sdk` key at all. A flag that silently changes meaning (SDK
    # problem read as a project problem) is worse than one that fails
    # outright.
    proc = run_tan("build", "--sdk-root", "./nowhere", "--format", "json", cwd=project)
    env = envelope_of(proc)
    assert proc.returncode == 1, env
    assert [i["code"] for i in env["issues"]] == ["build.plan-unavailable"], env["issues"]
    assert "no board.yaml" not in env["issues"][0]["message"]
    assert "sdk" not in env
    assert env["data"] is None
    assert "Traceback" not in proc.stderr


def test_build_resolves_the_sdk_tan_init_pinned_with_no_sdk_root_flag_and_no_env_var(
    project, monkeypatch
):
    # The worst reported CX defect: `tan init` writes `<project>/.alp/sdk-path`
    # naming the SDK it just pinned, but `tan build` used to jump straight
    # from `--sdk-root` to the positional (sibling/child/ancestor) walk and
    # never read that pointer at all -- so a customer running `tan init` then
    # `tan build` in the SAME directory, with no `--sdk-root` and even with
    # `ALP_SDK_ROOT` exported, got "no alp-sdk checkout found" with the
    # checkout sitting right there in `.alp/sdk-path`.
    monkeypatch.delenv("ALP_SDK_ROOT", raising=False)

    # An SDK checkout that is deliberately NOT a sibling/child/ancestor of
    # `project` -- the positional walk must be unable to find it any other
    # way, so a passing assertion proves the `.alp/sdk-path` pin was read.
    sdk = project.parent / "elsewhere-sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8", newline="")

    alp_dir = project / ".alp"
    alp_dir.mkdir()
    (alp_dir / "sdk-path").write_text(
        json.dumps({"sdkPath": str(sdk)}), encoding="utf-8", newline=""
    )
    # The plan's boardYaml must name a file once an SDK resolves (tan-cli#1647).
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")

    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build",
        "--plan-from",
        str(plan),
        "--execute",
        "--board-yaml",
        "board.yaml",
        "--format",
        "json",
        cwd=project,
    )

    env = envelope_of(proc)
    # The marker-only SDK cannot emit a system-manifest (tan-cli#1664).
    assert_built_but_no_manifest(proc, env)
    assert env["sdk"]["root"].replace("\\", "/") == str(sdk).replace("\\", "/")
    assert env["sdk"]["sourceTier"] == "projectPin"


def test_alp_sdk_root_env_is_not_a_discovery_tier(project, monkeypatch):
    # `ALP_SDK_ROOT` is deliberately NOT read back for discovery: the oracle's
    # `SdkSourceTier` (`crates/tan-core/src/sdk.rs`) is a closed five-value
    # enum with no slot for it, and `util.rs::resolve_sdk_root` only ever
    # WRITES that variable into a build slice's env. An earlier version of
    # this port's ladder invented a sixth `envAlpSdkRoot` tier to read it
    # back -- reverted, because it changed `sdk.sourceTier`'s wire values to
    # something no consumer (the vscode extension, `tan sdk current --json`)
    # knows. The `.alp/sdk-path` project pin (see the test above) is the
    # tier that makes `tan init && tan build` compose; this proves an
    # exported `ALP_SDK_ROOT` alone -- no pin, no positional match -- still
    # resolves nothing.
    sdk = project.parent / "env-only-sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8", newline="")
    monkeypatch.setenv("ALP_SDK_ROOT", str(sdk))

    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build",
        "--plan-from",
        str(plan),
        "--execute",
        "--board-yaml",
        "board.yaml",
        "--format",
        "json",
        cwd=project,
    )

    env = envelope_of(proc)
    # The slices still build -- `--plan-from` needs no SDK to run them -- but
    # `sdk` is OMITTED (never a phantom `envAlpSdkRoot` value), and the
    # post-build system-manifest emit, which DOES need a resolved root,
    # fails the build with exactly the "nothing resolved" reason (tan-cli#1664).
    assert_built_but_no_manifest(proc, env)
    assert "sdk" not in env
    assert "no alp-sdk checkout resolved" in proc.stderr


# --- an unresolved ${TOOLCHAIN_ROOT} is never dispatched --------------------


def _host_with_installs(tmp_path, *names):
    """Environment overrides that make the CHILD see a host with exactly
    ``names`` worth of Zephyr SDK installs (tan-cli#547).

    ``ZEPHYR_SDK_INSTALL_DIR`` is deleted, not merely unset in the parent:
    it short-circuits every other branch of the resolver, so leaving a
    developer's own value in place would make these tests measure that
    machine instead of the host they build. (`tests/conftest.py`'s autouse
    fixture already scrubs it for the parent; this keeps the intent visible
    at the one place it decides an outcome.)

    Two or more installs is the ONLY deterministic way to force an
    unresolved verdict from a child process: `/opt` is a real scan root and
    a developer box with `/opt/zephyr-sdk-0.16.5` would otherwise resolve
    where this test needs a demotion. An extra install there only pushes the
    count further past one, so the ambiguous verdict holds either way.
    """
    home = tmp_path / "toolchain-host"
    for name in names:
        (home / name).mkdir(parents=True)
    home.mkdir(exist_ok=True)
    return {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "ZEPHYR_SDK_INSTALL_DIR": None,
    }


@pytest.mark.parametrize(
    "policy,expected_exit,expected_status,expected_severity",
    # tan-cli#283: BOTH slices of this fixture end up not-succeeded here --
    # slice 0 is held/skipped by the demotion this test exists to check,
    # slice 1 (`zzz_nocmd`) is the plan's own null-command skip -- so under
    # missingTool=skip too this is a wholly-skipped build (nothing built) and
    # refuses, exit 1, same as the missingTool=fail row already did.
    [("skip", 1, "skipped", "warning"), ("fail", 1, "failed", "error")],
    ids=["missingTool=skip", "missingTool=fail"],
)
def test_a_slice_still_naming_toolchain_root_is_routed_not_spawned(
    project, tmp_path, policy, expected_exit, expected_status, expected_severity
):
    # A host with no ONE resolvable toolchain root leaves a tokened plan's
    # ${TOOLCHAIN_ROOT} literal behind in the slice's own fields. Dispatching
    # that slice would run a command with an unsubstituted token in its argv
    # -- a silent wrong-path build. It must instead take
    # `executionPolicy.missingTool`, whose default is skip: a host-
    # provisioning fact, not a plan bug (and so NOT plan-fatal, which would
    # take every OTHER slice down with it).
    #
    # tan-cli#547 changed HOW that host is arranged, not what is asserted.
    # Before the resolver landed, `toolchain_root=None` was hardcoded, so
    # every host was this host and the test needed no setup at all. Now the
    # unresolved condition has to be BUILT -- which is the whole point of the
    # issue: it must no longer be the unconditional default.
    host = _host_with_installs(tmp_path, "zephyr-sdk-0.16.5", "zephyr-sdk-1.0.1")
    sdk = project / "sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8", newline="")
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")

    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["planPathMode"] = "tokened"
    doc["executionPolicy"]["missingTool"] = policy
    doc["slices"][0]["command"]["args"] = [
        "-c",
        "print('THIS SLICE MUST NOT RUN')",
        "${TOOLCHAIN_ROOT}/bin/cmake",
    ]
    plan = write_plan(project, doc)
    proc = run_tan(
        "build",
        "--plan-from",
        str(plan),
        "--execute",
        "--board-yaml",
        "board.yaml",
        "--sdk-root",
        str(sdk),
        "--format",
        "json",
        cwd=project,
        env_overrides=host,
    )

    env = envelope_of(proc)
    assert proc.returncode == expected_exit, env
    assert env["data"]["slices"][0]["status"] == expected_status
    assert "THIS SLICE MUST NOT RUN" not in proc.stderr

    issue = next(i for i in env["issues"] if i["code"] == "build.toolchain-root-unresolved")
    assert issue["severity"] == expected_severity
    assert "TOOLCHAIN_ROOT" in issue["message"]
    # tan-cli#547: the reason names the AMBIGUITY, not "no toolchain
    # install is detectable" -- this host has two, and telling its owner to
    # install an SDK is the wrong instruction. Pre-fix both hosts got the
    # identical no-toolchain sentence, because there was only one.
    assert "several toolchain installs" in issue["message"]
    assert "zephyr-sdk-0.16.5" in issue["message"]
    assert "zephyr-sdk-1.0.1" in issue["message"]

    # The OTHER slice is untouched by one slice's provisioning gap.
    assert env["data"]["slices"][1]["status"] == "skipped"


def test_a_slice_naming_toolchain_root_builds_on_a_host_that_has_one(project, tmp_path):
    """tan-cli#547's headline, end to end and BOTH ways: the same tokened
    plan the case above demotes must SUBSTITUTE and dispatch on a host that
    has a toolchain.

    PRE-FIX this fails. `build_cmd._build` passed `toolchain_root=None`
    unconditionally (with a comment claiming resolution was lazy and only
    unresolvable hosts demoted), so this slice demoted here too: measured
    pre-fix, `data.slices[0].status` was `"skipped"`, a
    `build.toolchain-root-unresolved` issue was present, and the sentinel
    below was NOT in the substituted argv because the slice never ran.
    A test that only checked "demotes when unresolvable" -- which is what the
    suite had -- passed unchanged against the broken tree, which is why the
    issue asks for this one by name.

    The host is arranged with `ZEPHYR_SDK_INSTALL_DIR`, not with a scanned
    install: the env var short-circuits `/opt`, so the outcome does not
    depend on whether the machine running this suite happens to have an SDK
    of its own."""
    sdk = project / "sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("", encoding="utf-8", newline="")
    (project / "board.yaml").write_text("som:\n  sku: E1M-TEST\n", encoding="utf-8")
    toolchain = tmp_path / "zephyr-sdk-1.0.1"
    toolchain.mkdir()

    doc = two_slice_plan(ALL_ARTEFACTS)
    doc["planPathMode"] = "tokened"
    doc["slices"][0]["command"]["args"] = [
        "-c",
        "import sys; print('RESOLVED ' + sys.argv[1])",
        "${TOOLCHAIN_ROOT}/bin/cmake",
    ]
    plan = write_plan(project, doc)
    proc = run_tan(
        "build",
        "--plan-from",
        str(plan),
        "--execute",
        "--board-yaml",
        "board.yaml",
        "--sdk-root",
        str(sdk),
        "--format",
        "json",
        cwd=project,
        env_overrides={
            "HOME": str(tmp_path / "empty-home"),
            "USERPROFILE": str(tmp_path / "empty-home"),
            "ZEPHYR_SDK_INSTALL_DIR": str(toolchain),
        },
    )

    env = envelope_of(proc)
    assert [i for i in env["issues"] if i["code"] == "build.toolchain-root-unresolved"] == []
    assert env["data"]["slices"][0]["status"] != "skipped", env
    # The substituted value reached the argv -- not the literal token, and
    # not the empty string (which would have made it the HOST root `/bin`).
    #
    # `str(toolchain)`, NOT `as_posix()`: `ZEPHYR_SDK_INSTALL_DIR` is returned
    # VERBATIM (measured against the oracle -- a trailing slash survives), so
    # on Windows the substituted value carries the backslashes this test set,
    # and asserting the posix spelling would fail there for a reason that has
    # nothing to do with the code under test.
    assert f"RESOLVED {toolchain}/bin/cmake" in proc.stderr, proc.stderr
    assert "${TOOLCHAIN_ROOT}" not in proc.stderr


# --- tan-cli#483: cores.<id>.app must resolve to a real directory -----------


def _app_dir_slice(core_id, backend, app_dir, command=None):
    """One slice naming `cores.<id>.app`'s RESOLVED path (`appDir` -- what
    `tan.core.build_plan.Slice.app_dir` carries) directly, the way a real
    plan does once the planner has already resolved `./nope` against the
    project root. `command`, when given, is a real tool a test can prove
    never ran."""
    return {
        "coreId": core_id,
        "backend": backend,
        "buildDir": f"build/{core_id}",
        "appDir": app_dir,
        "configArtefacts": [],
        "toolchain": {"id": backend},
        "artifacts": {"elf": None},
        "debug": {"console": "rtt"},
        "command": command,
        "env": {},
        "envAppendPath": {},
    }


def _app_dir_plan(*slices):
    return {
        "schemaVersion": 1,
        "generatedBy": "tests/commands/test_build_command.py",
        "boardYaml": "board.yaml",
        "sku": "E1M-TEST",
        "buildRoot": "build",
        "executionPolicy": {
            "unknownBackend": "fail",
            "missingTool": "skip",
            "nullCommand": "skip",
        },
        "sharedArtefacts": [],
        "warnings": [],
        "slices": list(slices),
    }


def test_a_missing_app_dir_is_refused_naming_the_core_and_path_not_dispatched(project):
    """The repro at the heart of tan-cli#483: `cores.m55_hp.app` names a
    directory that was never created. BEFORE the fix this fell through to
    `west`/the slice's own command with the PROJECT ROOT silently
    substituted; the command below would print a sentinel this test can
    prove escaped to stderr if it ever ran -- it must not.

    PRE-FIX: this fails -- `data.slices[0].status` was `"succeeded"` (or a
    late CMake-style failure with neither the core id nor the path named),
    no `build.app-dir-missing` issue existed at all, and the sentinel WAS
    printed. Verified by running this test against the pre-fix tree (no
    `_missing_app_dirs` call in `_dispatch`): it failed on the
    `next(i for i in env["issues"] if i["code"] == "build.app-dir-missing")`
    lookup with `StopIteration`, and the sentinel assertion below also
    failed -- the command really did run."""
    missing_app = project / "nope"
    assert not missing_app.exists()
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "m55_hp",
                "zephyr",
                str(missing_app),
                command={
                    "tool": sys.executable,
                    "args": ["-c", "print('THIS SLICE MUST NOT RUN')"],
                    "cwd": None,
                },
            )
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert proc.returncode == 1  # ExitCode.RUNTIME_FAILURE
    assert env["data"]["slices"][0]["status"] == "failed"
    assert "THIS SLICE MUST NOT RUN" not in proc.stdout
    assert "THIS SLICE MUST NOT RUN" not in proc.stderr

    issue = next(i for i in env["issues"] if i["code"] == "build.app-dir-missing")
    assert issue["severity"] == "error"
    assert "m55_hp" in issue["message"]
    assert str(missing_app) in issue["message"]


def test_a_bad_app_dir_on_one_core_does_not_block_the_others_build(project):
    """The multi-core case tan-cli#483 asks about explicitly: one core's
    `app:` is bad, the sibling's is fine -- the fine one still builds, not
    just gets reported alongside a whole-plan refusal. Matches the SAME
    per-slice precedent `test_a_slice_still_naming_toolchain_root_is_routed_
    not_spawned` above already proves for a `${TOOLCHAIN_ROOT}` demotion,
    not a third convention.

    A THIRD slice, `zzz_nocmd`, carries no `app:` at all (`appDir: None`,
    `command: None`) -- the pre-existing null-command shape, unrelated to
    this bug (tan-cli#483 is explicit these must not be conflated). It stays
    `"skipped"` with no `build.app-dir-missing` issue either side of this
    fix: `_missing_app_dirs` is guarded on `app_dir is not None`, so a
    missing `app:` key never reaches it. Folded into this same case, not a
    standalone one, because a standalone assertion here is true on BOTH
    sides of the fix and proves nothing about it by itself -- bundled with
    the two assertions below that DO flip, it stays a real regression
    guard on the fix rather than a test that would pass unchanged forever.

    PRE-FIX: `data.slices[1].status` (the good core) and `slices[2].status`
    (the no-`app:` core) are unaffected either way by this bug -- what
    PRE-FIX actually gets wrong is `slices[0]`, which this test shares with
    the single-slice case above. This case exists to prove the FIX does not
    regress either untouched slice while refusing the bad one -- i.e. it
    pins the "just that slice" half of the two-way question tan-cli#483
    poses, which an implementation that refused the WHOLE build (a real
    alternative reading of "fails fast") would fail: `slices[1].status`
    would be `"skipped"`/absent rather than `"ok"`. Verified failing
    pre-fix (no `_missing_app_dirs` call in `_dispatch`): `slices[0].status`
    was `"succeeded"`->`"ok"` (dispatched, wrongly) and the sentinel WAS on
    stderr; `slices[1]`/`slices[2]` were already correct either way, exactly
    as this docstring says."""
    good_app = project / "src"
    good_app.mkdir()
    bad_app = project / "src_hp"
    assert not bad_app.exists()
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "m55_hp",
                "zephyr",
                str(bad_app),
                command={
                    "tool": sys.executable,
                    "args": ["-c", "print('THIS SLICE MUST NOT RUN')"],
                    "cwd": None,
                },
            ),
            _app_dir_slice(
                "m55_he",
                "baremetal",
                str(good_app),
                command={"tool": sys.executable, "args": ["-c", "print(1)"], "cwd": None},
            ),
            _app_dir_slice("zzz_nocmd", "zephyr", None, command=None),
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    slices = {s["coreId"]: s for s in env["data"]["slices"]}
    assert slices["m55_hp"]["status"] == "failed"
    assert slices["m55_he"]["status"] == "ok"
    assert slices["zzz_nocmd"]["status"] == "skipped"
    assert "THIS SLICE MUST NOT RUN" not in proc.stdout
    assert "THIS SLICE MUST NOT RUN" not in proc.stderr
    app_dir_issues = [i for i in env["issues"] if i["code"] == "build.app-dir-missing"]
    assert len(app_dir_issues) == 1
    assert "m55_hp" in app_dir_issues[0]["message"]


def test_a_bad_app_dir_is_checked_for_baremetal_too(project):
    """The schema's own scope (`metadata/schemas/board.schema.json`
    `$defs/core_entry/properties/app`) names `os: baremetal` alongside
    `os: zephyr` -- this proves the check is not zephyr-only."""
    missing_app = project / "nope"
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "mcu", "baremetal", str(missing_app),
                command={"tool": sys.executable, "args": ["-c", "print(1)"], "cwd": None},
            )
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert env["data"]["slices"][0]["status"] == "failed"
    issue = next(i for i in env["issues"] if i["code"] == "build.app-dir-missing")
    assert "mcu" in issue["message"]
    assert str(missing_app) in issue["message"]


def test_a_slice_with_no_command_is_not_reported_for_its_unread_app_dir(project):
    """tan-cli#483 review round: a slice the planner already refused a
    command for (`command: null` -- `board-tree-missing`,
    `yocto-recipe-missing`, `no-command`, ...) must not have
    `build.app-dir-missing` fire over its `app:`, bad or not -- nothing was
    ever going to dispatch for that slice, so its `app:` is never consumed.
    Reporting the app-dir reason anyway would mask the planner's own
    (already-warned) reason and flip an otherwise-`ok` build's exit code
    over a path nothing was going to read. The only error left is the
    scratch plan's missing system-manifest (tan-cli#1664)."""
    good_app = project / "src"
    good_app.mkdir()
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "mcu", "baremetal", str(good_app),
                command={"tool": sys.executable, "args": ["-c", "print(1)"], "cwd": None},
            ),
            _app_dir_slice("m33", "zephyr", str(project / "nope"), command=None),
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    statuses = {s["coreId"]: s["status"] for s in env["data"]["slices"]}
    assert statuses == {"mcu": "ok", "m33": "skipped"}
    assert not any(i["code"] == "build.app-dir-missing" for i in env["issues"])


def test_a_relative_app_dir_is_anchored_on_the_build_root_not_the_process_cwd(project):
    """tan-cli#483 review round: `appDir` is a plan field like any other
    relative path in the plan (issue #596's anchoring contract) -- it must
    resolve against `--build-root`, never the tan PROCESS's own CWD.
    Reproduced pre-fix: invoking from the project's PARENT with an explicit
    `--build-root` pointing back at the project reported the slice's `src/`
    (which genuinely exists, right there under the build root) as missing,
    having resolved `"src"` against the parent instead."""
    good_app = project / "src"
    good_app.mkdir()
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "m55_he", "baremetal", "src",
                command={"tool": sys.executable, "args": ["-c", "print(1)"], "cwd": None},
            )
        ),
    )
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--build-root", str(project),
        "--format", "json", cwd=project.parent,
    )

    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    assert env["data"]["slices"][0]["status"] == "ok"
    assert not any(i["code"] == "build.app-dir-missing" for i in env["issues"])


def test_a_missing_relative_app_dir_names_the_build_root_anchored_absolute_path(project):
    """The negative half of the anchoring case above: a relative `appDir`
    that really is missing must be refused naming the ANCHORED ABSOLUTE
    path (`<build_root>/nope`), not the bare relative spelling the plan
    carries -- a bare `"nope"` is exactly the "the real path is never
    named" symptom tan-cli#483 exists to end."""
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "m55_he", "zephyr", "nope",
                command={
                    "tool": sys.executable,
                    "args": ["-c", "print('THIS SLICE MUST NOT RUN')"],
                    "cwd": None,
                },
            )
        ),
    )
    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--build-root", str(project),
        "--format", "json", cwd=project.parent,
    )

    env = envelope_of(proc)
    assert env["data"]["slices"][0]["status"] == "failed"
    assert "THIS SLICE MUST NOT RUN" not in proc.stdout
    assert "THIS SLICE MUST NOT RUN" not in proc.stderr
    issue = next(i for i in env["issues"] if i["code"] == "build.app-dir-missing")
    assert str(project / "nope") in issue["message"]
    # Not the bare relative spelling on its own -- the whole point of the fix.
    assert issue["message"] != "core `m55_he`: app directory does not exist: nope"


def test_an_app_dir_that_is_a_regular_file_is_named_not_a_directory(project):
    """tan-cli#483 review round (minor): `Path.is_dir()` is also `False` for
    an existing regular file -- `_missing_app_dirs` must not call that "does
    not exist" (a user staring at a path they can `ls` will not trust the
    tool). Distinguished via `.exists()` first."""
    app_file = project / "app.c"
    app_file.write_text("", encoding="utf-8")
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice(
                "mcu", "baremetal", str(app_file),
                command={
                    "tool": sys.executable,
                    "args": ["-c", "print('THIS SLICE MUST NOT RUN')"],
                    "cwd": None,
                },
            )
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert env["data"]["slices"][0]["status"] == "failed"
    assert "THIS SLICE MUST NOT RUN" not in proc.stdout
    assert "THIS SLICE MUST NOT RUN" not in proc.stderr
    issue = next(i for i in env["issues"] if i["code"] == "build.app-dir-missing")
    assert "is not a directory" in issue["message"]
    assert "does not exist" not in issue["message"]
    assert str(app_file) in issue["message"]


# --- tan-cli#517: the app-dir parent fallback is announced, never silent ----


def _sources_only_project(project, core_dirs=("src",)):
    """The shipped convention: ONE `CMakeLists.txt` at the project root doing
    `target_sources(app PRIVATE src/main.c)`, with `cores.<id>.app` pointing
    at a sources subdirectory that carries no `CMakeLists.txt` of its own.
    96 of 105 enabled app-carrying core entries across alp-sdk `dev`'s own
    examples have exactly this shape."""
    (project / "CMakeLists.txt").write_text("", encoding="utf-8", newline="")
    made = []
    for name in core_dirs:
        d = project / name
        d.mkdir()
        made.append(d)
    return made


_ECHOING_COMMAND = {
    "tool": sys.executable,
    "args": ["-c", "print('SLICE RAN')"],
    "cwd": None,
}


def test_the_app_dir_parent_fallback_is_announced_naming_both_paths(project):
    """The fix for tan-cli#517. `cores.m55_hp.app` names a real directory
    with no `CMakeLists.txt`, so the planner points `west build` at its
    PARENT. That still HAPPENS -- refusing it would break 91% of the SDK's
    own examples and the issue rules a refusal out in as many words -- but it
    must be visible in `issues[]`, naming the configured path AND the
    substituted one.

    PRE-FIX this fails: `build.app-dir-substituted` did not exist, the
    envelope carried `issues: []`, and the only trace of the substitution was
    inside the frozen planner. Verified against the pre-fix tree -- the
    `next(...)` lookup below raised `StopIteration`.

    The slice must still DISPATCH: this is an advisory, not a hold. Proven by
    the sentinel on stderr rather than by an exit code -- a `zephyr` slice
    whose stand-in command produces no Zephyr output trips the port's own
    post-build "this never loaded Zephyr" check (`build.slice-failed`), which
    is unrelated to this issue and would be asserted away here. `zephyr` is
    not negotiable for this case: it is the only backend whose app dir the
    planner substitutes at all."""
    (src,) = _sources_only_project(project)
    plan = write_plan(
        project,
        _app_dir_plan(_app_dir_slice("m55_hp", "zephyr", str(src), command=_ECHOING_COMMAND)),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert "SLICE RAN" in proc.stderr, env
    assert env["data"]["slices"][0]["status"] != "skipped", env
    assert [i for i in env["issues"] if i["code"] == "build.app-dir-missing"] == []

    issue = next(i for i in env["issues"] if i["code"] == "build.app-dir-substituted")
    assert issue["severity"] == "info"
    assert "m55_hp" in issue["message"]
    # BOTH paths. Naming only the substituted one would read identically to a
    # correctly-configured self-contained app dir.
    assert str(src) in issue["message"]
    assert str(project) in issue["message"]


def test_the_multicore_typo_that_builds_the_other_cores_app_is_named(project):
    """The harm tan-cli#517 is actually about. Two cores, each with its own
    self-contained app dir; one core's `app:` is a typo that still names an
    existing directory (`docs/`). The fallback lands it on the project root
    -- where the OTHER core's application lives -- and the build succeeds
    against the wrong tree.

    PRE-FIX: `issues[]` carried nothing at all about the app directory --
    nothing anywhere said the configured directory was not the one built.
    The sibling core is untouched either way; what flips is that the typo is
    now named. Asserted on `issues[]` and not on the exit code for the same
    reason as the case above."""
    _sources_only_project(project, core_dirs=("docs",))
    good = project / "m33_sm"
    good.mkdir()
    (good / "CMakeLists.txt").write_text("", encoding="utf-8", newline="")
    plan = write_plan(
        project,
        _app_dir_plan(
            _app_dir_slice("m55_hp", "zephyr", str(project / "docs"), command=_ECHOING_COMMAND),
            _app_dir_slice("m33_sm", "zephyr", str(good), command=_ECHOING_COMMAND),
        ),
    )
    proc = run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)

    env = envelope_of(proc)
    announced = [i for i in env["issues"] if i["code"] == "build.app-dir-substituted"]
    assert len(announced) == 1, env["issues"]
    assert "m55_hp" in announced[0]["message"]
    assert str(project / "docs") in announced[0]["message"]
    # The self-contained sibling is used verbatim, so nothing is announced
    # for it -- an announcement per core would be noise, not signal.
    assert "m33_sm" not in announced[0]["message"]


def test_a_self_contained_app_dir_is_never_announced(project):
    """The multicore convention: `app:` points straight at a directory that
    carries its own `CMakeLists.txt`, so `_zephyr_app_dir` uses it verbatim.
    Nothing was substituted, so there is nothing to say -- and saying it
    anyway would make the advisory meaningless."""
    (project / "CMakeLists.txt").write_text("", encoding="utf-8", newline="")
    app = project / "m33_sm"
    app.mkdir()
    (app / "CMakeLists.txt").write_text("", encoding="utf-8", newline="")
    plan = write_plan(
        project,
        _app_dir_plan(_app_dir_slice("m33_sm", "zephyr", str(app), command=_ECHOING_COMMAND)),
    )
    env = envelope_of(
        run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)
    )
    assert [i for i in env["issues"] if i["code"] == "build.app-dir-substituted"] == []


def test_nothing_is_announced_when_the_parent_has_no_cmakelists_either(project):
    """`_zephyr_app_dir`'s third arm: neither the app dir nor its parent
    carries a `CMakeLists.txt`, so it returns the configured path UNCHANGED.
    No substitution happened, so announcing one would be a lie -- the build
    fails in west/CMake naming the directory the project actually
    configured."""
    src = project / "src"
    src.mkdir()
    assert not (project / "CMakeLists.txt").exists()
    plan = write_plan(
        project,
        _app_dir_plan(_app_dir_slice("m55_hp", "zephyr", str(src), command=_ECHOING_COMMAND)),
    )
    env = envelope_of(
        run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)
    )
    assert [i for i in env["issues"] if i["code"] == "build.app-dir-substituted"] == []


def test_a_baremetal_slice_is_never_announced(project):
    """`baremetal` has no fallback to announce: the arm beside
    `_zephyr_app_dir` builds `cmake -S <_resolve_app_path(app)>` with no
    `CMakeLists.txt` probe at all, so its app dir is never substituted --
    even in the exact filesystem shape that substitutes for `zephyr`."""
    (src,) = _sources_only_project(project)
    plan = write_plan(
        project,
        _app_dir_plan(_app_dir_slice("m55_he", "baremetal", str(src), command=_ECHOING_COMMAND)),
    )
    env = envelope_of(
        run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)
    )
    assert [i for i in env["issues"] if i["code"] == "build.app-dir-substituted"] == []


def test_a_refused_app_dir_is_not_also_announced(project):
    """A nonexistent `app:` is tan-cli#483's refusal
    (`build.app-dir-missing`, error, slice held). It must not ALSO collect an
    advisory about a substitution that never got the chance to happen --
    burying the verdict that actually stopped the slice under a note about
    it is the failure mode both codes exist to avoid."""
    (project / "CMakeLists.txt").write_text("", encoding="utf-8", newline="")
    missing = project / "nope"
    assert not missing.exists()
    plan = write_plan(
        project,
        _app_dir_plan(_app_dir_slice("m55_hp", "zephyr", str(missing), command=_ECHOING_COMMAND)),
    )
    env = envelope_of(
        run_tan("build", "--plan-from", str(plan), "--execute", "--format", "json", cwd=project)
    )
    codes = [i["code"] for i in env["issues"]]
    assert "build.app-dir-missing" in codes
    assert "build.app-dir-substituted" not in codes


# --- the OS is derived, never selectable (I-01/I-02) ------------------------


@pytest.mark.parametrize("flag", ["--os", "--backend"])
def test_the_os_is_never_a_flag(project, flag):
    help_text = run_tan("build", "--help", cwd=project).stdout
    assert flag not in help_text, (
        f"`tan build {flag}` must never exist: the OS is derived from the core's "
        "Cortex class by the planner and is not selectable (I-01/I-02)"
    )
    rejected = run_tan("build", flag, "zephyr", "--plan-from", "x", cwd=project)
    assert rejected.returncode == 2, rejected.stdout + rejected.stderr


# --- text mode keeps stdout clean too ---------------------------------------


@pytest.mark.parametrize(
    "mode",
    [(), ("--native",), ("--materialise",), ("--execute",)],
    ids=lambda m: "".join(m) or "plan",
)
def test_text_mode_puts_nothing_on_stdout(project, mode):
    # Every mode: stdout is the envelope channel and text mode has no
    # envelope, so it must stay empty whatever the run did. `aaa_probe` proves
    # each recap actually said something -- the plan listing (twice: `--native`
    # does not override the implied `--plan`), the written artefact paths, and
    # the slice results.
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan("build", "--plan-from", str(plan), *mode, cwd=project)
    # `--execute` dispatches, and this scratch plan resolves no SDK to write
    # the system-manifest from, so it fails on that alone (tan-cli#1664).
    assert proc.returncode == (1 if mode == ("--execute",) else 0), proc.stderr
    assert proc.stdout == "", f"text mode leaked to stdout:\n{proc.stdout}"
    assert "aaa_probe" in proc.stderr


# --- a retired oracle flag reads as retired, never as a typo ----------------


#: `(flag, expected FULL message)` for every flag tan-cli#427 retired: "Two
#: overlapping plan surfaces is worse than one, so the oracle spellings go"
#: (the maintainer's own decision on the issue) -- but a retired flag's error
#: must TEACH the replacement in the message itself, not send the caller to a
#: tracker to work it out. The expected strings are hardcoded here (not
#: imported from `build_cmd._RETIRED_FLAGS`) and compared with `==`, not
#: `in`: a substring check on `flag in message` is satisfied by the WRONG
#: entry when one retired flag's spelling is a prefix of another's
#: (`--manifest` is a substring of `--manifest-from`) -- measured mutant:
#: pointing `_RETIRED_FLAGS["--manifest"]` at `--manifest-from`'s own message
#: verbatim left both a bare `flag in message` check and a
#: `replacement_hint in message` check (`"system-manifest.yaml"`, which
#: appears in BOTH messages) green, so `tan build --manifest` taught the
#: customer to open a FILE they never named. Full-message equality is the
#: only check that distinguishes the two.
RETIRED_BUILD_FLAGS = [
    (
        "--plan",
        "`--plan` is retired: run `tan build --plan-from FILE` to inspect a build plan "
        "instead (add `--materialise` or `--execute` to act on it).",
    ),
    (
        "--manifest",
        "`--manifest` is retired: a native `tan build` already writes "
        "`build/system-manifest.yaml` for you to read directly -- no separate flag needed.",
    ),
    (
        "--manifest-from",
        "`--manifest-from FILE` is retired: `system-manifest.yaml` is plain YAML -- open "
        "FILE directly instead of routing it through `tan build`.",
    ),
    # Retired rather than implemented, unlike the three above which were
    # retired as SUPERSEDED: `tan build` has no implicit bootstrap for this to
    # switch off, and is not getting one (tan-cli#427's closing decision), so
    # the message teaches the explicit command instead of naming a substitute
    # flag. It reached this table from `DEFERRED_BUILD_FLAGS`, which is now
    # empty and gone -- nothing `tan build` declares is deferred any more.
    (
        "--no-auto-bootstrap",
        "`--no-auto-bootstrap` is retired: `tan build` never bootstraps implicitly, so "
        "there is nothing for it to disable -- run `tan bootstrap` yourself when a "
        "workspace needs preparing.",
    ),
]


@pytest.mark.parametrize(
    ("flag", "expected_message"), RETIRED_BUILD_FLAGS, ids=[f for f, _ in RETIRED_BUILD_FLAGS]
)
def test_a_retired_flag_is_refused_with_its_replacement_named(project, flag, expected_message):
    """The flag still PARSES (never Click's own typo error) but always
    refuses, at `VALIDATION_FAILURE` (exit 2, this CLI's position for an
    invalid invocation) rather than `RUNTIME_FAILURE` -- a retired flag is a
    permanently-wrong argv, never a transient "not built yet" (that used to
    be `RUNTIME_FAILURE`'s job too, for the now-retired `cli.command-deferred`
    vocabulary; `tan build` declares nothing deferred any more, tan-cli#427).

    Asserts the WHOLE message against a hardcoded golden string, not a
    substring: see `RETIRED_BUILD_FLAGS`'s own docstring for the mutant this
    guards against (`--manifest` silently answering with `--manifest-from`'s
    text)."""
    argv = [flag, "manifest.yaml"] if flag == "--manifest-from" else [flag]
    proc = run_tan("build", *argv, "--format", "json", cwd=project)

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert [i["code"] for i in env["issues"]] == ["build.flag-retired"], env["issues"]
    assert env["issues"][0]["message"] == expected_message, env["issues"][0]["message"]
    assert not (project / "build").exists()


def test_a_retired_flag_does_no_work_before_refusing(project):
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan("build", "--plan-from", str(plan), "--manifest", cwd=project)
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == "", proc.stdout
    assert not (project / "build").exists()


def test_a_real_typo_still_exits_2(project):
    # The other half of the distinction: a flag that is NOT a retired oracle
    # flag must keep Click's parse error, or `build.flag-retired` would just
    # become the new name for every mistyped option.
    proc = run_tan("build", "--pristien", "--format", "json", cwd=project)
    assert proc.returncode == 2, proc.stdout + proc.stderr


def test_the_global_flags_the_oracle_never_reads_for_build_are_accepted_and_ignored(project):
    """`--target`/`--all`/`--verbose`/`--quiet`/`--no-color`/`--non-interactive`/
    `--ci` are declared ONLY on the oracle's shared `GlobalArgs` struct
    (`crates/tan-cli/src/cli.rs`) -- `BuildArgs` itself has no field for any of
    the seven, so `build`'s own Rust handler never reads them either
    (tan-cli#427). This settles the issue's own "does `--target`/`--all` on
    `build` collide with `generate`'s emit-backend meaning" question: it does
    not mean anything on either binary for `build`, so there is nothing for
    the two commands to disagree about.

    Proven at the RUNTIME level, not just `--help` parsing: the identical
    `--plan-from` run, with and without the whole septet, produces the exact
    same envelope."""
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    baseline = envelope_of(
        run_tan("build", "--plan-from", str(plan), "--format", "json", cwd=project)
    )
    with_globals = envelope_of(
        run_tan(
            "build", "--plan-from", str(plan),
            "--target", "zephyr-conf", "--all", "--verbose", "--quiet", "--no-color",
            "--non-interactive", "--ci",
            "--format", "json", cwd=project,
        )
    )
    assert with_globals["ok"] is True
    assert with_globals == baseline


def test_pristine_reaches_the_envelope_through_the_full_cli(project):
    """`tan build --pristine`'s message must not be stderr-only: the JSON
    envelope the extension actually reads must carry it, not just
    `on_output`'s text stream (tan-cli#183, wired end-to-end tan-cli#427).
    Simplest reachable case through the real CLI: a fresh build dir has
    nothing configured yet, so the wipe is suppressed -- and that
    suppression itself must show up as `build.pristine-skipped`, never
    silently, proving `--pristine` is threaded all the way from `build()`
    through `_dispatch` to `execute_slices`, not just accepted by
    `--help`."""
    doc = {
        "schemaVersion": 1,
        "generatedBy": "tests/commands/test_build_command.py",
        "boardYaml": "board.yaml",
        "sku": "E1M-TEST",
        "buildRoot": "build",
        "executionPolicy": {
            "unknownBackend": "fail", "missingTool": "skip", "nullCommand": "skip",
        },
        "sharedArtefacts": [],
        "slices": [
            {
                "coreId": "c1",
                "backend": "baremetal",
                "buildDir": "build/c1",
                "appDir": None,
                "configArtefacts": [],
                "toolchain": {"id": "baremetal"},
                "artifacts": {"elf": None},
                "debug": {"console": "rtt"},
                "command": {"tool": sys.executable, "args": ["-c", "pass"], "cwd": "build/c1"},
                "env": {},
                "envAppendPath": {},
            }
        ],
        "warnings": [],
    }
    plan = write_plan(project, doc)

    proc = run_tan(
        "build", "--plan-from", str(plan), "--execute", "--pristine",
        "--format", "json", cwd=project,
    )
    env = envelope_of(proc)
    assert_built_but_no_manifest(proc, env)
    assert "build.pristine-skipped" in [i["code"] for i in env["issues"]], env["issues"]


@pytest.mark.parametrize("mode_flag", ["--materialise"], ids=["materialise"])
def test_pristine_without_execute_is_refused_not_silently_ignored(project, mode_flag):
    """`--pristine` only ever reaches `_dispatch` (see `_build`'s tail) --
    `_MODE_PLAN` (bare `--plan-from`) and `_MODE_MATERIALISE`
    (`--materialise`) both return from `_build` BEFORE `_dispatch` runs, so
    neither has a build dir to wipe. Left unchecked, `tan build --plan-from
    p.json --pristine` used to exit 0 with `issues: []` -- silently doing
    nothing with the flag, the tan-cli#183 defect class re-entering through
    the mode flags. Refused with the same code/exit `--execute
    --materialise` already uses for an invalid combination, never a silent
    no-op."""
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), mode_flag, "--pristine",
        "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert env["ok"] is False
    assert env["exitCode"] == 2
    assert [i["code"] for i in env["issues"]] == ["build.conflicting-flags"], env["issues"]
    assert "--pristine" in env["issues"][0]["message"]
    # Refused before any work: nothing materialised, nothing wiped.
    assert not (project / "build").exists()


def test_pristine_without_execute_bare_plan_from_is_also_refused(project):
    """The bare `--plan-from` (no `--materialise`) half of the same guard --
    `_MODE_PLAN`, which shows the plan and stops even earlier than
    `_MODE_MATERIALISE` does."""
    plan = write_plan(project, two_slice_plan(ALL_ARTEFACTS))
    proc = run_tan(
        "build", "--plan-from", str(plan), "--pristine", "--format", "json", cwd=project,
    )

    env = envelope_of(proc)
    assert proc.returncode == 2, env
    assert [i["code"] for i in env["issues"]] == ["build.conflicting-flags"], env["issues"]
    assert not (project / "build").exists()


# --- tan-cli#464: a command OTHER than `sdk current` discloses the same fact -


def test_build_no_longer_resolves_another_projects_relocated_sdk(tmp_path):
    """`sdk current` was the ONLY command that used to carry
    `sdk.global-default-foreign-project` -- `resolve_sdk_root_ladder`
    (`build_cmd.py`) dropped the fact on the floor, so `tan build`, the
    command that actually COMPILES against whichever checkout resolved, said
    nothing while silently building against a different project's SDK.
    tan-cli#464 (stage 1) closed the silence; tan-cli#466 (stage 2, this
    test's current shape) closes the wrong ANSWER underneath it, for `tan
    build` exactly as it does for `sdk current`
    (`test_bootstrap_command.test_a_second_projects_relocation_no_longer_repoints_the_first`).

    The exact two-project sequence that other test proves for `sdk current`
    is replayed here for `tan build`: project A bootstraps and relocates
    first (writing `proj_a -> new_sdk_a` into `~/.alp/sdk-defaults.json`),
    project B bootstraps and relocates second (repointing the shared
    `~/.alp/sdk-default` at B, but writing its OWN separate `proj_b ->
    new_sdk_b` registry entry, not overwriting A's), then `tan build` from a
    SUBdirectory of A -- no board.yaml there, so the build itself still
    refuses with `build.plan-unavailable` -- must resolve THROUGH the
    `globalDefault` tier (a registry hit still reports that tier; #466 adds
    no sixth tier) to A's OWN checkout, `sourceTier` unchanged, and must
    carry no `sdk.global-default-foreign-project` warning: a registry entry
    written FOR this workspace is not evidence of reading someone else's
    answer.

    Queried from a SUBdirectory of `proj_a`, not `proj_a` itself, for the
    same reason the original tan-cli#464 version of this test did: a
    subdirectory carries no `.alp/sdk-path` project pin, so it is the
    location that resolves through `globalDefault` rather than short-
    circuiting through a higher tier -- unchanged by #466, which only
    changes what `globalDefault` itself answers.

    Before tan-cli#464, `resolve_sdk_root_ladder` returned a 3-element tuple
    with no slot for the foreign-project fact at all, so `build_cmd.build`
    could not disclose it regardless of what the two-project sequence above
    did. Before tan-cli#466, disclosure was all it did -- `tan build` still
    compiled against B's checkout from A's own subdirectory. Both facts are
    pinned here as assertions on the envelope's own `issues[]`/`sdk` fields.
    """
    home = tmp_path / "shared-home"
    env_extra = {"HOME": str(home), "USERPROFILE": str(home)}

    sdk_a = make_sdk(tmp_path / "projA", tools=[PRESENT_TOOL])
    sdk_b = make_sdk(tmp_path / "projB", tools=[PRESENT_TOOL])
    proj_a, proj_b = sdk_a.parent, sdk_b.parent
    # tan-cli#302's own trigger: something besides the clone beside it is what
    # makes the dirty-parent guard auto-relocate each checkout.
    (proj_a / "unrelated.txt").write_text("x", encoding="utf-8")
    (proj_b / "unrelated.txt").write_text("x", encoding="utf-8")
    new_sdk_a = proj_a / "alp-workspace" / sdk_a.name

    bootstrap_a = envelope_of(
        run_tan_with_env(
            "bootstrap", "--no-west", "--no-pip", "--format", "json",
            "--sdk-root", str(sdk_a), cwd=proj_a, env_extra=env_extra,
        )
    )
    assert bootstrap_a["exitCode"] == 0
    assert "bootstrap.workspace-relocated" in codes(bootstrap_a), (
        "precondition unmet: A's bootstrap must actually relocate"
    )

    bootstrap_b = envelope_of(
        run_tan_with_env(
            "bootstrap", "--no-west", "--no-pip", "--format", "json",
            "--sdk-root", str(sdk_b), cwd=proj_b, env_extra=env_extra,
        )
    )
    assert bootstrap_b["exitCode"] == 0
    assert "bootstrap.workspace-relocated" in codes(bootstrap_b), (
        "precondition unmet: B's bootstrap must actually relocate"
    )

    # A SUBdirectory of A, via `tan build` this time, not `sdk current`: the
    # shared LEGACY pointer now names B, but A's own registry entry still
    # covers this directory and must win.
    sub_a = proj_a / "sub"
    sub_a.mkdir()
    build_env = envelope_of(
        run_tan_with_env("build", "--format", "json", cwd=sub_a, env_extra=env_extra)
    )
    print(f"  tan build from A/sub: sdk={build_env.get('sdk')!r} codes={codes(build_env)}")
    assert build_env["sdk"]["root"] == str(new_sdk_a).replace("\\", "/"), (
        "DEFECT (tan-cli#466): tan build stopped resolving A's own SDK from "
        "A's own subdirectory after an unrelated project B relocated its "
        "checkout"
    )
    assert build_env["sdk"]["sourceTier"] == "globalDefault"
    assert "sdk.global-default-foreign-project" not in codes(build_env), (
        "a registry entry written FOR this workspace must never be reported "
        "as a foreign global default"
    )


def test_build_help_carries_no_port_archaeology():
    """`--help` is user documentation, not a changelog. "v0.4.1" is the Rust
    release this Python port replaced; a user has never heard of it, and the
    rationale it belongs to already lives in the surrounding docstrings."""
    from typer.testing import CliRunner
    import typer

    from tan.commands.build_cmd import build

    app = typer.Typer()
    app.command("build")(build)
    output = CliRunner().invoke(app, ["build", "--help"]).output

    assert "v0.4.1" not in output
    assert "ADDED BY THIS PORT" not in output
    assert "parity gap" not in output
    # All four retired options stay LISTED (tan-cli#427) -- hiding a flag a
    # user will type, then refusing it, is worse than naming it. `tan build`
    # declares nothing deferred any more; they still parse and still need a
    # reader to see them to know why.
    assert "--no-auto-bootstrap" in output
    assert "--plan" in output
    assert "--manifest" in output
    # The seven `accept_global_flags`-injected flags (`--target`/`--all`/
    # `--verbose`/`--quiet`/`--no-color`/`--non-interactive`/`--ci`) are
    # HIDDEN, same as on every other command that decorator covers -- they
    # accept-and-drop silently, matching the oracle's own `BuildArgs` (which
    # declares none of the seven itself).
    assert "--verbose" not in output
    assert "--non-interactive" not in output


# ---------------------------------------------------------- tan-cli#697 -----
# `tan.core.plan_exec.cross_drive_source_refusal` (see `test_execute.py` and
# `test_plan_exec.py` for the detection/refusal proof) leaves its coded
# reason only in `data.slices[].reason`; `_cross_drive_issues` promotes it
# into a top-level, CODED `issues[]` entry -- the half of the fix that
# answers the issue's "the envelope carries a specific code, not a bare
# `build.slice-failed`" acceptance line. The first two tests below are a
# narrow, direct unit test of the promoter itself (same level
# `test_execute.py` already proves the message it matches on), rather than a
# full `tan build` subprocess run: reproducing the underlying `ValueError`
# needs a real two-Windows-drive filesystem this box does not have, and
# `execute_slices` cannot itself be driven to a REAL cross-drive refusal
# from a real POSIX `west_workspace_dir` resolution -- only a monkeypatched
# one, which a subprocess-spawned CLI test cannot install across the process
# boundary. The third test below closes that promoter-is-actually-WIRED gap
# with an in-process (not subprocess) `_build` call instead.


def test_cross_drive_issues_promotes_the_refusal_to_a_coded_top_level_issue():
    from tan.commands.build.execute import SliceOutcome
    from tan.commands.build_cmd import _cross_drive_issues

    message = (
        "slice `m55_he` refused before build: west build cannot span two "
        "Windows drives -- the resolved west workspace `C:\\ws` is on mount "
        "`C:`, but this slice's own project source directory `E:\\proj\\app` "
        "is on mount `E:`."
    )
    outcomes = [SliceOutcome("m55_he", "failed", None, message)]

    issues = _cross_drive_issues(outcomes)

    assert len(issues) == 1
    assert issues[0].code == "build.cross-drive-workspace"
    assert issues[0].severity == "error"
    assert issues[0].message == message


def test_cross_drive_issues_ignores_an_unrelated_failure():
    """The match is narrow -- an ordinary `terminated with exit code`
    failure (or any other slice-failed reason) is never mistaken for the
    cross-drive refusal."""
    from tan.commands.build.execute import SliceOutcome
    from tan.commands.build_cmd import _cross_drive_issues

    outcomes = [
        SliceOutcome("m55_he", "failed", 1, "slice `m55_he` terminated with exit code: 1"),
        SliceOutcome("m55_hp", "succeeded", 0, None),
    ]

    assert _cross_drive_issues(outcomes) == []


def test_build_cross_drive_refusal_reaches_the_envelope_as_a_coded_issue(project, monkeypatch):
    """`_build`-LEVEL, not just `_cross_drive_issues` in isolation: proves
    `issues.extend(_cross_drive_issues(outcomes))` (`_build`, this module) is
    actually WIRED into the envelope's own `issues[]`, not merely correct in
    isolation. Deleting that one line left BOTH unit tests above green
    (`_cross_drive_issues` itself was never touched, just never called from
    `_build`) and the rest of this module's suite passing at 0 failures --
    measured by actually deleting it and re-running this file.

    `_build` is called IN-PROCESS (not through `run_tan`'s subprocess): a
    subprocess boundary cannot have `west_workspace_dir` monkeypatched into
    it, and forcing a REAL two-different-Windows-drive layout from a POSIX
    test host is exactly what faking that function returns for. Same
    reasoning, one layer down, as `test_execute.py`'s own
    `test_cross_drive_workspace_is_refused_before_spawn`."""
    import tan.commands.build.execute as execute_module
    from tan.commands.build_cmd import _MODE_NATIVE, _build

    # `appDir` (the plan field `_missing_app_dirs` checks for real, ahead of
    # dispatch -- tan-cli#483) must be a REAL directory on THIS host, or the
    # slice is held back before `execute_slices` (and this fix's own
    # cross-drive check) ever sees it. `command.args`' own source-dir
    # positional is what `cross_drive_source_refusal` inspects, and stays
    # the synthetic Windows path under test -- the two are the same
    # resolved path on a real SDK-emitted plan; decoupled here only because
    # this box cannot create a real `E:\` directory to satisfy both checks
    # with one path.
    real_app_dir = project / "app"
    real_app_dir.mkdir()
    zephyr = next(
        s for s in real_plan("multicore_rpmsg-aen")["slices"] if s["backend"] == "zephyr"
    )
    args = list(zephyr["command"]["args"])
    args[3] = "E:/proj/app"
    plan = _app_dir_plan(
        _app_dir_slice(
            "m55_he", "zephyr", str(real_app_dir),
            command={"tool": "west", "args": args, "cwd": None},
        )
    )
    plan_path = write_plan(project, plan)

    monkeypatch.setattr(execute_module, "west_workspace_dir", lambda *a, **k: Path("C:/ws"))

    def _must_not_spawn(*a, **k):
        raise AssertionError("west must never be spawned for a refused cross-drive slice")

    monkeypatch.setattr(execute_module.subprocess, "Popen", _must_not_spawn)

    _exit_code, _data, issues = _build(
        mode=_MODE_NATIVE,
        plan_from=str(plan_path),
        build_root=str(project / "build"),
        sdk_root=None,
        sdk_root_for_stamp=None,
        board_yaml=None,
    )

    codes = [i.code for i in issues]
    assert "build.cross-drive-workspace" in codes, issues
    message = next(i.message for i in issues if i.code == "build.cross-drive-workspace")
    assert "`C:`" in message
    assert "`E:`" in message


def test_build_root_elsewhere_does_not_trip_the_tokened_project_root_guard(project, tmp_path):
    """tan-cli#1590: `--build-root` only moves the output. `${PROJECT_ROOT}` is
    the board.yaml directory; comparing it with the build root refused every
    tokened plan built with `--build-root DIR`."""
    from tan.commands.build_cmd import _MODE_MATERIALISE, _build

    (project / "board.yaml").write_text("sku: S\n", encoding="utf-8")
    doc = {
        "schemaVersion": 1, "generatedBy": "t", "planPathMode": "tokened",
        "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
        "slices": [], "sharedArtefacts": [], "warnings": [],
    }
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    out = tmp_path / "elsewhere"
    out.mkdir()
    _exit, _data, issues = _build(
        mode=_MODE_MATERIALISE,
        plan_from=str(write_plan(tmp_path, doc)),
        build_root=str(out),
        sdk_root=str(sdk),
        sdk_root_for_stamp=None,
        board_yaml=str(project / "board.yaml"),
    )
    assert "build.project-root-mismatch" not in [i.code for i in issues]
