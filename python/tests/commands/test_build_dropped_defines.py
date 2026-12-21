# SPDX-License-Identifier: Apache-2.0
"""`build.define-not-applied`: a `-D CONFIG_*` Kconfig dropped (tan-cli#1649)."""
import json
import os
import stat
import sys
from types import SimpleNamespace

import pytest

from tan.commands.build.define_check import dropped_define_issues
from tan.core.build_plan import parse_build_plan
from tan.core.plain_zephyr_plan import plain_zephyr_plan
from tests.commands.test_build_command import envelope_of, run_tan

BOARD = "alp_e1m_aen803_m55_he/ae822fa0e5597ls0/rtss_he"
CODE = "build.define-not-applied"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="fake west is a POSIX script")


def _plan_text(app="/x/app", *, args=(), second=False):
    plan = json.loads(plain_zephyr_plan(app, BOARD, []))
    plan["slices"][0]["command"]["args"] += args
    if second:
        other = json.loads(json.dumps(plan["slices"][0]))
        other["coreId"] = "rtss_hp"
        other["buildDir"] = other["command"]["cwd"] = "build/rtss_hp-zephyr"
        plan["slices"].append(other)
    return json.dumps(plan)


def _config(build, text):
    (build / "zephyr").mkdir(parents=True, exist_ok=True)
    (build / "zephyr" / ".config").write_text(text, encoding="utf-8")


def _check(root, defines, *, status="succeeded", warnings=(), **plan_kwargs):
    plan = parse_build_plan(_plan_text(**plan_kwargs))
    outcomes = [SimpleNamespace(status=status, kconfig_warnings=warnings) for _ in plan.slices]
    return dropped_define_issues(plan, outcomes, defines, root)


def _slice_build(root, core="rtss_he"):
    return root / "build" / f"{core}-zephyr" / "build"


def test_dropped_symbol_is_one_warning(tmp_path):
    _config(_slice_build(tmp_path), "CONFIG_A=y\n# CONFIG_LTO is not set\n")
    (issue,) = _check(tmp_path, {"rtss_he": ["-DCONFIG_LTO=y", "-DCONFIG_A=y", "-DSHIELD=s"]})
    assert (issue.code, issue.severity) == (CODE, "warning")
    assert "`rtss_he`" in issue.message and "`CONFIG_LTO=n`" in issue.message


def test_each_core_is_checked_against_its_own_defines(tmp_path):
    for core in ("rtss_he", "rtss_hp"):
        _config(_slice_build(tmp_path, core), "# CONFIG_LTO is not set\n")
    (issue,) = _check(tmp_path, {"rtss_hp": ["-DCONFIG_LTO=y"]}, second=True)
    assert "`rtss_hp`" in issue.message


@pytest.mark.parametrize("status", ["failed", "skipped", "cancelled"])
def test_a_slice_that_did_not_build_is_not_checked(tmp_path, status):
    """Its `.config` may be an earlier run's."""
    _config(_slice_build(tmp_path), "# CONFIG_LTO is not set\n")
    assert _check(tmp_path, {"rtss_he": ["-DCONFIG_LTO=y"]}, status=status) == []


def test_a_redirected_build_dir_is_not_checked(tmp_path):
    _config(_slice_build(tmp_path), "# CONFIG_LTO is not set\n")
    defines = {"rtss_he": ["-DCONFIG_LTO=y"]}
    assert _check(tmp_path, defines, args=["--build-dir=/elsewhere"]) == []


def test_a_non_zephyr_slice_is_not_checked(tmp_path):
    _config(_slice_build(tmp_path), "# CONFIG_LTO is not set\n")
    plan = json.loads(_plan_text())
    plan["slices"][0]["backend"] = "yocto"
    outcome = SimpleNamespace(status="succeeded", kconfig_warnings=())
    defines = {"rtss_he": ["-DCONFIG_LTO=y"]}
    assert dropped_define_issues(parse_build_plan(json.dumps(plan)), [outcome], defines, tmp_path) == []


def test_missing_or_unreadable_config_is_silent(tmp_path):
    defines = {"rtss_he": ["-DCONFIG_LTO=y"]}
    assert _check(tmp_path, defines) == []
    (_slice_build(tmp_path) / "zephyr" / ".config").mkdir(parents=True)  # a directory
    assert _check(tmp_path, defines) == []


def _domains(build, *images, default="app"):
    build.mkdir(parents=True, exist_ok=True)
    entries = "".join(f"  - name: {i}\n    build_dir: '{(build / i).as_posix()}'\n" for i in images)
    (build / "domains.yaml").write_text(f"default: {default}\ndomains:\n{entries}", encoding="utf-8")


def test_sysbuild_reads_each_image_for_its_own_defines(tmp_path):
    build = _slice_build(tmp_path)
    _domains(build, "mcuboot", "app")
    _config(build / "mcuboot", "# CONFIG_LTO is not set\n# CONFIG_B is not set\n")
    _config(build / "app", "CONFIG_LTO=y\n")
    _config(build, "# CONFIG_LTO is not set\n")  # sysbuild's own directory: never read
    assert _check(tmp_path, {"rtss_he": ["-DCONFIG_LTO=y"]}) == []
    defines = ["-DCONFIG_LTO=y", "-Dmcuboot_CONFIG_B=y", "-Dnosuch_CONFIG_B=y", "-DSB_CONFIG_B=y"]
    (issue,) = _check(tmp_path, {"rtss_he": defines})
    assert "image `mcuboot`" in issue.message and "`-D mcuboot_CONFIG_B=y`" in issue.message


def test_unparsable_domains_yaml_checks_nothing(tmp_path):
    build = _slice_build(tmp_path)
    _config(build, "# CONFIG_LTO is not set\n")
    (build / "domains.yaml").write_text("[", encoding="utf-8")
    assert _check(tmp_path, {"rtss_he": ["-DCONFIG_LTO=y"]}) == []


REASON = (
    "warning: LTO (defined at a:1) was assigned the value 'y' but got the value 'n'. "
    "Check these unsatisfied dependencies: FOO (=n). See http://docs"
)


@pytest.mark.parametrize("images,shown", [(("app",), True), (("mcuboot", "app"), False)])
def test_sysbuild_gives_kconfigs_reason_only_when_its_image_is_known(tmp_path, images, shown):
    """One reason in the output, several images: it may be the other image's."""
    build = _slice_build(tmp_path)
    _domains(build, *images)
    for image in images:
        _config(build / image, "# CONFIG_LTO is not set\n")
    defines = ["-DCONFIG_LTO=y", "-Dmcuboot_CONFIG_LTO=y"]
    issues = _check(tmp_path, {"rtss_he": defines}, warnings=(REASON,))
    assert len(issues) == len(images)
    assert all(("FOO (=n)" in i.message) is shown for i in issues)


def test_a_numeric_image_name_is_checked(tmp_path):
    build = _slice_build(tmp_path)
    _domains(build, "01", default="01")
    _config(build / "01", "# CONFIG_LTO is not set\n")
    (issue,) = _check(tmp_path, {"rtss_he": ["-D01_CONFIG_LTO=y"]})
    assert "image `01`" in issue.message


def test_a_bug_in_the_check_is_reported_on_stderr_and_does_not_raise(tmp_path, monkeypatch, capsys):
    def broken(_text):
        raise RuntimeError("boom")

    _config(_slice_build(tmp_path), "# CONFIG_LTO is not set\n")
    monkeypatch.setattr("tan.commands.build.define_check.parse_dotconfig", broken)
    assert _check(tmp_path, {"rtss_he": ["-DCONFIG_LTO=y"]}) == []
    captured = capsys.readouterr()
    assert captured.out == "" and "RuntimeError: boom" in captured.err


@pytest.fixture
def world(tmp_path):
    """A fake `west` that writes `FAKE_CONFIG` as `.config` and prints `FAKE_LOG`."""
    sdk = tmp_path / "alp-sdk"
    (sdk / "scripts").mkdir(parents=True)
    (sdk / "scripts" / "alp_project.py").write_text("# marker\n", encoding="utf-8")
    bindir = tmp_path / ".venv" / "bin"
    bindir.mkdir(parents=True)
    if sys.platform != "win32":
        (bindir / "python").symlink_to(sys.executable)
    west = bindir / "west"
    west.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "if os.environ.get('FAKE_FAIL'): sys.exit(1)\n"
        "os.makedirs('build/zephyr', exist_ok=True)\n"
        "open('build/CMakeCache.txt', 'w').write('ZEPHYR_BASE:PATH=/z\\n')\n"
        "open('build/zephyr/.config', 'w').write(os.environ['FAKE_CONFIG'])\n"
        "print(os.environ.get('FAKE_LOG', ''), file=sys.stderr)\n",
        encoding="utf-8",
    )
    west.chmod(west.stat().st_mode | stat.S_IEXEC)
    out, app = tmp_path / "out", tmp_path / "app"
    (out / ".west").mkdir(parents=True)  # tan-cli#1429: a workspace above the slice
    app.mkdir()
    (app / "CMakeLists.txt").write_text("project(demo)\n", encoding="utf-8")
    return SimpleNamespace(sdk=sdk, bin=bindir, out=out, app=app)


def _run(world, *extra, **env):
    path = f"{world.bin}{os.pathsep}{os.environ.get('PATH', '')}"
    return envelope_of(run_tan(
        "build", "--sdk-root", str(world.sdk), "--build-root", str(world.out),
        "--format", "json", *extra, cwd=world.out,
        env_overrides={"PATH": path, "FAKE_CONFIG": "# CONFIG_LTO is not set\nCONFIG_A=y\n", **env},
    ))


def _messages(env):
    return [i["message"] for i in env["issues"] if i["code"] == CODE]


LOG = (
    "\nwarning: LTO (defined at Kconfig.zephyr:503) was assigned the value 'y' but got the value 'n'. "
    "Check\nthese unsatisfied dependencies: (!NATIVE_LIBRARY) (=n). See\nhttp://docs\n\n"
)


@posix_only
def test_board_build_warns_and_still_succeeds(world):
    route = ("--project", str(world.app), "--board", BOARD)
    env = _run(world, *route, "-D", "CONFIG_LTO=y", "-D", "CONFIG_A=y", FAKE_LOG=LOG)
    assert env["ok"] is True and env["exitCode"] == 0, env["issues"]
    (message,) = _messages(env)
    assert "`-D CONFIG_LTO=y`" in message and message.endswith("(!NATIVE_LIBRARY) (=n)")
    # Rebuild of the same dir, now failing before a configure: the old `.config` is still there.
    env = _run(world, *route, "-D", "CONFIG_LTO=y", "-D", "CONFIG_A=y", FAKE_FAIL="1")
    assert env["ok"] is False and _messages(env) == []


@posix_only
def test_board_build_last_define_wins(world):
    route = ("--project", str(world.app), "--board", BOARD)
    env = _run(world, *route, "-D", "CONFIG_LTO=y", "-D", "CONFIG_LTO=n")
    assert env["ok"] is True and _messages(env) == []


@posix_only
def test_planned_build_core_define_overrides_for_its_core_only(world):
    plan, board = world.out / "plan.json", world.out / "board.yaml"
    plan.write_text(_plan_text(str(world.app), second=True), encoding="utf-8")
    board.write_text("version: 1\n", encoding="utf-8")
    env = _run(
        world, "--plan-from", str(plan), "--board-yaml", str(board), "--execute",
        "-D", "CONFIG_LTO=y", "--core-define", "rtss_hp:CONFIG_LTO=n",
        "--core-define", "rtss_hp:CONFIG_A=n",
    )
    # This synthetic two-slice plan names no board.yaml, so its manifest write fails.
    assert [s["status"] for s in env["data"]["slices"]] == ["ok", "ok"], env["issues"]
    assert [i["code"] for i in env["issues"] if i["severity"] == "error"] == [
        "build.manifest-write-failed"
    ]
    he, hp = _messages(env)
    assert "`rtss_he`" in he and "`-D CONFIG_LTO=y`" in he
    assert "`rtss_hp`" in hp and "`-D CONFIG_A=n`" in hp and "`CONFIG_A=y`" in hp
