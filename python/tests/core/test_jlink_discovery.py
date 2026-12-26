# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1694: tan accepts only SEGGER's Commander, and the newest install folder wins.

Fake files only; nothing here is ever started. The PATH tests that need Windows' name
matching (`JLink` finds `jlink.exe`) run on Windows; the rest run everywhere."""
from __future__ import annotations

import os

import pytest

from tan.core import jlink_binary as jb

#: The real function: `tests/conftest.py` replaces it with "no install folders" per test.
_INSTALL_ROOTS = jb._install_roots

windows_only = pytest.mark.skipif(os.name != "nt", reason="needs Windows' PATH name matching")
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs POSIX executables and symlinks")


def _file(path, text="#!/bin/sh\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _jdk(home, name="jlink.exe"):
    """A fake JDK; its `bin/<name>` is returned."""
    _file(home / "release", 'JAVA_VERSION="21.0.5"\n')
    _file(home / "bin" / "java.exe")
    return _file(home / "bin" / name)


def _segger(folder, name="JLink.exe", library="JLink_x64.dll"):
    _file(folder / library)
    return _file(folder / name)


def _path(*dirs):
    return {"PATH": os.pathsep.join(str(d) for d in dirs), "PATHEXT": ".COM;.EXE;.BAT;.CMD"}


def _same(a, b):
    return os.path.normcase(a) == os.path.normcase(b)


# ── a JDK on PATH ───────────────────────────────────────────────────────────


@windows_only
def test_a_jdk_on_path_is_not_the_jlink(tmp_path):
    _jdk(tmp_path / "jdk")
    assert jb.resolve_jlink(None, _path(tmp_path / "jdk" / "bin")) is None


@windows_only
def test_the_search_goes_on_along_path_after_a_jdk(tmp_path):
    _jdk(tmp_path / "jdk")
    real = _segger(tmp_path / "segger")
    found = jb.resolve_jlink(None, _path(tmp_path / "jdk" / "bin", tmp_path / "segger"))
    assert _same(found.path, real) and found.source == "PATH"


@windows_only
def test_the_search_goes_on_in_the_install_folders_after_a_jdk(tmp_path, monkeypatch):
    _jdk(tmp_path / "jdk")
    real = _segger(tmp_path / "PF" / "SEGGER" / "JLink_V1016")
    monkeypatch.setattr(jb, "_install_roots", _INSTALL_ROOTS)
    env = {**_path(tmp_path / "jdk" / "bin"), "ProgramFiles": str(tmp_path / "PF")}
    found = jb.resolve_jlink(None, env, platform="win32")
    assert _same(found.path, real) and found.source.startswith("SEGGER install")


@windows_only
def test_a_jlink_shim_of_a_java_version_manager_is_not_the_jlink(tmp_path):
    """No JDK around the shim, but no SEGGER library either, and SEGGER writes `JLink`."""
    _file(tmp_path / "shims" / "jlink.exe")
    _file(tmp_path / "shims2" / "jlink.cmd")
    assert jb.resolve_jlink(None, _path(tmp_path / "shims", tmp_path / "shims2")) is None


@windows_only
def test_an_operators_own_jlink_cmd_wrapper_still_works(tmp_path):
    wrapper = _file(tmp_path / "tools" / "JLink.cmd", "@echo off\n")
    assert _same(jb.resolve_jlink(None, _path(tmp_path / "tools")).path, wrapper)


@posix_only
def test_a_jlinkexe_wrapper_script_needs_no_segger_files(tmp_path):
    wrapper = _file(tmp_path / "bin" / "JLinkExe")
    assert jb.resolve_jlink(None, _path(tmp_path / "bin")).path == wrapper


@posix_only
def test_a_jlinkexe_symlink_works_and_one_to_a_jdk_does_not(tmp_path):
    real = _segger(tmp_path / "opt" / "JLink_V974", "JLinkExe", "libjlinkarm.so.9")
    jdk = _jdk(tmp_path / "jvm", "jlink")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bad").mkdir()
    (tmp_path / "bin" / "JLinkExe").symlink_to(real)
    (tmp_path / "bad" / "JLinkExe").symlink_to(jdk)
    found = jb.resolve_jlink(None, _path(tmp_path / "bad", tmp_path / "bin"))
    assert found.path == str(tmp_path / "bin" / "JLinkExe")
    assert jb.resolve_jlink(None, _path(tmp_path / "bad")) is None


@pytest.mark.parametrize("library", ["JLinkARM.dll", "JLink_x64.dll", "libjlinkarm.so.9",
                                     "libjlinkarm.9.dylib"])
def test_the_segger_library_next_to_it_makes_a_jlink_segger(tmp_path, library):
    assert jb.is_segger_commander(_segger(tmp_path / "s", "JLink.exe", library), "JLink")


@pytest.mark.parametrize("marker", ["release", "lib/modules"])
def test_a_jdk_is_recognised_by_its_own_files(tmp_path, marker):
    exe = _file(tmp_path / "bin" / "jlink.exe")
    assert jb.jdk_home(exe) is None
    _file(tmp_path / marker, 'JAVA_VERSION="21"\n')
    assert _same(jb.jdk_home(exe), os.path.realpath(tmp_path))


def test_a_jlinkexe_wrapper_beside_java_programs_is_kept(tmp_path):
    """`/usr/local/bin` can hold a `JLinkExe` wrapper and Java's programs together."""
    _file(tmp_path / "release", 'JAVA_VERSION="21"\n')
    _file(tmp_path / "bin" / "java")
    assert jb.is_segger_commander(_file(tmp_path / "bin" / "JLinkExe"), "JLinkExe")


# ── an explicit choice ──────────────────────────────────────────────────────


def test_an_explicit_jdk_jlink_is_refused_and_named(tmp_path):
    jdk = _jdk(tmp_path / "jdk")
    assert jb.resolve_jlink(jdk, {}) is None
    assert jb.resolve_jlink(None, {"TAN_JLINK": jdk}) is None
    flag, env = jb.explicit_jdk_refusal(jdk, {}), jb.explicit_jdk_refusal(None, {"TAN_JLINK": jdk})
    assert flag.startswith("--jlink names") and env.startswith("TAN_JLINK names")
    assert jdk in flag and "Java" in flag and "SEGGER" in flag


def test_any_other_explicit_file_keeps_its_meaning(tmp_path):
    mine = _file(tmp_path / "my-commander")
    assert jb.resolve_jlink(mine, {}).path == mine
    assert jb.explicit_jdk_refusal(mine, {}) is None
    # The flag decides: a JDK in TAN_JLINK behind it is never looked at.
    assert jb.explicit_jdk_refusal(mine, {"TAN_JLINK": _jdk(tmp_path / "jdk")}) is None
    assert jb.explicit_jdk_refusal(None, {}) is None


# ── install folders by version ──────────────────────────────────────────────


_ORDER = ["JLink_V1016a", "JLink_V1016", "JLink_V974", "JLink_V968a", "JLink_V968",
          "JLink_V950", "JLink"]


def _names(roots):
    return [os.path.basename(r) for r in roots]


def test_windows_install_folders_are_sorted_by_version(tmp_path):
    for name in sorted(_ORDER):
        (tmp_path / "PF" / "SEGGER" / name).mkdir(parents=True)
    assert _names(_INSTALL_ROOTS({"ProgramFiles": str(tmp_path / "PF")}, "win32")) == _ORDER


def test_both_program_files_folders_are_sorted_together(tmp_path):
    env = {"ProgramFiles": str(tmp_path / "PF"), "ProgramFiles(x86)": str(tmp_path / "PF86")}
    for base, name in (("PF", "JLink_V950"), ("PF", "JLink_V974"),
                       ("PF86", "JLink_V1016"), ("PF86", "JLink_V974")):
        (tmp_path / base / "SEGGER" / name).mkdir(parents=True)
    roots = _INSTALL_ROOTS(env, "win32")
    assert _names(roots) == ["JLink_V1016", "JLink_V974", "JLink_V974", "JLink_V950"]
    # The same version twice: the 64-bit Program Files first.
    assert roots[1].startswith(str(tmp_path / "PF" / "SEGGER"))


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_posix_install_folders_are_sorted_by_version(tmp_path, monkeypatch, platform):
    monkeypatch.setitem(jb._POSIX_INSTALL_DIRS, platform, str(tmp_path))
    for name in sorted(_ORDER):
        (tmp_path / name).mkdir()
    assert _names(_INSTALL_ROOTS({}, platform)) == _ORDER


@posix_only
def test_an_unversioned_symlink_counts_as_the_version_it_points_to(tmp_path, monkeypatch):
    monkeypatch.setitem(jb._POSIX_INSTALL_DIRS, "linux", str(tmp_path))
    for name in ("JLink_V974", "JLink_V1016", "JLink_V950"):
        (tmp_path / name).mkdir()
    (tmp_path / "JLink").symlink_to(tmp_path / "JLink_V974")
    # Below the newer V1016, above V950; the folder that names its version comes first.
    assert _names(_INSTALL_ROOTS({}, "linux")) == [
        "JLink_V1016", "JLink_V974", "JLink", "JLink_V950"
    ]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize(
    ("numbers", "order"),
    [("10.16.0", ["JLink", "JLink_V974"]), ("9.74.1", ["JLink", "JLink_V974"]),
     ("9.50.0", ["JLink_V974", "JLink"])],
)
def test_a_real_jlink_folder_counts_as_the_version_of_its_library(
    tmp_path, monkeypatch, platform, numbers, order
):
    """The names SEGGER ships on Linux: `libjlinkarm.so.9.74.0` and two shorter links."""
    monkeypatch.setitem(jb._POSIX_INSTALL_DIRS, platform, str(tmp_path))
    (tmp_path / "JLink_V974").mkdir()
    _file(tmp_path / "JLink" / "libjlinkarm.so")
    _file(tmp_path / "JLink" / "libjlinkarm.so.9")
    _file(tmp_path / "JLink" / f"libjlinkarm.so.{numbers}")
    assert _names(_INSTALL_ROOTS({}, platform)) == order


@pytest.mark.parametrize("states", ["JLink.exe", "JLink_x64.dll", "JLinkARM.dll"])
def test_a_real_jlink_folder_counts_as_the_version_of_its_windows_files(
    tmp_path, monkeypatch, states
):
    from tan.core import jlink_version

    segger = tmp_path / "PF" / "SEGGER"
    (segger / "JLink_V974").mkdir(parents=True)
    _file(segger / "JLink" / states)
    monkeypatch.setattr(
        jlink_version, "windows_file_version",
        lambda path: (10, 16, 0) if os.path.basename(path) == states and os.path.isfile(path)
        else None,
    )
    env = {"ProgramFiles": str(tmp_path / "PF")}
    assert _names(_INSTALL_ROOTS(env, "win32")) == ["JLink", "JLink_V974"]
    # Numbers that are no J-Link version (none, a generic 1.0.0, a year) leave the folder
    # last and unread, so that doctor names it.
    for numbers in ((0, 0, 0), (1, 0, 0), (2026, 12, 0)):
        monkeypatch.setattr(jlink_version, "windows_file_version", lambda path, n=numbers: n)
        assert _names(_INSTALL_ROOTS(env, "win32")) == ["JLink_V974", "JLink"]
        assert jlink_version.installed_version(str(segger / "JLink"), "win32") is None


@windows_only
def test_the_version_resource_of_a_real_windows_file_is_read(tmp_path):
    import sys

    from tan.core.jlink_version import windows_file_version

    python = os.path.join(sys.base_prefix, "python.exe")
    assert windows_file_version(python)[:2] == sys.version_info[:2]
    assert windows_file_version(_file(tmp_path / "JLink.exe")) is None
    assert windows_file_version(str(tmp_path / "missing.exe")) is None


@pytest.mark.parametrize(
    ("name", "version"),
    [("JLink_V974", (974, "")), ("JLink_V968a", (968, "a")), ("JLink_V1016", (1016, "")),
     ("JLink_Linux_V974_x86_64", (974, "")), ("JLink_V10.16b", (1016, "b")),
     ("JLink", None), ("JLinkOld", None)],
)
def test_folder_version(name, version):
    assert jb.folder_version(name) == version
