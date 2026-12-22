# SPDX-License-Identifier: Apache-2.0
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tan.core.build_plan import parse_build_plan
from tan.commands.build.execute import (
    _pin_west_workspace,
    _resolve_tool,
    execute_slices,
)
from tan.commands.build.manifest import PostBuildManifest
from tan.core.bootstrap import venv_layout
from tan.core.plan_exec import CROSS_DRIVE_MSG, cross_drive_source_refusal
from tan.core.system_manifest import parse_system_manifest
from tests.conftest import sdk_root

#: `python/` -- pinned so the oracle fixtures under `tests/parity/oracle/`
#: (repo root, a sibling of `python/`) resolve regardless of cwd. Same
#: convention as `test_v041_build_state_compat.py`'s own `PACKAGE_ROOT`/
#: `REPO_ROOT`/`ORACLE_PLANS`.
_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
_ORACLE_PLANS = _PACKAGE_ROOT.parent / "tests" / "parity" / "oracle"


def _real_zephyr_build_args(source_dir: str) -> list[str]:
    """A REAL `west build` argv, exactly as `orchestrator.py` emits it for a
    zephyr slice -- loaded from a real, checked-in oracle plan
    (`multicore_rpmsg-aen.build-plan.json`'s `m55_he` slice) rather than a
    hand-rolled `["build", "-b", "board", source_dir]` guess.

    tan-cli#697's own first implementation (`args[-1]`, landing on the
    trailing `-DPython3_EXECUTABLE=...` CMake define rather than the source
    dir) shipped past every test in this module precisely because none of
    them carried the `--`/defines tail every real zephyr slice's command
    ALWAYS has (`orchestrator.py`'s `cmd += ["--", *defines]`, `defines`
    never empty) -- a hand-rolled four-element argv can never exercise that
    bug. Only the app-dir positional (index 3, immediately after `-b`'s own
    value) is substituted here; everything else, including the real
    trailing `--`/defines, is the emitter's own real output, verbatim."""
    plan = json.loads((_ORACLE_PLANS / "multicore_rpmsg-aen.build-plan.json").read_text(
        encoding="utf-8"
    ))
    for slice_ in plan["slices"]:
        if slice_["backend"] == "zephyr":
            args = list(slice_["command"]["args"])
            assert args[1] == "-b" and args[3] == slice_["appDir"], (
                "oracle fixture's own argv shape moved -- update the index this "
                "helper substitutes at"
            )
            args[3] = source_dir
            return args
    raise AssertionError("no zephyr slice in the oracle fixture")

# A JSON string literal (quotes included) for the running interpreter --
# `sys.executable` is `C:\Python311\python.exe` on Windows, and interpolating
# it into an f-string JSON literal directly (`"{sys.executable}"`) produces
# an invalid `\P`/`\p` escape. json.dumps() escapes it correctly on every
# platform.
PYTHON = json.dumps(sys.executable)

#: Captured at MODULE IMPORT time -- i.e. at collection, before pytest ever
#: runs a test function. `tests/conftest.py`'s autouse `_scrub_sdk_discovery_env`
#: deletes `ALP_SDK_ROOT` from the process environment ahead of every test
#: function (hermeticity for the tests that assert "nothing resolves"), so a
#: call to `sdk_root()` made from inside a test body -- i.e. AFTER that
#: fixture has already run -- always sees it gone, even on a host where it
#: was exported for real. `test_native_sim_e2e.py` and `test_kconfig_symbols.py`
#: hit the same fixture and use the identical module-level-capture pattern.
SDK = sdk_root()


def _sdk_shaped(tmp_path):
    """A directory that satisfies `write_post_build_manifest`'s is-this-an-alp-sdk
    check, for tests that stub `tan.planner_root.emit` and care about what
    happens AFTER the emit (the manifest overlay, slice status wiring).

    That check -- the `scripts/alp_project.py` marker, the same one
    `resolve_sdk_root_ladder` uses -- exists so a non-SDK path is never bound to
    the process-global planner root. `bind_sdk_root` is first-bind-wins, and a
    bogus root makes `import tan.planner` die partway inside
    `tan/planner/slugs.py`, leaving `tan.planner.paths` cached with `REPO`
    frozen to it; the manifest writer's best-effort `except Exception` then
    swallows the failure so nothing reports it. A bare `"/fake/sdk"` therefore
    now short-circuits BEFORE the stubbed emit, and these tests would silently
    stop exercising the behaviour they are named for (they would see no
    manifest written at all).
    """
    root = tmp_path / "sdk-shaped"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "alp_project.py").write_text("", encoding="utf-8")
    return str(root)


def _stub_manifest_write(monkeypatch) -> None:
    """The sdk-switch-pristine stamp-guard tests below pass a throwaway
    `sdk_root=` to exercise the stamp comparison -- but `execute_slices`
    feeds that SAME value into the post-build manifest write's real planner
    emit too (a different, already-covered concern -- see the "post-build
    manifest write + signal" section). `tan.planner_root.bind_sdk_root`
    freezes `tan.planner`'s module-level constants to the FIRST root it ever
    sees IN THIS PROCESS (by design -- rebinding to a different root once
    imported is a loud error, not a no-op, see that module's docstring), so a
    throwaway root here would permanently wedge every later real-SDK-emit
    test in the same pytest run. Stub the write out instead of touching that
    global."""
    import tan.commands.build.execute as execute_module

    monkeypatch.setattr(
        execute_module,
        "write_post_build_manifest",
        lambda **_: PostBuildManifest(write_failed_reason=None, native_sim_target=None),
    )


def _run_with_watchdog(fn, timeout: float):
    """Run `fn` on a background thread and return `(result, elapsed)` --
    never let a regression that makes `fn` hang block the whole suite.
    Fails the assertion instead: the thread is a daemon, so a genuinely
    hung call is abandoned (and reaped when the process exits) rather than
    stalling pytest indefinitely."""
    result: list = []
    error: list[BaseException] = []

    def target() -> None:
        try:
            result.append(fn())
        except BaseException as exc:  # noqa: BLE001 -- re-raised on the caller's thread below
            error.append(exc)

    t = threading.Thread(target=target, daemon=True)
    start = time.monotonic()
    t.start()
    t.join(timeout=timeout)
    elapsed = time.monotonic() - start
    assert not t.is_alive(), f"did not complete within {timeout}s (still running at {elapsed:.1f}s) -- looks hung"
    if error:
        raise error[0]
    return result[0], elapsed


def _plan(command: str, backend: str = "zephyr") -> str:
    return f"""{{
      "schemaVersion": 1, "generatedBy": "g", "boardYaml": "/w/board.yaml", "sku": "S",
      "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
      "executionPolicy": {{"missingTool": "skip", "nullCommand": "skip", "unknownBackend": "fail"}},
      "slices": [{{
        "coreId": "c1", "backend": "{backend}", "buildDir": "build/c1", "appDir": "app",
        "configArtefacts": [], "toolchain": null, "artifacts": [], "debug": {{}},
        "command": {command}, "env": {{}}, "envAppendPath": {{}}
      }}]
    }}"""


def test_successful_slice_reports_succeeded(tmp_path):
    # backend "baremetal", not the `_plan()` default "zephyr": this is a bare
    # dispatch-succeeds check, no Zephyr boilerplate on disk -- a `zephyr`
    # backend here would trip the tan-cli#309 guard and report "failed".
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "print(1)"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "succeeded"
    assert out[0].exit_code == 0


def test_failing_slice_reports_failed_with_exit_code(tmp_path):
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "raise SystemExit(3)"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"
    assert out[0].exit_code == 3


def test_null_command_is_skipped_per_policy(tmp_path):
    out = execute_slices(parse_build_plan(_plan("null")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "skipped"


def test_missing_tool_is_skipped_per_policy(tmp_path):
    cmd = '{"tool": "definitely-not-a-real-tool-xyz", "args": [], "cwd": null}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "skipped"


def test_missing_tool_names_what_was_searched(tmp_path, monkeypatch):
    """tan-cli#510 acceptance: "a customer who can see the searched PATH
    entries fixes it themselves; one who can't opens a support ticket" --
    the refusal must carry more than "not found"."""
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path-dir"))
    cmd = '{"tool": "definitely-not-a-real-tool-xyz", "args": [], "cwd": null}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "skipped"
    assert out[0].message.startswith("tool `definitely-not-a-real-tool-xyz` not found")
    assert "searched" in out[0].message
    assert str(tmp_path / "empty-path-dir") in out[0].message


def test_missing_tool_reason_persisted_to_the_manifest_omits_the_searched_path(
    tmp_path, monkeypatch
):
    """tan-cli#510 review round 3, MAJOR: the searched-`PATH` text belongs on
    the customer's OWN screen (`SliceOutcome.message`, `data.slices[].reason`
    in the JSON envelope) -- never in `build/system-manifest.yaml`, a build
    ARTEFACT that outlives the run and gets pasted into support tickets,
    forwarding the customer's machine layout (private directory names,
    sometimes credentials-in-paths) to whoever reads the ticket. The
    persisted `reason` must stay the short form -- byte-identical to what the
    pre-#510 oracle-mirroring code (and `dev`) always wrote for this case,
    `tool `<name>` not found` -- while `message`/the envelope keep the
    detailed one."""
    import tan.planner_root as planner_root

    fixture_manifest = (
        "schema_version: 1\nhw_info:\n  sku: S\nslices:\n"
        "- core_id: c1\n  os: baremetal\n  status: pending\n"
        "ipc: []\nhelper_mcus: []\nboot_order: []\n"
    )
    monkeypatch.setattr(planner_root, "emit", lambda *a, **k: fixture_manifest)

    monkeypatch.setenv("PATH", str(tmp_path / "empty-path-dir"))
    cmd = '{"tool": "definitely-not-a-real-tool-xyz", "args": [], "cwd": null}'
    out = execute_slices(
        parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
        sdk_root=_sdk_shaped(tmp_path),
    )
    assert out[0].status == "skipped"
    # The in-memory/envelope message still carries the full searched-PATH
    # detail -- unchanged, this is what makes the terminal message
    # actionable (see the sibling test above).
    assert "searched" in out[0].message
    assert str(tmp_path / "empty-path-dir") in out[0].message

    written = (tmp_path / "build" / "system-manifest.yaml").read_text(encoding="utf-8")
    manifest = parse_system_manifest(written)
    c1 = next(s for s in manifest.slices if s["core_id"] == "c1")
    assert c1["reason"] == "tool `definitely-not-a-real-tool-xyz` not found"
    assert str(tmp_path / "empty-path-dir") not in c1["reason"]
    assert "searched" not in c1["reason"]


def _copy_interpreter_as(target_dir: Path, name: str) -> Path:
    """A real, valid PE executable at `target_dir / name` -- literally the
    running interpreter's own binary, copied. tan-cli#510 review round 3,
    BLOCKER: the shadow tests below used to plant a `.bat` under the
    extension-less identity `tan510shadowtool`/`tan510shadowtool2`, but
    Windows' `CreateProcess` with `lpApplicationName=NULL` appends ONLY
    `.exe` to a bare, unqualified name in its own implicit search -- it does
    NOT consult `PATHEXT` (the same documented reason
    `subprocess.run(["npm"])` raises `FileNotFoundError` on Windows while
    `npm.cmd` sits on `PATH`). A `.bat` shadow was therefore unreachable by
    that search under ANY cwd, before or after this fix: revert
    `execute_slices` to spawn the bare identity again (defeating
    `_resolve_tool`) and the search still never finds
    `tan510shadowtool.exe` -- it goes red on `status == "succeeded"`, never
    on the marker, which proves nothing about cwd-shadowing. A REAL `.exe`
    closes that gap: `_resolve_tool`'s own hardened PATHEXT walk still finds
    it (this port's resolver is meant to be MORE permissive than the bare
    native search, not less), and a defeated resolver's bare-name spawn now
    exercises the exact implicit `.exe`-append search tan-cli#510 is about.

    Windows resolves a copied `python.exe`'s own DLL imports
    (`python3XX.dll`, `vcruntime140.dll`, ...) by searching the directory the
    LOADED IMAGE itself lives in first -- copying every `*.dll` that sits
    alongside `sys.executable` keeps each copy self-contained, independent
    of whatever `PATH` a test then narrows to just the "real" directory (a
    bare `python.exe` copy with no co-located DLL would fail to launch at
    all once `PATH` no longer reaches the real install dir)."""
    src = Path(sys.executable)
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / name
    shutil.copy2(src, dest)
    for dll in src.parent.glob("*.dll"):
        shutil.copy2(dll, target_dir / dll.name)
    return dest


def _marker_writing_script(marker: Path) -> list[str]:
    """`-c` args that make a copied interpreter report WHICH PHYSICAL FILE
    Windows actually loaded, not merely which argv string invoked it:
    `sys.executable` is computed at runtime via `GetModuleFileNameW` against
    the process's own loaded image, so two byte-identical copies of the same
    `python.exe` at different paths still each report their OWN real path --
    exactly the discriminator these shadow tests need, since the plan's
    `command.args` are identical either way (the plan cannot know in advance
    which copy will run)."""
    script = f"import sys, pathlib; pathlib.Path({json.dumps(str(marker))}).write_text(sys.executable)"
    return ["-c", script]


@pytest.mark.skipif(
    os.name != "nt",
    reason="tan-cli#510: the CreateProcess current-directory question is Windows-only",
)
def test_a_tool_shadowed_in_the_spawns_cwd_is_not_the_one_spawned(tmp_path, monkeypatch):
    """This is the end-to-end confirmation on a real Windows `CreateProcess`
    -- SKIPPED everywhere else, including every developer's own machine and
    every local run of this suite. It does not guard the invariant day to
    day: the two portable tests below (`test_resolve_tool_never_resolves_
    the_current_directory` and `test_the_spawned_argv_is_the_resolved_
    absolute_path_not_the_bare_identity`) are what catch a regression on
    every platform, and are the ones to look at first if this one is red on
    CI. Read on for what THIS test specifically settles (a real Windows
    answer to tan-cli#510's own open question), not for the general
    guarantee.

    tan-cli#510's own open question, settled here rather than asserted:
    whether `subprocess.Popen(cwd=...)` -- the CHILD's own
    `lpCurrentDirectory` -- changes which directory Windows' `CreateProcess`
    consults when resolving a BARE, unqualified command name. Before the
    #510 fix, `execute_slices` spawned `Popen([tool, *args], cwd=spawn_cwd)`
    with `tool` still the plan's bare identity -- exactly the scenario
    `_resolve_tool`'s own docstring (and, before that fix, `_command_on_path`'s)
    names: "a project checked out with its own `west.exe`/`openocd.exe` at
    its root can never get spawned in place of the real tool". This
    reproduces that layout against the REAL dispatch path (`execute_slices`,
    never a mocked `Popen`) so a real Windows `CreateProcess` answers the
    question, rather than a guess about it standing in.

    Only runnable on a real `windows-latest` CI host, not this sandbox
    (Linux) -- see this repo's own `python-tests` matrix
    (`.github/workflows/parity.yml`), which is where this test's verdict
    comes from. The shadow is a real, valid `.exe` -- see
    [`_copy_interpreter_as`]'s own docstring for why a `.bat` proves
    nothing here."""
    real_dir = tmp_path / "real_on_path"
    marker = tmp_path / "which_ran.txt"
    _copy_interpreter_as(real_dir, "tan510shadowtool.exe")

    # The slice's OWN `cwd` (`command.cwd`, confined under `build_root`) --
    # the exact directory `Popen(cwd=...)` hands the child as
    # `lpCurrentDirectory` -- carries a DIFFERENT copy under the SAME bare
    # name.
    slice_cwd = tmp_path / "build" / "c1"
    _copy_interpreter_as(slice_cwd, "tan510shadowtool.exe")

    # PATH carries ONLY the real tool's directory -- the shadow is
    # reachable exclusively through a search that consults the CHILD's own
    # cwd, which is precisely the behaviour tan-cli#510 asks whether
    # Windows' `CreateProcess` exhibits.
    monkeypatch.setenv("PATH", str(real_dir))

    cmd = json.dumps(
        {"tool": "tan510shadowtool", "args": _marker_writing_script(marker), "cwd": "build/c1"}
    )
    out = execute_slices(
        parse_build_plan(_plan(cmd, backend="baremetal")),
        build_root=tmp_path,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
    )
    assert out[0].status == "succeeded", out[0].message
    ran = marker.read_text(encoding="utf-8").strip()
    expected = str(real_dir / "tan510shadowtool.exe")
    # os.path.normcase: a no-op on POSIX, lowercases (and normalises slash
    # style) on Windows -- CreateProcess reports the extension it actually
    # resolved (observed `.EXE`), which is a case-folding artefact of the
    # Windows filesystem, not a different directory. Comparing the FULL
    # normcase'd path (never a basename or substring) keeps this test able
    # to tell "real tool ran" apart from "shadow tool ran" -- that
    # distinction is the entire point of the assertion.
    assert os.path.normcase(ran) == os.path.normcase(expected), (
        "the tool shadowed in the slice's own cwd ran instead of the one "
        f"resolved off PATH -- the running interpreter reported its own path "
        f"as {ran!r}; out[0].message: " + str(out[0].message)
    )


@pytest.mark.skipif(
    os.name != "nt",
    reason="tan-cli#510 review MAJOR 3: the CreateProcess current-directory "
    "question is Windows-only",
)
def test_a_tool_shadowed_in_the_parent_processs_cwd_is_not_the_one_spawned(tmp_path, monkeypatch):
    """This is the end-to-end confirmation on a real Windows `CreateProcess`
    -- SKIPPED everywhere else, including every developer's own machine and
    every local run of this suite. It does not guard the invariant day to
    day: the two portable tests below (`test_resolve_tool_never_resolves_
    the_current_directory` and `test_the_spawned_argv_is_the_resolved_
    absolute_path_not_the_bare_identity`) are what catch a regression on
    every platform, and are the ones to look at first if this one is red on
    CI. Read on for what THIS test specifically settles (a real Windows
    answer to tan-cli#510's own open question), not for the general
    guarantee.

    tan-cli#510 review, MAJOR 3: the sibling test above plants its shadow
    in the SLICE's own cwd -- the exact directory `Popen(cwd=spawn_cwd)`
    hands the child as `lpCurrentDirectory`. But `CreateProcess`'s DOCUMENTED
    implicit search, with `lpApplicationName=NULL`, consults *"the current
    directory for the parent process"* -- the CALLING process's own real cwd
    at the moment it calls `CreateProcess`, which `lpCurrentDirectory` does
    NOT retroactively change (that argument only decides where the CHILD
    starts once created). On that reading the sibling test is green before
    AND after the fix and settles nothing: `_resolve_tool`'s own docstring
    names the actual scenario -- "a project checked out with its own
    `west.exe` at its root" -- and that project is TAN's OWN cwd (this test
    process's), never the slice's.

    Isolated from the sibling test's own scenario: the slice's `cwd` here is
    the plain `build_root` (`command.cwd: null`), which never gets a shadow
    binary at all -- the ONLY place `tan510shadowtool2` exists outside `PATH`
    is the directory `monkeypatch.chdir` makes this TEST PROCESS's real cwd
    before the call, so a pass here can only be explained by the parent
    process's own cwd, never the slice's. Real `.exe` shadow, same reasoning
    as the sibling test -- see [`_copy_interpreter_as`]."""
    real_dir = tmp_path / "real_on_path"
    marker = tmp_path / "which_ran_parent.txt"
    _copy_interpreter_as(real_dir, "tan510shadowtool2.exe")

    parent_shadow_dir = tmp_path / "parent_shadow"
    _copy_interpreter_as(parent_shadow_dir, "tan510shadowtool2.exe")
    monkeypatch.chdir(parent_shadow_dir)

    monkeypatch.setenv("PATH", str(real_dir))

    cmd = json.dumps(
        {"tool": "tan510shadowtool2", "args": _marker_writing_script(marker), "cwd": None}
    )
    out = execute_slices(
        parse_build_plan(_plan(cmd, backend="baremetal")),
        build_root=tmp_path,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
    )
    assert out[0].status == "succeeded", out[0].message
    ran = marker.read_text(encoding="utf-8").strip()
    expected = str(real_dir / "tan510shadowtool2.exe")
    # os.path.normcase: see the sibling test above -- Windows reports the
    # extension case it actually resolved (`.EXE`), a case-folding artefact,
    # not a different directory. Full-path comparison (never basename/
    # substring) so this still distinguishes real from shadow.
    assert os.path.normcase(ran) == os.path.normcase(expected), (
        "the tool shadowed in the PARENT process's own cwd ran instead of "
        f"the one resolved off PATH -- the running interpreter reported its "
        f"own path as {ran!r}; out[0].message: " + str(out[0].message)
    )


def test_resolve_tool_never_resolves_the_current_directory(tmp_path, monkeypatch):
    """tan-cli#510's safety property, pinned at the level where it IS
    portable -- `_resolve_tool`'s own contract -- rather than only on the two
    `skipif(os.name != "nt")` integration tests above, which never execute
    on Linux/macOS/CI-on-Linux and therefore never run for the overwhelming
    majority of contributors. Runs, and must pass, on EVERY platform.

    Constructs the shadow directly against the resolver, no `execute_slices`
    dispatch involved: an executable named `X` sits in a directory, that
    directory becomes the process's real cwd (`monkeypatch.chdir`), and `X`
    is deliberately absent from `PATH`. `_resolve_tool("X", env)` must answer
    `None` -- the only way it could find `X` at all is by implicitly
    searching cwd, which is exactly the hazard both `_resolve_tool`'s own
    docstring and the pre-#510 `_command_on_path` docstring name (a project
    checked out with its own `west.exe`/`openocd.exe` at its root must never
    shadow the real tool).

    On POSIX this is the honest statement of the invariant: `shutil.which`
    never implicitly searches cwd there, so this test exercises the same
    `search_dirs = os.get_exec_path(env)` path `_resolve_tool` always takes
    on this platform, with nothing Windows-specific to catch. On Windows it
    is the identical statement AND it additionally catches the hazard
    `_resolve_tool`'s docstring calls out by name: stdlib `shutil.which`
    there inserts `os.curdir` ahead of every `PATH` entry, so a naive future
    simplification (swapping the hand-rolled `PATHEXT` walk below for a bare
    `shutil.which` call, "since POSIX already uses it") would make this exact
    test go red on that platform, portably reproducing the point of the
    Windows-only integration tests above without needing Windows to prove
    it."""
    shadow_dir = tmp_path / "shadow_cwd"
    shadow_dir.mkdir()
    shadow_name = "X.exe" if os.name == "nt" else "X"
    shadow_tool = shadow_dir / shadow_name
    shadow_tool.write_text("", encoding="utf-8")
    if os.name != "nt":
        os.chmod(shadow_tool, 0o755)

    monkeypatch.chdir(shadow_dir)

    # `X` is reachable ONLY through an implicit cwd search -- `PATH` points
    # at an unrelated, empty directory.
    empty_path_dir = tmp_path / "empty_path"
    empty_path_dir.mkdir()
    env = {"PATH": str(empty_path_dir)}

    resolution = _resolve_tool("X", env)
    assert resolution.resolved is None, (
        f"_resolve_tool resolved `X` to {resolution.resolved!r} -- it exists "
        "only in the process's own current directory and is not on PATH; "
        "the resolver must never implicitly search cwd"
    )


def test_the_spawned_argv_is_the_resolved_absolute_path_not_the_bare_identity(
    tmp_path, monkeypatch
):
    """tan-cli#510's other half, also pinned portably: it is not enough for
    `_resolve_tool` to answer correctly (the test above) if the spawn below
    it hands the platform's own process launcher the plan's bare, unresolved
    identity anyway -- exactly the pre-#510 defect (`Popen([tool, *args],
    ...)` with `tool` still e.g. `"west"`, never `resolved_tool`), and
    exactly what let Windows' `CreateProcess` perform its own separate,
    unhardened implicit search over the resolved one.

    Spies on `subprocess.Popen` (delegating to the real implementation, so
    `execute_slices` still runs its real dispatch -- draining output,
    waiting for exit, everything downstream of the spawn) and asserts what
    reaches `argv[0]`: the absolute path `_resolve_tool` resolved, never the
    plan's bare `tool` string. Portable -- no Windows-specific search-order
    question involved, only "does the spawn use the resolved path" -- and
    would go red on every platform immediately if the tan-cli#510 fix (the
    `[resolved_tool, *spawn_args]` line in `execute_slices`) were ever
    reverted back to spawning `tool`."""
    import tan.commands.build.execute as execute_module

    tool_dir = tmp_path / "toolbin"
    tool_dir.mkdir()
    tool_name = _write_marker_script(tool_dir, "ran")
    monkeypatch.setenv("PATH", str(tool_dir))

    captured_argv: list[list[str]] = []
    real_popen = subprocess.Popen

    def _spy_popen(args, **kwargs):
        captured_argv.append(list(args))
        return real_popen(args, **kwargs)

    monkeypatch.setattr(execute_module.subprocess, "Popen", _spy_popen)

    cmd = json.dumps({"tool": tool_name, "args": [], "cwd": None})
    out = execute_slices(
        parse_build_plan(_plan(cmd, backend="baremetal")),
        build_root=tmp_path,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
    )
    assert out[0].status == "succeeded", out[0].message
    assert len(captured_argv) == 1, captured_argv
    spawned_tool = captured_argv[0][0]
    assert spawned_tool != tool_name, (
        f"Popen was handed the bare identity {tool_name!r} -- the pre-#510 "
        "defect; it must receive the resolved absolute path instead"
    )
    assert Path(spawned_tool).is_absolute(), spawned_tool
    assert Path(spawned_tool) == tool_dir / tool_name, (
        f"Popen argv[0] was {spawned_tool!r}, not the resolved path "
        f"{tool_dir / tool_name}"
    )


def _write_marker_script(directory: Path, marker_text: str) -> str:
    """A real, minimal executable that prints `marker_text` -- a `.bat` on
    Windows (`CreateProcess` launches it directly via `%COMSPEC%`, no
    `shell=True` needed), a `chmod +x` shell script everywhere else. Returns
    the bare filename (no directory, no extension needed to look it up by
    identity), matching the `tan510shadowtool*` convention above."""
    if os.name == "nt":
        path = directory / "tan510dualtool.bat"
        path.write_text(f"@echo {marker_text}\r\n", encoding="utf-8")
    else:
        path = directory / "tan510dualtool"
        path.write_text(f"#!/bin/sh\necho {marker_text}\n", encoding="utf-8")
        os.chmod(path, 0o755)
    return path.name


def test_tool_resolves_against_the_slices_own_env_not_the_parents(tmp_path, monkeypatch):
    """tan-cli#510 review, MAJOR 2: `_resolve_tool` used to read
    `os.environ["PATH"]` directly, 46 lines before `execute_slices` ever
    assembled the slice's OWN `env` -- the one the spawn actually gets --
    so an IDENTICAL plan with `env: {"PATH": "<planbin>"}` and a DIFFERENT
    `dualtool` on the parent's own PATH resolved (and, pre-fix, spawned)
    the PARENT's copy. A plan that pins `PATH` is asking for that PATH to
    be used -- matching pre-fix POSIX `Popen`, which always selected via
    `os.get_exec_path(env)` (the spawn's own env), never the calling
    process's."""
    parent_bin = tmp_path / "parent_bin"
    parent_bin.mkdir()
    plan_bin = tmp_path / "plan_bin"
    plan_bin.mkdir()

    tool_name = _write_marker_script(parent_bin, "PARENT")
    assert _write_marker_script(plan_bin, "PLAN") == tool_name

    monkeypatch.setenv("PATH", str(parent_bin))

    output: list[str] = []
    plan = {
        "schemaVersion": 1, "generatedBy": "g", "boardYaml": "/w/board.yaml", "sku": "S",
        "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
        "executionPolicy": {"missingTool": "skip", "nullCommand": "skip", "unknownBackend": "fail"},
        "slices": [{
            "coreId": "c1", "backend": "baremetal", "buildDir": "build/c1", "appDir": "app",
            "configArtefacts": [], "toolchain": None, "artifacts": [], "debug": {},
            "command": {"tool": tool_name, "args": [], "cwd": None},
            "env": {"PATH": str(plan_bin)}, "envAppendPath": {},
        }],
    }
    out = execute_slices(
        parse_build_plan(json.dumps(plan)),
        build_root=tmp_path,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=output.append,
    )
    assert out[0].status == "succeeded", out[0].message
    joined = "\n".join(output)
    assert "PLAN" in joined, joined
    assert "PARENT" not in joined, joined


def test_bare_west_tool_is_rewritten_to_the_workspace_venv_and_dispatches(tmp_path, monkeypatch):
    """tan-cli#289 / #106: on a host where `tan bootstrap` completed but the
    venv is not on PATH -- every GUI-launched VS Code -- a `tool: "west"`
    slice command must resolve to the west-capable workspace venv's own
    `west`, not stay a bare PATH lookup. `PATH` is deliberately scrubbed of
    anything so this fails loudly if the rewrite ever stops firing: BEFORE
    this fix, `tool` stays the literal string `"west"`, which does not
    resolve on the scrubbed PATH, and this is exactly
    `test_missing_tool_is_skipped_per_policy` above -- status "skipped",
    message `` tool `west` not found ``.

    The venv's `west` is a real file, deliberately not a real EXECUTABLE
    (matching `test_build_planner_python.py`'s identical marker-file
    convention) -- the point under test is dispatch (an absolute path was
    resolved and a launch was ATTEMPTED), not that this stand-in program
    runs cleanly; asserting a real spawn attempt happened (a launch error or
    a real exit code, never the missing-tool skip) is a stronger, more
    cross-platform-reliable signal than depending on the fake binary itself
    being runnable.
    """
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    layout = venv_layout(os.name == "nt")
    venv_bin = tmp_path / ".venv" / layout.bin_dir
    venv_bin.mkdir(parents=True)
    west_path = venv_bin / layout.west
    west_path.write_text("", encoding="utf-8")
    if os.name != "nt":
        os.chmod(west_path, 0o755)

    cmd = '{"tool": "west", "args": ["-c", "print(1)"], "cwd": null}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status != "skipped", out[0].message
    assert out[0].message != "tool `west` not found"


def test_unknown_backend_fails_per_policy(tmp_path):
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd, backend="martian")),
                         build_root=tmp_path, env_lookup=lambda k: None,
                         gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"


def test_cancellation_terminates_a_running_slice(tmp_path):
    """Cancellation is a spec acceptance criterion -- a long slice must be
    stopped, not waited out."""
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "import time; time.sleep(60)"], "cwd": null}}'
    start = time.monotonic()
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[],
                         on_output=lambda s: None, cancelled=lambda: True)
    elapsed = time.monotonic() - start
    assert out[0].status == "cancelled"
    assert elapsed < 10, f"cancellation took {elapsed:.1f}s -- must not wait the slice out"


def test_build_dir_is_created_before_the_tool_runs(tmp_path):
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                    env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert (tmp_path / "build/c1").is_dir()


def test_refuses_a_cwd_that_escapes_the_build_root(tmp_path):
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "../../escape"}}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"
    assert "escape" in out[0].message.lower()
    assert not (tmp_path.parent.parent / "escape").exists()


def test_tool_that_is_a_directory_fails_instead_of_crashing(tmp_path):
    """The tool path exists (so the missing-tool skip does not trigger) but
    is a directory, not an executable -- the spawn itself must fail cleanly,
    never raise out of execute_slices."""
    tool_dir = tmp_path / "not_a_tool"
    tool_dir.mkdir()
    cmd = f'{{"tool": {json.dumps(str(tool_dir))}, "args": [], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"
    assert out[0].message is not None


def test_undecodable_stdout_bytes_are_replaced_not_fatal(tmp_path):
    """A child that writes invalid UTF-8 must not blow up the reader --
    errors='replace' swaps the bad byte for U+FFFD and the slice still
    reports a real outcome."""
    script = (
        "import sys; "
        "sys.stdout.buffer.write(b'before-\\xff\\xfe-after\\n'); "
        "sys.stdout.buffer.flush()"
    )
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", {json.dumps(script)}], "cwd": null}}'
    lines = []
    # backend "baremetal": this is a stdout-decoding concern, unrelated to
    # Zephyr -- see the tan-cli#309 comment on the test above.
    out = execute_slices(parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append)
    assert out[0].status == "succeeded"
    assert lines, "expected at least one output line"
    assert "before-" in lines[0] and "after" in lines[0]


def test_unknown_backend_skipped_when_policy_says_skip(tmp_path):
    plan_json = f"""{{
      "schemaVersion": 1, "generatedBy": "g", "boardYaml": "/w/board.yaml", "sku": "S",
      "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
      "executionPolicy": {{"unknownBackend": "skip"}},
      "slices": [{{
        "coreId": "c1", "backend": "martian", "buildDir": "build/c1", "appDir": "app",
        "configArtefacts": [], "toolchain": null, "artifacts": [], "debug": {{}},
        "command": {{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}},
        "env": {{}}, "envAppendPath": {{}}
      }}]
    }}"""
    out = execute_slices(parse_build_plan(plan_json), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "skipped"


def test_native_is_not_a_legal_backend(tmp_path):
    """C1 regression guard: metadata/schemas/build-plan-v1.schema.json's
    `slices[].backend` enum is zephyr/yocto/baremetal only -- "native" must
    be treated as unknown (fails by default), never dispatched and run."""
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd, backend="native")),
                         build_root=tmp_path, env_lookup=lambda k: None,
                         gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"


def test_cancellation_is_observed_despite_continuous_chatty_output(tmp_path):
    """C2 regression guard: a chatty child (west -> cmake -> ninja is chatty
    by construction) that keeps producing output faster than the poll
    interval must not starve the cancelled() check. Guarded by a watchdog --
    on the old code (cancelled() polled only in the queue.Empty arm) this
    would hang for as long as the child keeps talking, not forever, but
    still far longer than a real cancellation should ever take."""
    chatty_script = (
        "import sys, time\n"
        "end = time.monotonic() + 3\n"
        "while time.monotonic() < end:\n"
        "    sys.stdout.write('x\\n'); sys.stdout.flush()\n"
    )
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", {json.dumps(chatty_script)}], "cwd": null}}'

    out, elapsed = _run_with_watchdog(
        lambda: execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                               env_lookup=lambda k: None, gap_fillers=[],
                               on_output=lambda s: None, cancelled=lambda: True),
        timeout=10,
    )
    assert out[0].status == "cancelled"
    assert elapsed < 5, f"cancellation took {elapsed:.1f}s -- a chatty child starved cancelled()"


def test_cancellation_kills_the_whole_process_tree(tmp_path):
    """C3 regression guard: a grandchild that inherited the stdout pipe (the
    west -> cmake -> ninja shape -- each spawns the next, inheriting stdout)
    must not survive `_terminate`. If it does, the reader thread blocks
    forever waiting for EOF on the pipe and `Popen.__exit__` deadlocks
    closing it -- guarded by a watchdog so a regression fails this test
    instead of hanging the suite.

    Cancellation must not fire until the grandchild genuinely exists --
    `cancelled=lambda: True` alone races the child's own startup (interpreter
    boot + `import subprocess` + spawn easily loses to `cancelled()` being
    polled on the very first drain iteration), which would kill the direct
    child before any grandchild is spawned at all and pass even on the buggy
    code. The child prints a marker line right after spawning the grandchild;
    `cancelled` only trips once that marker has actually been observed."""
    tree_script = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print('grandchild-spawned', flush=True)\n"
        "time.sleep(60)\n"
    )
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", {json.dumps(tree_script)}], "cwd": null}}'

    spawned = threading.Event()

    def on_output(line: str) -> None:
        if "grandchild-spawned" in line:
            spawned.set()

    out, elapsed = _run_with_watchdog(
        lambda: execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                               env_lookup=lambda k: None, gap_fillers=[],
                               on_output=on_output, cancelled=spawned.is_set),
        timeout=15,
    )
    assert spawned.is_set(), "grandchild was never observed as spawned -- test did not exercise C3"
    assert out[0].status == "cancelled"
    assert elapsed < 10, f"took {elapsed:.1f}s -- a surviving grandchild kept the pipe open"


def test_relative_tool_not_on_path_is_skipped_not_run(tmp_path):
    """M1 regression guard: Rust's tool_available (crates/tan-cli/src/util.rs)
    treats a RELATIVE tool as available only via PATH -- a same-named file
    that merely exists in the process's current working directory (but isn't
    on PATH, and isn't referenced by an absolute path) must still be treated
    as missing, not spawned. On Windows this is the CWD-precedence hole
    `shutil.which` alone doesn't close (its own source: "the current
    directory takes precedence on Windows") -- a decoy planted in CWD must
    NOT be picked up over (or in place of) a genuine PATH lookup."""
    decoy = "definitely-not-on-path-decoy-tool.exe"
    (tmp_path / decoy).write_bytes(b"not really a launchable interpreter")
    old_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        cmd = f'{{"tool": {json.dumps(decoy)}, "args": [], "cwd": null}}'
        out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                             env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    finally:
        os.chdir(old_cwd)
    assert out[0].status == "skipped"


def test_unsafe_cwd_fails_even_when_the_tool_is_also_missing(tmp_path):
    """M2 regression guard: dispatch order must match the Rust oracle --
    unsafe-cwd is checked BEFORE missing-tool, so a slice with both stays
    'failed' (loud plan defect), never silently absorbed into
    missingTool's default-skip."""
    cmd = '{"tool": "definitely-not-a-real-tool-xyz", "args": [], "cwd": "../../escape"}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"
    assert "escape" in out[0].message.lower()


# ------------------------------------------- sdk-switch-pristine guard (issue #52)


def _configure(slice_dir: Path, stamp: str | None) -> None:
    """Fake what a prior `west build` (and, when `stamp` is given, a prior
    `tan build`) left behind: a configured nested build dir, optionally
    already stamped with an SDK identity."""
    build = slice_dir / "build"
    build.mkdir(parents=True, exist_ok=True)
    (build / "CMakeCache.txt").write_text("# fake cmake cache\n", encoding="utf-8")
    if stamp is not None:
        (build / ".tan-sdk-root").write_text(stamp, encoding="utf-8")


def test_matching_sdk_stamp_keeps_the_build_dir(tmp_path, monkeypatch):
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v1")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    lines = []
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
                   sdk_root="/sdk/v1")
    assert (slice_dir / "build" / "CMakeCache.txt").is_file(), "matching stamp must not wipe"
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v1"
    assert not any("pristine" in line for line in lines), lines


def test_mismatched_sdk_stamp_wipes_and_restamps_the_build_dir(tmp_path, monkeypatch):
    """The reported case: v0.11.0 -> v0.13.0."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    lines = []
    # backend "baremetal": this test is about the sdk-switch-pristine wipe,
    # orthogonal to Zephyr -- the `pass` command leaves no Zephyr boilerplate
    # behind, which would otherwise trip the tan-cli#309 guard.
    out = execute_slices(parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
                         sdk_root="/sdk/v0.13.0")
    assert out[0].status == "succeeded"
    assert not (slice_dir / "build" / "CMakeCache.txt").exists(), "mismatched stamp must wipe"
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.13.0"
    assert any("running pristine" in line for line in lines), lines


def test_missing_stamp_on_an_already_configured_dir_self_heals_to_pristine(tmp_path, monkeypatch):
    """A build dir that predates this feature (CMakeCache.txt exists, no
    stamp) reads as stale DELIBERATELY -- the only way it ever self-heals."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, stamp=None)
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert not (slice_dir / "build" / "CMakeCache.txt").exists()
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.13.0"


def test_corrupt_non_utf8_stamp_reads_as_a_mismatch_not_a_crash(tmp_path, monkeypatch):
    """`read_sdk_stamp` must fold `UnicodeDecodeError` into "no signal" the
    same as a missing file, not let it escape -- `execute_slices`'s own
    module docstring promises no escaping exception. Under a
    `read_sdk_stamp` regression that catches only `OSError` this test raises
    `UnicodeDecodeError` instead of completing (verified: the whole stamp
    suite otherwise stays green under that mutation)."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, stamp=None)
    (slice_dir / "build" / ".tan-sdk-root").write_bytes(b"\xff\xfe\x00garbage")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert not (slice_dir / "build" / "CMakeCache.txt").exists(), "unreadable stamp must read as stale"
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.13.0"


def test_never_configured_dir_is_never_wiped_but_still_gets_stamped(tmp_path, monkeypatch):
    """No `CMakeCache.txt` at all -- nothing to go stale, so `sdk_stamp_action`
    is always `Keep` here regardless of any prior stamp. The dir still gets
    (re-)stamped before the tool runs, unconditionally, so THIS build's own
    `west build` leaves an honest stamp for the NEXT run to compare against."""
    _stub_manifest_write(monkeypatch)
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    lines = []
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
                   sdk_root="/sdk/v0.13.0")
    assert not any("pristine" in line for line in lines), lines
    assert (
        tmp_path / "build" / "c1" / "build" / ".tan-sdk-root"
    ).read_text(encoding="utf-8") == "/sdk/v0.13.0"


def test_build_dir_override_is_never_touched_by_the_stamp_guard(tmp_path, monkeypatch):
    """A `-d`/`--build-dir` in the slice's argv means west wrote somewhere
    this guard cannot know -- it must never wipe or stamp `<cwd>/build`."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass", "-d", "elsewhere"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert (slice_dir / "build" / "CMakeCache.txt").is_file()
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.11.0"


def test_cwd_outside_build_root_is_never_touched_by_the_stamp_guard(tmp_path, monkeypatch):
    """The wipe target must stay confined under `CONSUMER_BUILD_ROOT`
    (`build`) -- a plan cwd of `src/c1` (still plain-relative) must not put
    the wipe target at `<project>/src/c1/build`, which may hold files the
    build never created."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "src" / "c1"
    _configure(slice_dir, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "src/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert (slice_dir / "build" / "CMakeCache.txt").is_file()
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.11.0"


def test_unresolved_sdk_root_never_wipes(tmp_path):
    """`sdk_root=None` (unresolved -- the default, and what every OTHER test
    in this file passes) means nothing to compare against: the guard must
    never wipe on that, and never write a stamp with no key."""
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert (slice_dir / "build" / "CMakeCache.txt").is_file()
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v0.11.0"


def test_mismatched_sdk_stamp_records_a_coded_sdk_switch_issue(tmp_path, monkeypatch):
    """The pristine wipe must not be stderr-only: `tan.commands.build_cmd`
    folds `execute_module.last_sdk_switch_issues()` into the JSON envelope,
    the same way the post-build manifest signal is threaded, since the VS
    Code extension only ever sees the envelope, not `on_output`'s stream."""
    import tan.commands.build.execute as execute_module

    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    issues = execute_module.last_sdk_switch_issues()
    assert [i.code for i in issues] == ["build.sdk-switch-pristine"]
    assert issues[0].severity == "warning"
    assert "running pristine" in issues[0].message


def test_matching_sdk_stamp_records_no_sdk_switch_issues_and_overwrites_a_prior_calls(
    tmp_path, monkeypatch
):
    """A call with nothing to wipe must read back an EMPTY list, even right
    after a call that recorded one -- always freshly overwritten, never
    appended-to across calls."""
    import tan.commands.build.execute as execute_module

    _stub_manifest_write(monkeypatch)
    mismatched = tmp_path / "build" / "c1"
    _configure(mismatched, "/sdk/v0.11.0")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert execute_module.last_sdk_switch_issues()  # sanity: the previous call recorded one

    matching_root = tmp_path.parent / "matching-root"
    slice_dir = matching_root / "build" / "c1"
    _configure(slice_dir, "/sdk/v0.13.0")
    execute_slices(parse_build_plan(_plan(cmd)), build_root=matching_root,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root="/sdk/v0.13.0")
    assert execute_module.last_sdk_switch_issues() == []


def test_sdk_root_for_stamp_is_preferred_over_sdk_root_for_the_stamp_comparison(
    tmp_path, monkeypatch
):
    """`tan.commands.build_cmd.build` threads a NORMALIZED, workspace-root-
    anchored form here (`tan.core.plan_exec.normalize_path`) while `sdk_root`
    itself stays raw (still consumed for the manifest emit and `${SDK_ROOT}`
    token substitution) -- the stamp comparison must key on the normalized
    form, not the raw one, even when the two spell the same checkout
    differently (tan-cli#163)."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v1")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    lines = []
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
                   sdk_root="../alp-sdk", sdk_root_for_stamp="/sdk/v1")
    assert not any("pristine" in line for line in lines), lines
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v1"


def test_matching_root_but_different_plan_commit_still_wipes(tmp_path, monkeypatch):
    """Guards `execute_slices` actually threading `plan.sdk_commit` into the
    stamp key -- every OTHER guard test's plan (via `_plan()`) carries no
    `sdkCommit` at all, so a mutation reading `None` regardless of the plan
    (e.g. `sdk_stamp_key(stamp_root, None)`) would leave every other case in
    this file green."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v1@deadbee")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    plan_doc = json.loads(_plan(cmd))
    plan_doc["sdkCommit"] = "3ffd8774"
    lines = []
    execute_slices(parse_build_plan(json.dumps(plan_doc)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
                   sdk_root="/sdk/v1")
    assert not (slice_dir / "build" / "CMakeCache.txt").exists(), "different commit at same root must wipe"
    # Under a `plan.sdk_commit -> None` regression this would instead read
    # back the bare root "/sdk/v1" (no "@3ffd8774"), the one assertion in
    # this file that catches it.
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v1@3ffd8774"
    assert any("running pristine" in line for line in lines), lines


# --------------------------------- manual `--pristine` override (tan-cli#427, #163, #183)


def test_force_pristine_wipes_even_a_matching_stamp(tmp_path, monkeypatch):
    """`tan build --pristine`'s whole point: force the wipe even when the
    automatic stamp comparison would have said `keep` (a matching stamp)."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v1")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    lines = []
    out = execute_slices(
        parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
        sdk_root="/sdk/v1", force_pristine=True,
    )
    assert out[0].status == "succeeded"
    assert not (slice_dir / "build" / "CMakeCache.txt").exists(), "--pristine must wipe even a matching stamp"
    assert (slice_dir / "build" / ".tan-sdk-root").read_text(encoding="utf-8") == "/sdk/v1"
    assert any("--pristine passed; wiping build dir" in line for line in lines), lines

    import tan.commands.build.execute as execute_module

    codes = [i.code for i in execute_module.last_sdk_switch_issues()]
    assert codes == ["build.sdk-switch-pristine"], codes
    assert "build.pristine-skipped" not in codes


def test_force_pristine_respects_both_wipe_guards(tmp_path, monkeypatch):
    """`--pristine` must not widen where the wipe is allowed to touch: an
    overridden (`-d`) build dir and a cwd outside `build/` are both declined,
    each reported as its own `build.pristine-skipped` reason -- not a single
    generic message that would leave the user guessing which one applied."""
    _stub_manifest_write(monkeypatch)

    overridden_dir = tmp_path / "build" / "c1"
    _configure(overridden_dir, "/sdk/v1")
    overridden_cmd = (
        f'{{"tool": {PYTHON}, "args": ["-c", "pass", "-d", "elsewhere"], "cwd": "build/c1"}}'
    )
    lines: list[str] = []
    execute_slices(
        parse_build_plan(_plan(overridden_cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append,
        sdk_root="/sdk/v1", force_pristine=True,
    )
    assert (overridden_dir / "build" / "CMakeCache.txt").is_file(), (
        "--pristine must not wipe an overridden (-d) build dir"
    )

    import tan.commands.build.execute as execute_module

    overridden_issues = execute_module.last_sdk_switch_issues()
    assert [i.code for i in overridden_issues] == ["build.pristine-skipped"]
    assert "-d" in overridden_issues[0].message or "--build-dir" in overridden_issues[0].message
    assert "build.sdk-switch-pristine" not in [i.code for i in overridden_issues]

    outside_dir = tmp_path / "src" / "c1"
    _configure(outside_dir, "/sdk/v1")
    outside_cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "src/c1"}}'
    execute_slices(
        parse_build_plan(_plan(outside_cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
        sdk_root="/sdk/v1", force_pristine=True,
    )
    assert (outside_dir / "build" / "CMakeCache.txt").is_file(), (
        "--pristine must not wipe a cwd outside build/"
    )
    outside_issues = execute_module.last_sdk_switch_issues()
    assert [i.code for i in outside_issues] == ["build.pristine-skipped"]
    assert "build/" in outside_issues[0].message


def test_force_pristine_is_a_no_op_on_a_never_configured_dir(tmp_path, monkeypatch):
    """A first-ever `tan build --pristine` (no prior build dir at all) has
    nothing to wipe: `build.sdk-switch-pristine`/`-failed` must not fire for
    a dir that never existed, but the suppression must still be REPORTED
    (`build.pristine-skipped`), not silently swallowed -- "pristine" must
    never quietly mean "nothing happened"."""
    _stub_manifest_write(monkeypatch)
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(
        parse_build_plan(_plan(cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
        sdk_root="/sdk/v1", force_pristine=True,
    )

    import tan.commands.build.execute as execute_module

    issues = execute_module.last_sdk_switch_issues()
    codes = [i.code for i in issues]
    assert "build.sdk-switch-pristine" not in codes, "nothing existed to wipe"
    assert "build.sdk-switch-pristine-failed" not in codes
    assert codes == ["build.pristine-skipped"]
    assert "never configured" in issues[0].message or "CMakeCache" in issues[0].message
    # Still stamped, exactly as the automatic path stamps a fresh dir.
    assert (
        tmp_path / "build" / "c1" / "build" / ".tan-sdk-root"
    ).read_text(encoding="utf-8") == "/sdk/v1"


def test_without_pristine_the_guard_behaves_exactly_as_before(tmp_path, monkeypatch):
    """`force_pristine=False` (the default) must reproduce the pre-#427
    behaviour byte for byte: no `build.pristine-skipped` ever, on a plan this
    whole file's OTHER tests already prove keeps/wipes correctly."""
    _stub_manifest_write(monkeypatch)
    slice_dir = tmp_path / "build" / "c1"
    _configure(slice_dir, "/sdk/v1")
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": "build/c1"}}'
    execute_slices(
        parse_build_plan(_plan(cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
        sdk_root="/sdk/v1",
    )

    import tan.commands.build.execute as execute_module

    assert execute_module.last_sdk_switch_issues() == []


# ------------------------------------------- post-build manifest write + signal


def test_manifest_overlay_writes_ok_and_failed_status_for_the_right_slices(
    tmp_path, monkeypatch
):
    """`SliceOutcome.status` -> `system-manifest.yaml`'s `status` (via
    `_WIRE_STATUS`) had no test at all: a mutation reversing the map, or
    defaulting an unmapped status to "ok", left the whole hermetic suite
    green -- dangerous in the direction that ships a flash of a slice that
    failed to build (`status` is the only gate `flash` consults). Exercise
    `execute_slices`'s manifest-write side effect over one succeeding and one
    failing slice and read the actual written YAML back, with
    `tan.planner_root.emit` monkeypatched so no real SDK is needed."""
    import tan.planner_root as planner_root

    fixture_manifest = (
        "schema_version: 1\nhw_info:\n  sku: S\nslices:\n"
        "- core_id: ok_core\n  os: baremetal\n  status: pending\n"
        "- core_id: bad_core\n  os: baremetal\n  status: pending\n"
        "ipc: []\nhelper_mcus: []\nboot_order: []\n"
    )
    monkeypatch.setattr(planner_root, "emit", lambda *a, **k: fixture_manifest)

    # backend "baremetal" on both slices, not "zephyr": this test is about
    # `status` -> manifest wiring, not Zephyr artefact evidence -- a "zephyr"
    # backend here would trip the tan-cli#309 guard and force ok_core's real
    # exit-0 "pass" to read back as "failed" too, breaking the very
    # succeeded-vs-failed distinction this test exists to pin.
    plan_json = f"""{{
      "schemaVersion": 1, "generatedBy": "g",
      "boardYaml": {json.dumps(str(tmp_path / "board.yaml"))},
      "sku": "S", "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
      "executionPolicy": {{"missingTool": "skip", "nullCommand": "skip", "unknownBackend": "fail"}},
      "slices": [
        {{"coreId": "ok_core", "backend": "baremetal", "buildDir": "build/ok_core", "appDir": "app",
          "configArtefacts": [], "toolchain": null, "artifacts": [], "debug": {{}},
          "command": {{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}},
          "env": {{}}, "envAppendPath": {{}}}},
        {{"coreId": "bad_core", "backend": "baremetal", "buildDir": "build/bad_core", "appDir": "app",
          "configArtefacts": [], "toolchain": null, "artifacts": [], "debug": {{}},
          "command": {{"tool": {PYTHON}, "args": ["-c", "raise SystemExit(1)"], "cwd": null}},
          "env": {{}}, "envAppendPath": {{}}}}
      ]
    }}"""

    execute_slices(parse_build_plan(plan_json), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
                   sdk_root=_sdk_shaped(tmp_path))

    written = (tmp_path / "build" / "system-manifest.yaml").read_text(encoding="utf-8")
    manifest = parse_system_manifest(written)
    ok = next(s for s in manifest.slices if s["core_id"] == "ok_core")
    bad = next(s for s in manifest.slices if s["core_id"] == "bad_core")
    assert ok["status"] == "ok"
    assert bad["status"] == "failed"


def test_held_outcomes_reach_the_manifest_overlay_with_explicit_empty_artefact(
    tmp_path, monkeypatch
):
    """tan-cli #89 MINOR 4 (oracle `execute/mod.rs:379-400`): a slice the
    CALLER already decided not to dispatch (`build_cmd._dispatch` holding
    back a token-substitution-demoted slice) must still land in the written
    `system-manifest.yaml` -- not be left at its plan-time `status`/
    `output_artefact` forever. `held_outcomes` is folded into the overlay
    alongside the dispatched slice's own outcome, and a held slice's
    `output_artefact` overlays as the explicit empty string (never `None`,
    which `overlay_run_results_raw` treats as "leave the plan-time value
    alone")."""
    import tan.planner_root as planner_root

    from tan.commands.build.execute import SliceOutcome

    fixture_manifest = (
        "schema_version: 1\nhw_info:\n  sku: S\nslices:\n"
        "- core_id: ok_core\n  os: zephyr\n  status: pending\n"
        "- core_id: held_core\n  os: zephyr\n  status: pending\n"
        "  output_artefact: build/held_core/build/zephyr/zephyr.elf\n"
        "ipc: []\nhelper_mcus: []\nboot_order: []\n"
    )
    monkeypatch.setattr(planner_root, "emit", lambda *a, **k: fixture_manifest)

    # Mirrors `build_cmd._dispatch`: `execute_slices` only ever sees the
    # RUNNABLE subset of the plan (the held slice is not one of its slices),
    # so the only way its manifest overlay learns `held_core` existed is via
    # `held_outcomes`.
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}}'
    plan_doc = json.loads(_plan(cmd, backend="zephyr"))
    plan_doc["slices"][0]["coreId"] = "ok_core"

    execute_slices(
        parse_build_plan(json.dumps(plan_doc)),
        build_root=tmp_path,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
        sdk_root=_sdk_shaped(tmp_path),
        held_outcomes=[
            SliceOutcome(
                "held_core", "skipped", None, "toolchain root unresolved",
                output_artefact="",
            )
        ],
    )

    written = (tmp_path / "build" / "system-manifest.yaml").read_text(encoding="utf-8")
    manifest = parse_system_manifest(written)
    held = next(s for s in manifest.slices if s["core_id"] == "held_core")
    assert held["status"] == "skipped"
    # The stale plan-time artefact must be CLEARED, not left in place --
    # `output_artefact=""` is the explicit-clear convention, distinct from
    # `None` ("preserve whatever is already there").
    assert held.get("output_artefact", "") == ""


def test_successful_slice_resolves_the_real_on_disk_elf(tmp_path):
    """A slice that actually leaves `<cwd>/build/zephyr/zephyr.elf` behind
    (what west's default nested output looks like) must resolve it into
    `SliceOutcome.output_artefact`/`build_dir` -- fed into the post-build
    manifest so `run`/`size`/`flash` find the real artefact, not a guess."""
    elf_dir = tmp_path / "build" / "c1" / "build" / "zephyr"
    script = (
        f"import os; os.makedirs({json.dumps(str(elf_dir))}, exist_ok=True); "
        f"open(os.path.join({json.dumps(str(elf_dir))}, 'zephyr.elf'), 'w').close()"
    )
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", {json.dumps(script)}], "cwd": "build/c1"}}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "succeeded"
    assert out[0].output_artefact == os.path.abspath(str(elf_dir / "zephyr.elf"))
    assert out[0].build_dir == os.path.abspath(str(tmp_path / "build" / "c1" / "build"))


def test_a_failed_slice_reports_no_artefact(tmp_path):
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "raise SystemExit(1)"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert out[0].status == "failed"
    assert out[0].output_artefact is None
    assert out[0].build_dir is None


def test_execute_slices_writes_the_manifest_as_a_side_effect_and_records_the_signal(tmp_path):
    """No discoverable SDK near a synthetic `boardYaml` -- the write must
    fail gracefully (never raise), report itself via `on_output` (never
    silent), and leave the recorder at the honest `(False, None)`."""
    from tan.commands.build import execute as execute_module

    execute_module.reset_last_manifest_write()
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "pass"], "cwd": null}}'
    lines = []
    execute_slices(parse_build_plan(_plan(cmd)), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lines.append)

    assert execute_module.last_manifest_write() == (False, None)
    assert any("system-manifest.yaml" in line for line in lines), lines
    assert not (tmp_path / "build" / "system-manifest.yaml").exists()


def test_reset_last_manifest_write_clears_a_previous_calls_leftover(tmp_path):
    from tan.commands.build import execute as execute_module

    execute_module._last_manifest_write = execute_module._ManifestWriteSignal(
        manifest_written=True, native_sim_target=True
    )
    execute_module.reset_last_manifest_write()
    assert execute_module.last_manifest_write() == (False, None)


def test_execute_slices_writes_a_real_manifest_when_the_sdk_is_discoverable(tmp_path):
    """Calling `execute_slices` directly (as every other test in this file
    does) passes no `sdk_root=`, so this exercises the same fallback a real
    `tan build` invocation hits only when `--sdk-root` is unresolved: falling
    back to discovering one near the plan's own `boardYaml`. Requires
    `ALP_SDK_ROOT`, same gate as `tests/commands/test_build_manifest.py`'s own
    real-SDK case.

    `build_root` is `tmp_path`, NOT `board_yaml.parent` -- the two are
    independent (SDK discovery walks up from `board_yaml`; the manifest is
    written under `build_root`), so pointing `build_root` at the real
    checkout bought no extra coverage and instead wrote a `build/` directory
    into it (and the real example's own `board.yaml.parent` is a read-only
    checkout in this project's own dev setup)."""
    if SDK is None:
        import pytest

        pytest.skip("set ALP_SDK_ROOT to an alp-sdk checkout to exercise the real write")

    board_yaml = SDK / "examples" / "aen" / "aen-analog-validate" / "board.yaml"
    assert board_yaml.is_file(), "fixture example moved -- update the path"

    from tan.commands.build import execute as execute_module

    manifest_path = tmp_path / "build" / "system-manifest.yaml"
    execute_module.reset_last_manifest_write()
    plan_json = f"""{{
      "schemaVersion": 1, "generatedBy": "g", "boardYaml": {json.dumps(str(board_yaml))},
      "sku": "S", "buildRoot": "build", "sharedArtefacts": [], "warnings": [],
      "slices": []
    }}"""
    execute_slices(parse_build_plan(plan_json), build_root=tmp_path,
                   env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)
    assert manifest_path.is_file()
    manifest_written, native_sim_target = execute_module.last_manifest_write()
    assert manifest_written is True
    assert native_sim_target is False  # AEN801 has no native_sim slice


# ---------------------------------------------------------- tan-cli#307 -----
# `west build`'s own topdir resolution walks up from the SPAWNED PROCESS's
# cwd, independent of the binary tan already resolved -- pin it to the
# workspace `west_workspace_dir` resolved instead of letting an ancestor
# `.west` win. See [`_pin_west_workspace`]'s own docstring for the mechanism.


def test_pin_west_workspace_is_a_noop_when_no_workspace_resolved(tmp_path):
    cwd = tmp_path / "build" / "c1"
    args = ["build", "-b", "board", "/app"]
    assert _pin_west_workspace(cwd, args, None) == (cwd, args)


def test_pin_west_workspace_is_a_noop_for_a_non_build_verb(tmp_path):
    """This pin only knows how to preserve `west build`'s own
    default-build-dir rule -- any other west verb is left untouched rather
    than guessed at."""
    cwd = tmp_path / "build" / "c1"
    workspace = tmp_path / "ws"
    args = ["flash", "--build-dir", str(cwd / "build")]
    assert _pin_west_workspace(cwd, args, workspace) == (cwd, args)


def test_pin_west_workspace_is_a_noop_when_the_plan_already_overrides_build_dir(tmp_path):
    """A plan-supplied `-d`/`--build-dir` may already be an absolute path (or
    a relative one this function has no safe way to re-anchor) -- either way
    it is left exactly as given, never doubled up."""
    cwd = tmp_path / "build" / "c1"
    workspace = tmp_path / "ws"
    args = ["build", "-d", "elsewhere", "-b", "board", "/app"]
    assert _pin_west_workspace(cwd, args, workspace) == (cwd, args)


def test_pin_west_workspace_redirects_cwd_and_injects_the_original_build_dir(tmp_path):
    """The happy path: `cwd` becomes the resolved workspace, and an explicit
    `-d <original cwd>/build` preserves the exact location `west build`
    would otherwise have defaulted to from the (now abandoned) original
    `cwd` -- so the effective build-dir location is byte-identical to
    before this fix, only WHICH directory `west` resolves its topdir from
    changes."""
    cwd = tmp_path / "build" / "c1"
    workspace = tmp_path / "ws"
    args = ["build", "-b", "board", "/app"]
    new_cwd, new_args = _pin_west_workspace(cwd, args, workspace)
    assert new_cwd == workspace
    assert new_args == ["build", "-d", str(cwd / "build"), "-b", "board", "/app"]


# ---------------------------------------------------------- tan-cli#697 -----
# `_pin_west_workspace` (above) redirects `west build`'s own cwd to the
# resolved workspace -- but `west build`'s OWN source-directory sanity check
# then calls `os.path.relpath(self.source_dir)` with no explicit `start`,
# which on Windows RAISES (rather than returning a path) when its two
# arguments live on different drive letters. `cross_drive_source_refusal`
# (`tan.core.plan_exec`) heads that off by refusing BEFORE `west` is ever
# spawned. See that function's own docstring for why `ntpath.splitdrive`
# makes this exercisable here even though the crash it prevents only fires
# on Windows.
#
# Every refusal-firing case below is parametrised over `_real_zephyr_build_
# args` -- a REAL oracle argv, `--`/defines tail included -- rather than a
# hand-rolled `["build", "-b", "board", source_dir]` guess: this module's
# first cut of these tests used exactly that hand-rolled shape, which cannot
# exercise the `args[-1]` bug `west_build_source_dir` replaced (see that
# helper's own docstring) because it never carries the trailing tokens the
# bug actually tripped over.


def test_cross_drive_refusal_is_a_noop_when_no_workspace_resolved(tmp_path):
    args = _real_zephyr_build_args("E:/proj/app")
    assert cross_drive_source_refusal(None, args) is None


def test_cross_drive_refusal_is_a_noop_for_a_non_build_verb(tmp_path):
    args = ["flash", "--build-dir", "E:/proj/app/build"]
    assert cross_drive_source_refusal(Path("C:/ws"), args) is None


def test_cross_drive_refusal_is_a_noop_when_the_plan_already_overrides_build_dir(tmp_path):
    """Matches `_pin_west_workspace`'s own no-op for this shape: an explicit
    `-d` means the pin never rewrites `cwd`, so west's own cwd never moves
    to the (possibly different-drive) workspace in the first place -- there
    is nothing for this refusal to head off."""
    args = _real_zephyr_build_args("E:/proj/app")
    args = [args[0], "-d", "elsewhere", *args[1:]]
    assert cross_drive_source_refusal(Path("C:/ws"), args) is None


def test_cross_drive_refusal_is_a_noop_on_posix_paths(tmp_path):
    """Neither side carries a Windows drive letter -- the crash this exists
    to head off is a Windows-only fact, and a POSIX layout is never refused
    over it."""
    args = _real_zephyr_build_args("/proj/app")
    assert cross_drive_source_refusal(Path("/ws"), args) is None


def test_cross_drive_refusal_is_a_noop_when_both_sides_share_a_drive(tmp_path):
    args = _real_zephyr_build_args("C:/proj/app")
    assert cross_drive_source_refusal(Path("C:/ws"), args) is None


def test_cross_drive_refusal_is_case_insensitive_on_the_drive_letter(tmp_path):
    args = _real_zephyr_build_args("c:/proj/app")
    assert cross_drive_source_refusal(Path("C:/ws"), args) is None


def test_cross_drive_refusal_is_a_noop_across_a_sysbuild_slices_extra_flag(tmp_path):
    """A sysbuild slice's command inserts `--sysbuild` BETWEEN the source dir
    and the trailing `--`/defines (`orchestrator.py`'s zephyr command
    builder, `is_sysbuild` branch) -- proving same-drive still no-ops here
    guards against a parser that mistook `--sysbuild` itself for the source
    dir (a real risk for "last positional token before `--`", which
    `west_build_source_dir` deliberately does not do; see its docstring)."""
    plan = json.loads(
        (_ORACLE_PLANS / "connectivity_iot-fleet-ota.build-plan.json").read_text(
            encoding="utf-8"
        )
    )
    slice_ = next(s for s in plan["slices"] if s["backend"] == "zephyr")
    args = list(slice_["command"]["args"])
    assert "--sysbuild" in args
    args[3] = "C:/proj/app"
    assert cross_drive_source_refusal(Path("C:/ws"), args) is None


def test_cross_drive_refusal_names_both_mounts(tmp_path):
    args = _real_zephyr_build_args("E:/proj/app")
    workspace_dir = Path("C:/ws")
    refusal = cross_drive_source_refusal(workspace_dir, args)
    assert refusal is not None
    assert CROSS_DRIVE_MSG in refusal.message
    assert "`C:`" in refusal.message
    assert "`E:`" in refusal.message
    # `str(workspace_dir)` -- not the literal `"C:/ws"` -- since `Path`
    # stringifies drive-letter paths with `\` on a real Windows host
    # (`PureWindowsPath("C:/ws")` -> `"C:\\ws"`) while this box's `Path` is
    # POSIX and never rewrites the separator: a literal-string assertion
    # here passed on POSIX and would have FAILED on the required
    # windows-latest CI runner the moment `workspace_dir` embeds a real
    # `PureWindowsPath`.
    assert str(workspace_dir) in refusal.message
    assert "E:/proj/app" in refusal.message


def test_cross_drive_workspace_is_refused_before_spawn(tmp_path, monkeypatch):
    """End to end through `execute_slices`, reproducing the mechanism (not
    the literal Windows filesystem, which this box does not have): a
    `west_workspace_dir` resolution that lands on a different DRIVE LETTER
    than the plan's own source directory. Proves the REFUSAL, not merely a
    message -- `subprocess.Popen` is monkeypatched to raise if `west` is
    ever spawned, so the west subprocess that would have hit the real
    `ValueError` (`scripts/west_commands/build.py:534`, upstream) never gets
    the chance to; the raw traceback the issue reports has nothing left to
    escape from."""
    import tan.commands.build.execute as execute_module

    monkeypatch.setattr(execute_module, "west_workspace_dir", lambda *a, **k: Path("C:/ws"))

    def _must_not_spawn(*args, **kwargs):
        raise AssertionError("west must never be spawned for a refused cross-drive slice")

    monkeypatch.setattr(execute_module.subprocess, "Popen", _must_not_spawn)

    args = _real_zephyr_build_args("E:/proj/app")
    cmd = json.dumps({"tool": "west", "args": args, "cwd": None})
    out = execute_slices(
        parse_build_plan(_plan(cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
    )
    assert out[0].status == "failed"
    assert out[0].exit_code is None
    assert CROSS_DRIVE_MSG in out[0].message
    assert "`C:`" in out[0].message
    assert "`E:`" in out[0].message
    # tan-cli#697 review: the short `manifest_message` form (see
    # [`SliceOutcome.manifest_message`]) is what reaches
    # `system-manifest.yaml` -- must name both mounts too, without the
    # absolute paths `message` carries for this run's own stdout/envelope.
    assert out[0].manifest_message is not None
    assert CROSS_DRIVE_MSG in out[0].manifest_message
    assert "C:" in out[0].manifest_message
    assert "E:" in out[0].manifest_message
    assert "E:/proj/app" not in out[0].manifest_message


def test_cross_drive_refusal_reverts_to_a_generic_exit_code_message_pre_fix(tmp_path, monkeypatch):
    """PROOF that the specific message is what this fix adds, not something
    an unrelated code path already produced: with the refusal itself
    disabled (simulating the pre-fix state), the same cross-drive plan spawns
    `west` -- which here is a real, tiny stand-in that raises the exact
    `ValueError` west's own `_sanity_check_source_dir` raises, so the
    outcome degrades to the generic `terminated with exit code` message the
    issue complains an operator cannot tell apart from any other failure.

    `_plant_spawnable_west` (below) -- not a POSIX-only `#!` shebang script
    -- makes the stand-in itself spawnable on Windows too (a shebang line is
    not honoured there: `CreateProcess` would report `WinError 193`, not
    launch anything, and the outcome under test would be a launch error, not
    the exit-code message this test asserts). The raising code instead lives
    in a script literally named `build`, planted in the spawned process's own
    cwd -- python (what `_plant_spawnable_west`'s stand-in actually is, on
    every platform) resolves a bare positional script argument relative to
    its cwd, so `west build ...` -> `python build ...` finds and runs it
    regardless of host."""
    import tan.commands.build.execute as execute_module

    fake_workspace = tmp_path / "ws"
    fake_workspace.mkdir()
    monkeypatch.setattr(execute_module, "west_workspace_dir", lambda *a, **k: fake_workspace)
    # `execute.py` imported the name with `from tan.core.plan_exec import
    # cross_drive_source_refusal` -- patch it where it is LOOKED UP (this
    # module's own namespace), not where it is defined; patching
    # `tan.core.plan_exec.cross_drive_source_refusal` itself would leave
    # `execute_module`'s already-bound reference untouched.
    monkeypatch.setattr(execute_module, "cross_drive_source_refusal", lambda *a, **k: None)

    (fake_workspace / "build").write_text(
        "raise ValueError(\"path is on mount 'E:', start on mount 'C:'\")\n",
        encoding="utf-8",
    )

    fake_west = tmp_path / "fake-west-dir" / ("west.exe" if os.name == "nt" else "west")
    _plant_spawnable_west(fake_west)
    monkeypatch.setattr(
        execute_module, "west_program", lambda *a, **k: str(fake_west)
    )
    monkeypatch.setattr(
        execute_module, "_resolve_tool",
        lambda tool, env: execute_module._ToolResolution(str(fake_west), "n/a"),
    )

    args = _real_zephyr_build_args("E:/proj/app")
    cmd = json.dumps({"tool": "west", "args": args, "cwd": None})
    out = execute_slices(
        parse_build_plan(_plan(cmd)), build_root=tmp_path,
        env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None,
    )
    assert out[0].status == "failed"
    assert out[0].message.startswith("slice `c1` terminated with exit code:")
    assert CROSS_DRIVE_MSG not in out[0].message


def _plant_spawnable_west(west_path: Path) -> None:
    """A REAL, spawnable stand-in for `west` -- a renamed copy of the running
    interpreter (mirrors `test_doctor_command.py`'s `test_west_resolved_
    reproduces_and_closes_tan_cli_123`, the established recipe for a
    Windows-real `.exe` under the exact required name; DLLs copied alongside
    since PATH is not guaranteed to resolve them for the renamed copy). Lets
    a test drive `west build`'s OWN relative-script-argument resolution: a
    bare positional arg like `build` is a source-file path python resolves
    relative to ITS OWN cwd, so placing a script named `build` inside the
    directory this test expects `west` to be SPAWNED FROM (not the slice's
    build dir) is a real, cross-platform proof that the spawned process's
    cwd -- not merely the workspace `tan` computed on paper -- landed where
    this fix intends."""
    west_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        interpreter_dir = Path(sys.executable).parent
        for dll in interpreter_dir.glob("*.dll"):
            shutil.copy(dll, west_path.parent / dll.name)
        shutil.copy(sys.executable, west_path)
    else:
        west_path.write_text(
            f'#!/bin/sh\nexec {json.dumps(sys.executable)} "$@"\n', encoding="utf-8"
        )
        os.chmod(west_path, 0o755)


def test_west_build_pins_the_resolved_workspace_over_an_ancestor_west(tmp_path, monkeypatch):
    """tan-cli#307 end to end: reproduces the maintainer's exact dirty-host
    layout -- a project inside an ancestor directory that ALSO holds an
    unrelated `.west` (its manifest names `unrelated`, not this SDK), with
    the workspace `tan bootstrap` actually created a SIBLING, not an
    ancestor, of the project. Before this fix `west` would resolve the
    ancestor's `.west` and refuse the `build` extension command entirely;
    this proves the spawned process's cwd lands in the resolved workspace
    instead, by making the `build` verb itself only resolvable as a script
    from there (see [`_plant_spawnable_west`])."""
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)

    ancestor = tmp_path / "dirty"
    (ancestor / ".west").mkdir(parents=True)
    (ancestor / ".west" / "config").write_text("[manifest]\npath = unrelated\n", encoding="utf-8")

    real_ws = tmp_path / "dirty-ws"
    sdk_root = real_ws / "alp-sdk"
    sdk_root.mkdir(parents=True)
    (real_ws / ".west").mkdir()
    (real_ws / ".west" / "config").write_text("[manifest]\npath = alp-sdk\n", encoding="utf-8")

    build_root = ancestor / "work" / "proj"
    build_root.mkdir(parents=True)

    layout = venv_layout(os.name == "nt")
    _plant_spawnable_west(build_root / ".venv" / layout.bin_dir / layout.west)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    probe = real_ws / "cwd.txt"
    argv_probe = real_ws / "argv.txt"
    script = (
        f"import os, sys\n"
        f"args = sys.argv[1:]\n"
        f"open({json.dumps(str(probe))}, 'w').write(os.getcwd())\n"
        f"open({json.dumps(str(argv_probe))}, 'w').write(repr(args))\n"
        # tan-cli#309: a real `west build` leaves Zephyr's own `zephyr/`
        # output dir under the resolved `-d` build dir -- without this the
        # tan-cli#309 guard (no evidence Zephyr's CMake boilerplate ran)
        # would force this slice "failed" even though the stand-in exits 0.
        f"os.makedirs(os.path.join(args[args.index('-d') + 1], 'zephyr'), exist_ok=True)\n"
    )
    (real_ws / "build").write_text(script, encoding="utf-8")

    cmd = json.dumps({"tool": "west", "args": ["build", "-b", "board", "/app"], "cwd": "build/c1"})
    out = execute_slices(
        parse_build_plan(_plan(cmd)),
        build_root=build_root,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
        sdk_root=str(sdk_root),
    )

    assert out[0].status == "succeeded", out[0].message
    assert probe.is_file(), "the `build` script never ran -- west did not spawn from `real_ws`"
    assert Path(probe.read_text(encoding="utf-8")).samefile(real_ws)
    # The effective build-dir location is unchanged: `-d <original slice
    # cwd>/build`, exactly what `west build` would have defaulted to from
    # `build_root/build/c1` before this fix redirected `cwd` itself.
    original_build_dir = str(build_root / "build" / "c1" / "build")
    assert argv_probe.read_text(encoding="utf-8") == repr(
        ["-d", original_build_dir, "-b", "board", "/app",
         "--", "-UZEPHYR_EXTRA_MODULES", f"-DEXTRA_ZEPHYR_MODULES={sdk_root.as_posix()}"]  # tan-cli#1656
    )


# ---------------------------------------------------------- tan-cli#336 -----
# A dangling `$ZEPHYR_BASE` fails the SECOND Zephyr slice of a multi-core
# build while the first succeeds. Root cause (verified against a real
# bootstrapped Zephyr SDK 1.0.1 workspace and a real dual-core E1M-AEN801
# build, `docs/` not needed -- see this repro's own commit message): the
# `_pin_west_workspace` cwd pin (tan-cli#307, above) only fixes west's OWN
# startup topdir search. The zephyr `build` extension command makes a
# SEPARATE, later `west_topdir(self.source_dir)` call
# (`scripts/west_commands/build.py`) that walks from the SLICE'S OWN app
# directory, not cwd. An app bundled inside the workspace tree (an
# SDK-provided shim) still resolves via that walk regardless of
# `ZEPHYR_BASE`; the user's own project -- a SIBLING of the workspace, the
# shape `tan init` always scaffolds, never nested inside it -- has no
# ancestor `.west` at all, so that walk falls through to `$ZEPHYR_BASE` and
# inherits whatever this process saw. West's own `set_zephyr_base`
# (`west/app/main.py`) trusts an already-set `ZEPHYR_BASE` unconditionally,
# with no existence check, so a stale value is never self-corrected --
# unlike an UNSET one, which self-heals to the correct workspace zephyr via
# the manifest. A single-slice test cannot see this: it would only ever
# exercise the "app inside the workspace" shape or the "app outside it"
# shape, never both in the same process the way a real multi-core build
# does, and either shape alone happens to pass.


def _fake_west_build_script() -> str:
    """A minimal, faithful stand-in for zephyr's `build.py`'s own
    `west_topdir(self.source_dir)` call -- NOT a real west/CMake, but the
    one piece of its behaviour this bug lives in: an app under an ancestor
    `.west` resolves regardless of `ZEPHYR_BASE`; an app with no ancestor
    `.west` falls back to `ZEPHYR_BASE` (self-healing to `<cwd>/zephyr`,
    exactly as west's own `set_zephyr_base` does, when unset; trusted
    verbatim, unchecked, when set) and fails with west's OWN literal message
    when that doesn't lead to a workspace either. The argument before `--` is the
    slice's source dir (tan-cli#1656 adds cmake options after `--`); in the test
    plans below, `_pin_west_workspace`'s rewritten args always put it last there.

    On each success path it also writes the `build/CMakeCache.txt`
    `ZEPHYR_BASE:` entry a REAL successful `west build` leaves behind, which
    tan-cli#309's `zephyr_boilerplate_loaded` guard reads as its evidence
    that Zephyr's CMake boilerplate actually ran. Without it this shim exits
    0 having produced nothing, and #309 correctly fails the slice -- masking
    what #336's own assertions are about. The two fixes are orthogonal; the
    fixture has to satisfy both for either to be measurable.
    """
    return (
        "import os, sys\n"
        # The build dir is `-d`'s value when present, NOT `<cwd>/build`:
        # tan-cli#307 pins the child's cwd to the WORKSPACE and injects an
        # explicit `-d <slice dir>/build` to keep the output where it would
        # otherwise have defaulted. A shim writing to `<cwd>/build` would
        # write into the workspace -- which here is where this very script
        # lives, so `makedirs` raises FileExistsError against the file.
        "def ok():\n"
        "    d = sys.argv[sys.argv.index('-d') + 1] if '-d' in sys.argv else os.path.join(os.getcwd(), 'build')\n"
        "    os.makedirs(d, exist_ok=True)\n"
        "    with open(os.path.join(d, 'CMakeCache.txt'), 'w') as fh:\n"
        "        fh.write('ZEPHYR_BASE:PATH=/fake/zephyr\\n')\n"
        "    sys.exit(0)\n"
        "def has_dot_west(p):\n"
        "    while True:\n"
        "        if os.path.isdir(os.path.join(p, '.west')):\n"
        "            return True\n"
        "        parent = os.path.dirname(p)\n"
        "        if parent == p:\n"
        "            return False\n"
        "        p = parent\n"
        "end = sys.argv.index('--') if '--' in sys.argv else len(sys.argv)\n"
        "source_dir = sys.argv[end - 1]\n"
        "if has_dot_west(source_dir):\n"
        "    ok()\n"
        "zb = os.environ.get('ZEPHYR_BASE') or os.path.join(os.getcwd(), 'zephyr')\n"
        "if has_dot_west(os.path.dirname(zb)):\n"
        "    ok()\n"
        "print('FATAL ERROR: Could not find a west workspace in this or any parent directory')\n"
        "sys.exit(1)\n"
    )


def _two_slice_zephyr_plan(app_in_workspace: str, app_outside_workspace: str) -> str:
    """`m55_he`-shaped (app bundled inside the workspace) and
    `m55_hp`-shaped (the user's own project, outside it) slices, mirroring
    the maintainer's real E1M-AEN801 repro exactly enough to reproduce the
    asymmetry -- see this section's own header comment."""
    return json.dumps(
        {
            "schemaVersion": 1,
            "generatedBy": "g",
            "boardYaml": "/w/board.yaml",
            "sku": "S",
            "buildRoot": "build",
            "sharedArtefacts": [],
            "warnings": [],
            "executionPolicy": {
                "missingTool": "skip",
                "nullCommand": "skip",
                "unknownBackend": "fail",
            },
            "slices": [
                {
                    "coreId": "m55_he",
                    "backend": "zephyr",
                    "buildDir": "build/m55_he",
                    "appDir": "app",
                    "configArtefacts": [],
                    "toolchain": None,
                    "artifacts": [],
                    "debug": {},
                    "command": {
                        "tool": "west",
                        "args": ["build", "-b", "board_he", app_in_workspace],
                        "cwd": "build/m55_he",
                    },
                    "env": {},
                    "envAppendPath": {},
                },
                {
                    "coreId": "m55_hp",
                    "backend": "zephyr",
                    "buildDir": "build/m55_hp",
                    "appDir": "app",
                    "configArtefacts": [],
                    "toolchain": None,
                    "artifacts": [],
                    "debug": {},
                    "command": {
                        "tool": "west",
                        "args": ["build", "-b", "board_hp", app_outside_workspace],
                        "cwd": "build/m55_hp",
                    },
                    "env": {},
                    "envAppendPath": {},
                },
            ],
        }
    )


def test_dangling_zephyr_base_does_not_break_a_later_zephyr_slice(tmp_path, monkeypatch):
    """The regression test for tan-cli#336: a dangling `$ZEPHYR_BASE` must
    produce the SAME outcomes as an unset one, for EVERY slice -- not just
    the first. `m55_hp` (the user's-project-shaped slice) is the one that
    actually exercises the bug; `m55_he` passing either way is not
    informative on its own (see this section's header comment), which is
    why this asserts BOTH runs' full outcome lists match, not just that the
    dangling run "mostly" succeeds."""
    real_ws = tmp_path / "ws"
    sdk_root_dir = real_ws / "alp-sdk"
    sdk_root_dir.mkdir(parents=True)
    (real_ws / ".west").mkdir()
    (real_ws / ".west" / "config").write_text("[manifest]\npath = alp-sdk\n", encoding="utf-8")

    # A SIBLING of the workspace, never nested inside it -- the shape
    # `tan init --destination .` always produces.
    build_root = tmp_path / "proj"
    build_root.mkdir(parents=True)

    layout = venv_layout(os.name == "nt")
    _plant_spawnable_west(build_root / ".venv" / layout.bin_dir / layout.west)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    (real_ws / "build").write_text(_fake_west_build_script(), encoding="utf-8")

    plan = _two_slice_zephyr_plan(
        app_in_workspace=str(sdk_root_dir / "firmware" / "shim"),
        app_outside_workspace=str(build_root / "src"),
    )

    def run(zephyr_base: str | None) -> list:
        if zephyr_base is None:
            monkeypatch.delenv("ZEPHYR_BASE", raising=False)
        else:
            monkeypatch.setenv("ZEPHYR_BASE", zephyr_base)
        return execute_slices(
            parse_build_plan(plan),
            build_root=build_root,
            env_lookup=lambda k: None,
            gap_fillers=[],
            on_output=lambda s: None,
            sdk_root=str(sdk_root_dir),
        )

    unset = run(None)
    dangling = run(str(tmp_path / "nonexistent-zephyr-base"))

    unset_statuses = [(o.core_id, o.status) for o in unset]
    dangling_statuses = [(o.core_id, o.status) for o in dangling]
    assert unset_statuses == [("m55_he", "succeeded"), ("m55_hp", "succeeded")], [
        o.message for o in unset
    ]
    assert dangling_statuses == unset_statuses, [o.message for o in dangling]


def test_west_no_workspace_failure_names_the_resolved_workspace_and_zephyr_base(
    tmp_path, monkeypatch
):
    """tan-cli#336's "also in scope" ask: when west fails with "could not
    find a workspace" and tan IS holding a resolved workspace path, the
    slice `reason` must name it -- not just repeat the exit code. Forces
    the failure past the production env-clearing fix above by having the
    PLAN itself pin a bad `ZEPHYR_BASE` on the slice's own `env` ("plan
    wins" -- tan never overrides a value the plan pinned explicitly), on a
    slice whose app has no ancestor `.west` to fall back on."""
    monkeypatch.delenv("ZEPHYR_BASE", raising=False)

    real_ws = tmp_path / "ws"
    sdk_root_dir = real_ws / "alp-sdk"
    sdk_root_dir.mkdir(parents=True)
    (real_ws / ".west").mkdir()
    (real_ws / ".west" / "config").write_text("[manifest]\npath = alp-sdk\n", encoding="utf-8")

    build_root = tmp_path / "proj"
    build_root.mkdir(parents=True)

    layout = venv_layout(os.name == "nt")
    _plant_spawnable_west(build_root / ".venv" / layout.bin_dir / layout.west)
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))

    (real_ws / "build").write_text(_fake_west_build_script(), encoding="utf-8")

    bad_zephyr_base = str(tmp_path / "plan-pinned-bad-zephyr-base")
    plan = json.dumps(
        {
            "schemaVersion": 1,
            "generatedBy": "g",
            "boardYaml": "/w/board.yaml",
            "sku": "S",
            "buildRoot": "build",
            "sharedArtefacts": [],
            "warnings": [],
            "executionPolicy": {
                "missingTool": "skip",
                "nullCommand": "skip",
                "unknownBackend": "fail",
            },
            "slices": [
                {
                    "coreId": "m55_hp",
                    "backend": "zephyr",
                    "buildDir": "build/m55_hp",
                    "appDir": "app",
                    "configArtefacts": [],
                    "toolchain": None,
                    "artifacts": [],
                    "debug": {},
                    "command": {
                        "tool": "west",
                        "args": ["build", "-b", "board_hp", str(build_root / "src")],
                        "cwd": "build/m55_hp",
                    },
                    "env": {"ZEPHYR_BASE": bad_zephyr_base},
                    "envAppendPath": {},
                },
            ],
        }
    )

    out = execute_slices(
        parse_build_plan(plan),
        build_root=build_root,
        env_lookup=lambda k: None,
        gap_fillers=[],
        on_output=lambda s: None,
        sdk_root=str(sdk_root_dir),
    )

    assert out[0].status == "failed"
    assert str(real_ws) in out[0].message, out[0].message
    assert bad_zephyr_base in out[0].message, out[0].message


def test_a_missing_zephyr_sdk_is_named_not_left_as_a_bare_exit_code(tmp_path):
    """tan-cli#419. Zephyr's CMake refuses with

        CMake Error at <zephyr>/cmake/modules/FindZephyr-sdk.cmake:160
          (find_package): Could not find a package configuration file provided
          by "Zephyr-sdk" (requested version 1.0)

    and the slice exits 1. Before this, the envelope said only ``slice `c1`
    terminated with exit code: 1`` -- the cause sat in ~4 KB of pass-through
    CMake text the envelope never named, even though `doctor`'s `zephyrSdk`
    check reports it with the exact remedy. Measured on one host at one
    moment: doctor named it; build's whole serialised envelope contained
    neither "zephyr sdk" nor "sdk install".

    Asserts the CODE and the REMEDY, not merely that the slice failed -- a
    failure with the old bare message would satisfy any weaker check.
    """
    # `backend="baremetal"`: this drives the failure-message path, not Zephyr's
    # own artefact guard (tan-cli#309), which would otherwise decide the status
    # for a `zephyr` slice before the message is built.
    #
    # The CMake text is passed as an ARGUMENT and echoed, not embedded in the
    # `-c` source. Embedding needs three levels of escaping (this file -> JSON
    # -> the child's own literal); the first attempt put a real newline inside
    # a single-quoted child string, so the child died with a SyntaxError,
    # printed nothing, and the test still failed -- for the wrong reason.
    cmake_error = (
        "CMake Error at /w/zephyr/cmake/modules/FindZephyr-sdk.cmake:160 (find_package):\n"
        '  Could not find a package configuration file provided by "Zephyr-sdk" '
        "(requested version 1.0)\n"
    )
    emit = "import sys; sys.stdout.write(sys.argv[1]); raise SystemExit(1)"
    cmd = (
        f'{{"tool": {PYTHON}, "args": ["-c", {json.dumps(emit)}, '
        f'{json.dumps(cmake_error)}], "cwd": null}}'
    )
    seen: list[str] = []
    out = execute_slices(parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=seen.append)

    # The child really did emit the text. Without this the test would pass or
    # fail on something other than what it claims to check.
    assert any("Zephyr-sdk" in line for line in seen), seen
    assert out[0].status == "failed"
    assert out[0].exit_code == 1
    message = out[0].message or ""
    assert "Zephyr SDK" in message, message
    assert "`tan bootstrap`" in message, message
    assert "-t arm-zephyr-eabi" not in message, message  # tan-cli#1520
    assert "doctor --build" in message, message


def test_a_plain_failure_keeps_the_bare_message(tmp_path):
    """The tan-cli#419 re-wording is CONDITIONAL on the watched literal. A
    slice that fails for any other reason must not be told the Zephyr SDK is
    missing -- that would trade one unhelpful message for a wrong one."""
    cmd = f'{{"tool": {PYTHON}, "args": ["-c", "raise SystemExit(4)"], "cwd": null}}'
    out = execute_slices(parse_build_plan(_plan(cmd, backend="baremetal")), build_root=tmp_path,
                         env_lookup=lambda k: None, gap_fillers=[], on_output=lambda s: None)

    assert out[0].status == "failed"
    message = out[0].message or ""
    assert "Zephyr SDK" not in message, message
    assert "terminated with exit code: 4" in message, message
