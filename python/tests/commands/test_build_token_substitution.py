# SPDX-License-Identifier: Apache-2.0
import json
import shutil
import subprocess

import pytest

from tan.commands.build.token_substitution import (
    TokenSubstitutionError,
    apply_plan_token_substitution,
)
from tan.core.build_plan import parse_build_plan

LEGACY_PLAN = """{
  "schemaVersion": 1, "generatedBy": "g", "boardYaml": "/work/proj/board.yaml", "sku": "S", "buildRoot": "build",
  "slices": [], "sharedArtefacts": [], "warnings": []
}"""


@pytest.fixture
def sdk_root(tmp_path):
    """A bare directory standing in for a resolved alp-sdk checkout -- this
    layer takes `sdk_root` pre-resolved (unlike tan-cli's real resolver), so
    the fixture only needs to exist on disk for `git -C <dir>` to be
    meaningful."""
    d = tmp_path / "sdk"
    d.mkdir()
    return d


def test_legacy_plan_is_untouched_no_op():
    plan = parse_build_plan(LEGACY_PLAN)
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root="/opt/alp-sdk",
        python="python3",
        toolchain_root=None,
    )
    assert out == plan
    assert demoted == []


def test_unknown_plan_path_mode_is_refused_before_any_guard_runs():
    """An unknown mode is refused before any substitution happens."""
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened-v2",
      "boardYaml": "/work/proj/examples/foo/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    with pytest.raises(TokenSubstitutionError) as e:
        apply_plan_token_substitution(
            plan,
            board_yaml_path="/work/proj/examples/foo/board.yaml",
            sdk_root="/opt/alp-sdk",
            python="python3",
            toolchain_root=None,
        )
    assert e.value.code == "build.plan-invalid"
    assert "tokened-v2" in e.value.message


def test_missing_board_yaml_path_is_refused():
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    with pytest.raises(TokenSubstitutionError) as e:
        apply_plan_token_substitution(
            plan,
            board_yaml_path=None,
            sdk_root="/opt/alp-sdk",
            python="python3",
            toolchain_root=None,
        )
    assert e.value.code == "build.plan-invalid"


def test_unresolved_sdk_root_is_refused_not_substituted_empty():
    """Regression: a tokened plan with no resolvable sdk_root must not
    degrade ${SDK_ROOT} to "" -- turning ${SDK_ROOT}/scripts into the bare
    /scripts sails right past the leftover-token guard."""
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [
        { "coreId": "c1", "backend": "zephyr", "buildDir": "build/c1", "appDir": "app",
          "configArtefacts": [], "toolchain": null, "artifacts": {}, "debug": {},
          "command": { "tool": "west", "args": ["build"], "cwd": "build/c1" },
          "env": { "ALP_SDK_ROOT": "${SDK_ROOT}/scripts" }, "envAppendPath": {} }
      ],
      "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    with pytest.raises(TokenSubstitutionError) as e:
        apply_plan_token_substitution(
            plan,
            board_yaml_path="/work/proj/board.yaml",
            sdk_root=None,
            python="python3",
            toolchain_root=None,
        )
    assert e.value.code == "build.sdk-root-unresolved"


def test_tokened_plan_with_matching_project_root_substitutes(sdk_root):
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [
        { "coreId": "c1", "backend": "zephyr", "buildDir": "build/c1", "appDir": "app",
          "configArtefacts": [], "toolchain": null, "artifacts": {}, "debug": {},
          "command": { "tool": "west", "args": ["build"], "cwd": "build/c1" },
          "env": { "ALP_SDK_ROOT": "${SDK_ROOT}" }, "envAppendPath": {} }
      ],
      "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
    )
    assert out.board_yaml == "/work/proj/board.yaml"
    assert out.slices[0].env["ALP_SDK_ROOT"] == str(sdk_root)
    assert demoted == []


def test_slice_confined_toolchain_root_is_demoted_not_a_hard_error(sdk_root):
    """tan-cli #89: an unresolved ${TOOLCHAIN_ROOT} confined to one slice's
    own field must not fail the whole substitution pass -- it comes back as
    a SliceDemotion for the executor to route through
    executionPolicy.missingTool at dispatch instead of erroring here."""
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [
        { "coreId": "m33_sm", "backend": "zephyr", "buildDir": "build/c1", "appDir": "app",
          "configArtefacts": [], "toolchain": null, "artifacts": {}, "debug": {},
          "command": { "tool": "west", "args": ["build"], "cwd": "build/c1" },
          "env": { "ZEPHYR_SDK_INSTALL_DIR": "${TOOLCHAIN_ROOT}" }, "envAppendPath": {} }
      ],
      "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
    )
    assert len(demoted) == 1
    d = demoted[0]
    assert d.slice_index == 0
    assert d.core_id == "m33_sm"
    assert "slices[0].env.ZEPHYR_SDK_INSTALL_DIR" in d.reason
    assert "`tan bootstrap`" in d.reason  # tan-cli#1690: the command that installs one
    # The literal token survives in the (never-dispatched) output plan --
    # not substituted blank.
    assert out.slices[0].env["ZEPHYR_SDK_INSTALL_DIR"] == "${TOOLCHAIN_ROOT}"


def test_leftover_token_after_substitution_is_refused(sdk_root):
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
      "boardYaml": "${UNKNOWN}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    with pytest.raises(TokenSubstitutionError) as e:
        apply_plan_token_substitution(
            plan,
            board_yaml_path="/work/proj/board.yaml",
            sdk_root=str(sdk_root),
            python="python3",
            toolchain_root=None,
        )
    assert e.value.code == "build.plan-token-unresolved"
    assert "${UNKNOWN}" in e.value.message


def test_missing_git_head_is_no_signal_not_a_hard_error(sdk_root):
    """A resolved SDK root that is NOT a git checkout at all (no .git) -- the
    sdkCommit guard must treat "could not resolve HEAD" as no signal (an SDK
    release tarball is a normal, supported setup), not fail the build."""
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened", "sdkCommit": "deadbee",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
    )
    assert demoted == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git must be on PATH for this test")
def test_sdk_commit_mismatch_is_refused(sdk_root):
    def git(*args):
        # `encoding=`, not bare `text=True`: git localises its own messages, so
        # `check=True` capturing a failure decodes them with the platform locale
        # and a `UnicodeDecodeError` would replace the real assertion.
        return subprocess.run(
            ["git", "-C", str(sdk_root), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=True,
        )

    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "x")
    head = git("rev-parse", "--short", "HEAD").stdout.strip()

    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened", "sdkCommit": "0000000",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    assert plan.sdk_commit != head
    with pytest.raises(TokenSubstitutionError) as e:
        apply_plan_token_substitution(
            plan,
            board_yaml_path="/work/proj/board.yaml",
            sdk_root=str(sdk_root),
            python="python3",
            toolchain_root=None,
        )
    assert e.value.code == "build.sdk-commit-mismatch"
    assert "0000000" in e.value.message


@pytest.mark.skipif(shutil.which("git") is None, reason="git must be on PATH for this test")
def test_sdk_commit_match_does_not_refuse(sdk_root):
    def git(*args):
        # See the sibling above: explicit `encoding=`, never the platform locale.
        return subprocess.run(
            ["git", "-C", str(sdk_root), *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", check=True,
        )

    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "x")
    head = git("rev-parse", "--short", "HEAD").stdout.strip()

    json = f"""{{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened", "sdkCommit": "{head}",
      "boardYaml": "${{PROJECT_ROOT}}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }}"""
    plan = parse_build_plan(json)
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
    )
    assert demoted == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git must be on PATH for this test")
def test_git_short_head_does_not_attribute_an_enclosing_repos_commit(tmp_path):
    """tan-cli#488 defect 4, second site: `git -C <root> ...` discovery walks
    UPWARD, so an SDK vendored with no `.git` of its own inside a customer's
    own application repository -- a setup this port explicitly supports --
    used to make `git_short_head` answer with the ENCLOSING app repo's HEAD
    instead of no signal (`""`). Left unfixed, a build stamps a plan's
    `sdkCommit` with the app repo's commit, and the split-brain guard in
    `apply_plan_token_substitution` compares the wrong repository's HEAD.
    """
    from tan.commands.build.token_substitution import (
        _is_own_git_checkout,
        _resolve_git_executable,
        git_short_head,
    )

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
        )

    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-q", "-m", "outer")
    outer_head = git("rev-parse", "--short", "HEAD").stdout.strip()

    vendored_sdk = tmp_path / "vendor" / "alp-sdk"
    vendored_sdk.mkdir(parents=True)

    git_exe = _resolve_git_executable()
    assert git_exe is not None

    # Pre-fix: this returned `outer_head` (the enclosing app repo's HEAD).
    assert git_short_head(vendored_sdk) == ""
    assert _is_own_git_checkout(vendored_sdk, git_exe) is False
    assert _is_own_git_checkout(tmp_path, git_exe) is True

    # And the split-brain guard must not fire off that misattribution: a plan
    # captured with no real signal (`sdkCommit` from a checkout `git_short_head`
    # cannot see) must not be refused as a mismatch against `outer_head`.
    json = """{
      "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened", "sdkCommit": "deadbee",
      "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
      "slices": [], "sharedArtefacts": [], "warnings": []
    }"""
    plan = parse_build_plan(json)
    assert plan.sdk_commit != outer_head
    out, demoted = apply_plan_token_substitution(
        plan,
        board_yaml_path="/work/proj/board.yaml",
        sdk_root=str(vendored_sdk),
        python="python3",
        toolchain_root=None,
    )
    assert demoted == []


# ---------------------------------------------------------------------------
# alp-sdk#866: the sysbuild image prefix follows a relocated project root
# ---------------------------------------------------------------------------

#: The `connectivity/iot-fleet-ota` shape from the planner oracle at alp-sdk
#: 34c11c9de, emitted from a project root named `foo`: an app slice whose app
#: dir IS the project root, an SDK-side shim slice, and an unrelated
#: `mcuboot_` image arg that must never be touched.
_SYSBUILD_PLAN = """{
  "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
  "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
  "slices": [
    { "coreId": "m55_hp", "backend": "zephyr", "buildDir": "build/m55_hp-zephyr",
      "appDir": "${PROJECT_ROOT}/src", "configArtefacts": [], "toolchain": null,
      "artifacts": {}, "debug": {},
      "command": { "tool": "west", "cwd": "build/m55_hp-zephyr", "args": [
        "build", "-b", "alp_e1m_aen801_m55_hp/ae822fa0e5597ls0/rtss_hp", "${PROJECT_ROOT}",
        "--sysbuild", "--", "-DPython3_EXECUTABLE=${PYTHON}",
        "-Dmcuboot_EXTRA_CONF_FILE=${PROJECT_ROOT}/mcuboot.conf",
        "-Dfoo_EXTRA_CONF_FILE=${PROJECT_ROOT}/build/m55_hp-zephyr/alp.conf"] },
      "env": {}, "envAppendPath": {} },
    { "coreId": "m55_he", "backend": "zephyr", "buildDir": "build/m55_he-zephyr",
      "appDir": "${SDK_ROOT}/firmware/alp-stock-shim", "configArtefacts": [],
      "toolchain": null, "artifacts": {}, "debug": {},
      "command": { "tool": "west", "cwd": "build/m55_he-zephyr", "args": [
        "build", "-b", "alp_e1m_aen801_m55_he/ae822fa0e5597ls0/rtss_he",
        "${SDK_ROOT}/firmware/alp-stock-shim", "--sysbuild", "--",
        "-Dalp-stock-shim_EXTRA_CONF_FILE=${PROJECT_ROOT}/build/m55_he-zephyr/alp.conf"] },
      "env": {}, "envAppendPath": {} }
  ],
  "sharedArtefacts": [], "warnings": []
}"""


def _substitute_sysbuild(root: str, sdk_root) -> list[list[str]]:
    out, _ = apply_plan_token_substitution(
        parse_build_plan(_SYSBUILD_PLAN),
        board_yaml_path=f"{root}/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
    )
    return [s.command.args for s in out.slices]


def test_sysbuild_image_prefix_is_kept_when_the_root_name_matches(sdk_root):
    hp, he = _substitute_sysbuild("/a/foo", sdk_root)
    assert hp[-2:] == [
        "-Dmcuboot_EXTRA_CONF_FILE=/a/foo/mcuboot.conf",
        "-Dfoo_EXTRA_CONF_FILE=/a/foo/build/m55_hp-zephyr/alp.conf",
    ]
    assert he[-1] == "-Dalp-stock-shim_EXTRA_CONF_FILE=/a/foo/build/m55_he-zephyr/alp.conf"


def test_sysbuild_image_prefix_follows_a_relocated_project_root(sdk_root):
    """Emitted in `/a/foo`, run from `/b/bar`: sysbuild names the app image
    `bar`, so `-Dfoo_EXTRA_CONF_FILE` would be ignored and the image would
    build without its per-core alp.conf. Only this slice's own alp.conf arg
    is renamed; `mcuboot_` and the SDK-side shim's image are untouched."""
    hp, he = _substitute_sysbuild("/b/bar", sdk_root)
    assert hp == [
        "build", "-b", "alp_e1m_aen801_m55_hp/ae822fa0e5597ls0/rtss_hp", "/b/bar",
        "--sysbuild", "--", "-DPython3_EXECUTABLE=python3",
        "-Dmcuboot_EXTRA_CONF_FILE=/b/bar/mcuboot.conf",
        "-Dbar_EXTRA_CONF_FILE=/b/bar/build/m55_hp-zephyr/alp.conf",
    ]
    assert he[-1] == "-Dalp-stock-shim_EXTRA_CONF_FILE=/b/bar/build/m55_he-zephyr/alp.conf"


# ---------------------------------------------------------------------------
# alp-sdk#3223 / tan-cli#1665: ${BUILD_ROOT}
# ---------------------------------------------------------------------------


def _build_root_plan(arg_prefix: str, keep: str = "${PROJECT_ROOT}/keys/dev_rsa.pem") -> str:
    """One sysbuild slice whose generated files are named under `arg_prefix`
    (`${BUILD_ROOT}` for a new plan, `${PROJECT_ROOT}/build` for an old one),
    plus a `KEEP` env value: a project path outside the build root by
    default."""
    return """{
  "schemaVersion": 1, "generatedBy": "g", "planPathMode": "tokened",
  "boardYaml": "${PROJECT_ROOT}/board.yaml", "sku": "S", "buildRoot": "build",
  "slices": [
    { "coreId": "m33", "backend": "zephyr", "buildDir": "build/m33-zephyr",
      "appDir": "${PROJECT_ROOT}/m33", "configArtefacts": [], "toolchain": null,
      "artifacts": {}, "debug": {},
      "command": { "tool": "west", "cwd": "build/m33-zephyr", "args": [
        "build", "-b", "b", "${PROJECT_ROOT}/m33", "--sysbuild", "--",
        "-DSB_CONF_FILE=PFX/alp_sysbuild.conf",
        "-Dm33_EXTRA_CONF_FILE=PFX/m33-zephyr/alp.conf"] },
      "env": {"KEEP": "KEEPV"}, "envAppendPath": {} }
  ],
  "sharedArtefacts": [], "warnings": []
}""".replace("PFX", arg_prefix).replace("KEEPV", keep)


def _substitute_build_root(plan_text: str, sdk_root, base_dir: str | None):
    out, _ = apply_plan_token_substitution(
        parse_build_plan(plan_text),
        board_yaml_path="/p/proj/board.yaml",
        sdk_root=str(sdk_root),
        python="python3",
        toolchain_root=None,
        base_dir=base_dir,
    )
    return out.slices[0]


def test_build_root_token_lands_generated_files_under_the_build_root(sdk_root):
    sl = _substitute_build_root(_build_root_plan("${BUILD_ROOT}"), sdk_root, "/elsewhere")
    assert sl.command.args[-2:] == [
        "-DSB_CONF_FILE=/elsewhere/build/alp_sysbuild.conf",
        "-Dm33_EXTRA_CONF_FILE=/elsewhere/build/m33-zephyr/alp.conf",
    ]
    # A project path outside the build root (a signing key) stays in the project.
    assert sl.env == {"KEEP": "/p/proj/keys/dev_rsa.pem"}


def test_mixed_plan_is_refused_when_the_build_root_moves(sdk_root):
    """tan moves no path in a plan, so a `${PROJECT_ROOT}/build`
    path in it would miss the files materialise wrote under `/elsewhere`."""
    text = _build_root_plan("${BUILD_ROOT}", keep="${PROJECT_ROOT}/build/keep")
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute_build_root(text, sdk_root, "/elsewhere")
    assert e.value.code == "build.plan-mixed-build-root"
    assert "`slices[0].env.KEEP`" in e.value.message
    assert "Nothing was built." in e.value.message


@pytest.mark.parametrize(
    ("value", "named"),
    [
        ("${PROJECT_ROOT}/build/keys/k.pem", "build/keys/k.pem"),
        ('-DKEY=\\"${PROJECT_ROOT}/build/my keys/k.pem\\"', "build/my keys/k.pem"),
        ("-DKEY=${PROJECT_ROOT}/build/my keys/k.pem", "build/my keys/k.pem"),
        ("${PROJECT_ROOT}/src;${PROJECT_ROOT}/build/a;/x", "build/a"),
    ],
)
def test_mixed_plan_refusal_names_the_file_and_how_to_fix_it(sdk_root, value, named):
    """tan-cli#1689: the plan is new already, so a newer alp-sdk changes nothing."""
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute_build_root(_build_root_plan("${BUILD_ROOT}", keep=value), sdk_root, "/elsewhere")
    assert e.value.code == "build.plan-mixed-build-root"
    assert f"`{named}`" in e.value.message
    assert "out of the build folder" in e.value.message
    assert "without `--build-root`" in e.value.message
    assert "alp-sdk" not in e.value.message


def test_mixed_plan_refusal_names_a_file_in_a_generated_conf(sdk_root):
    text = _build_root_plan("${BUILD_ROOT}").replace(
        '"configArtefacts": []',
        '"configArtefacts": [{"path": "build/m33-zephyr/alp.conf", "contents": '
        '"CONFIG_A=y\\nCONFIG_K=${PROJECT_ROOT}/build/k.pem CONFIG_B=y\\n"}]',
    )
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute_build_root(text, sdk_root, "/elsewhere")
    assert "`build/k.pem`" in e.value.message


@pytest.mark.parametrize("base", [None, "/p/proj", "/p/proj/"])
def test_mixed_plan_is_not_refused_when_the_build_root_is_the_project(sdk_root, base):
    text = _build_root_plan("${BUILD_ROOT}", keep="${PROJECT_ROOT}/build/keep")
    sl = _substitute_build_root(text, sdk_root, base)
    # Both spellings land in /p/proj/build.
    assert sl.env == {"KEEP": "/p/proj/build/keep"}
    assert sl.command.args[-2] == "-DSB_CONF_FILE=/p/proj/build/alp_sysbuild.conf"


def test_token_plan_with_build_root_inside_the_project(sdk_root):
    """`--build-root <proj>/build`: `${BUILD_ROOT}` is `<proj>/build/build`."""
    sl = _substitute_build_root(_build_root_plan("${BUILD_ROOT}"), sdk_root, "/p/proj/build")
    assert sl.command.args[-2] == "-DSB_CONF_FILE=/p/proj/build/build/alp_sysbuild.conf"


@pytest.mark.parametrize("bad", ["/abs", "../up", "C:\\build"])
def test_unanchorable_build_root_is_plan_invalid(sdk_root, bad):
    text = _build_root_plan("${BUILD_ROOT}").replace(
        '"buildRoot": "build"', json.dumps({"buildRoot": bad})[1:-1]
    )
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute_build_root(text, sdk_root, "/elsewhere")
    assert e.value.code == "build.plan-invalid"


def test_old_plan_with_an_odd_build_root_is_not_refused(sdk_root):
    """The `buildRoot` guards run only for a plan that names `${BUILD_ROOT}`."""
    text = _build_root_plan("${PROJECT_ROOT}/build").replace(
        '"buildRoot": "build"', '"buildRoot": "../up"'
    )
    _substitute_build_root(text, sdk_root, None)


def test_build_root_token_defaults_to_the_project_dir(sdk_root):
    sl = _substitute_build_root(_build_root_plan("${BUILD_ROOT}"), sdk_root, None)
    assert sl.command.args[-2] == "-DSB_CONF_FILE=/p/proj/build/alp_sysbuild.conf"


def test_build_root_token_rescopes_the_sysbuild_image_prefix(sdk_root):
    """alp-sdk#866 still holds with ${BUILD_ROOT}: emitted for app dir `foo`,
    built from `m33`, the image-scoped alp.conf is renamed to `m33_`."""
    text = _build_root_plan("${BUILD_ROOT}").replace("-Dm33_EXTRA", "-Dfoo_EXTRA")
    sl = _substitute_build_root(text, sdk_root, "/elsewhere")
    assert sl.command.args[-1] == "-Dm33_EXTRA_CONF_FILE=/elsewhere/build/m33-zephyr/alp.conf"


def test_a_still_unknown_token_is_refused(sdk_root):
    with pytest.raises(TokenSubstitutionError) as e:
        _substitute_build_root(_build_root_plan("${BUILD_ROOT2}"), sdk_root, "/elsewhere")
    assert e.value.code == "build.plan-token-unresolved"
    assert "`${BUILD_ROOT2}`" in e.value.message
