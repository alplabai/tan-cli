# SPDX-License-Identifier: Apache-2.0
"""Where tan may take the J-Link Commander binary from (tan-cli#1336).

Flow D spawns the J-Link tool with the user's privileges while a probe is
attached, for the probe listing, the DPIDR preflight, the write and the
read-back. The workspace `.venv` is part of the PROJECT -- a checkout can ship
its own `.venv/bin/JLinkExe` -- so tan's "a west-capable venv is trusted"
rule (right for `west`) must not reach this program. It is resolved ONLY from:

1. an explicit `--jlink <path>` (a CLI input);
2. the `TAN_JLINK` environment variable (an environment input);
3. `PATH` as the user's own environment has it -- never with the project venv
   prepended, and skipping any PATH entry that is a virtualenv bin directory inside the project
   directory (an activated project `.venv/bin` is still the project's);
4. a known SEGGER install root, newest version first: `/opt/SEGGER/*`,
   `/Applications/SEGGER/*`, `%ProgramFiles%` / `%ProgramFiles(x86)%` `\\SEGGER\\*`.

A Java JDK's `bin/jlink` answers to the name `JLink` where file names ignore case. It is
never accepted, from any of the four (tan-cli#1694); see `is_segger_commander`.

Never a manifest field: `build/system-manifest.yaml` is regenerated from the
checkout and is exactly the surface a hostile project controls.

The ONE resolution is used by every J-Link spawn in a run, so the listing that
verifies the probe, the preflight that verifies the board, the write and the
read-back all execute the same binary, and the envelope reports it as
`jlink.binary`.
"""
from __future__ import annotations

import glob
import os
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from tan.core.jlink_version import Version, folder_version, installed_version
from tan.core.tool_lookup import resolve_tool

#: The binary identities, in preference order (same as `flash_plan._JLINK_BINARIES`).
JLINK_NAMES = ("JLinkExe", "JLink")

#: The environment override.
ENV_OVERRIDE = "TAN_JLINK"

#: How `JlinkBinary.source` starts for a binary from an install folder.
_INSTALL_SOURCE = "SEGGER install"


@dataclass(frozen=True)
class JlinkBinary:
    """A resolved J-Link binary: absolute `path` and where it came from."""

    path: str
    source: str


#: Where SEGGER's own installers put the package on macOS and on every other POSIX host.
_POSIX_INSTALL_DIRS = {"darwin": "/Applications/SEGGER", "linux": "/opt/SEGGER"}

def _folder_key(path: str, platform: str) -> tuple[int, str, bool]:
    """Sort key of one install folder: its version (`installed_version`), and for the same
    version the folder that names it before a plain `JLink`. A folder whose version cannot
    be read comes last; `passed_over_note` tells the operator."""
    number, letter = installed_version(path, platform) or (-1, "")
    return number, letter, folder_version(os.path.basename(path)) is not None


def _install_roots(env: Mapping[str, str], platform: str) -> list[str]:
    """The SEGGER install folders, newest version first (tan-cli#1694). Compared as
    numbers: as text, `JLink_V974` came before `JLink_V1016`."""
    if platform.startswith("win"):
        bases = [env.get(var) for var in ("ProgramFiles", "ProgramFiles(x86)")]
        parents = [os.path.join(base, "SEGGER") for base in bases if base]
    else:
        parents = [_POSIX_INSTALL_DIRS.get(platform, _POSIX_INSTALL_DIRS["linux"])]
    roots = [
        root for parent in parents
        for root in sorted(glob.glob(os.path.join(glob.escape(parent), "JLink*")))
    ]
    return sorted(roots, key=lambda root: _folder_key(root, platform), reverse=True)


def jdk_home(path: str) -> str | None:
    """The Java home when `path` is really a JDK's own `jlink` (Java's linker, which
    Windows and macOS also find under the name `JLink`), else `None`. Links are followed;
    nothing is started. A JDK's home, the parent of its `bin`, holds a `release` file with
    a `JAVA_VERSION` line and `lib/modules`. A program of another name in that `bin` (a
    `JLinkExe` wrapper) is not Java's."""
    real = os.path.realpath(path)
    if os.path.splitext(os.path.basename(real))[0].lower() != "jlink":
        return None
    home = os.path.dirname(os.path.dirname(real))
    if os.path.isfile(os.path.join(home, "lib", "modules")):
        return home
    try:
        with open(os.path.join(home, "release"), encoding="utf-8", errors="replace") as fh:
            return home if "JAVA_VERSION" in fh.read(65536) else None
    except OSError:
        return None


def _names_in(directory: str) -> list[str]:
    try:
        return os.listdir(directory)
    except OSError:
        return []


def _has_segger_library(directory: str) -> bool:
    """Whether SEGGER's J-Link library, which Commander cannot run without, is there:
    `JLinkARM.dll` / `JLink_x64.dll`, `libjlinkarm.so*`, `libjlinkarm*.dylib`."""
    names = [name.lower() for name in _names_in(directory)]
    return any(
        n.startswith("libjlinkarm") or (n.startswith("jlink") and n.endswith(".dll"))
        for n in names
    )


def is_segger_commander(path: str, name: str) -> bool:
    """Whether the program found on PATH under `name` may be used as SEGGER's Commander
    (tan-cli#1694). Judged from files only: starting an unknown program to ask it who it is
    would already be the mistake.

    * A JDK's `jlink` never is.
    * `JLinkExe` is: no other program has that name, and a wrapper script of that name (the
      board farm's) has no SEGGER files beside it.
    * `JLink` is when SEGGER's library is beside the real file, or when it is an operator's
      own wrapper spelled exactly `JLink` (`JLink.cmd`, never an `.exe`). Java's tools and
      the shims of Java version managers are spelled `jlink`."""
    if jdk_home(path) is not None:
        return False
    if name == "JLinkExe" or _has_segger_library(os.path.dirname(os.path.realpath(path))):
        return True
    return not path.lower().endswith(".exe") and _spelled_jlink(path)


def _spelled_jlink(path: str) -> bool:
    """Whether the file is spelled `JLink...`, as SEGGER does. PATH matching can ignore
    case, so the spelling is read from the directory itself."""
    directory, base = os.path.split(path)
    return any(
        on_disk.startswith("JLink") for on_disk in _names_in(directory)
        if on_disk.lower() == base.lower()
    )


def _path_matches(name: str, env: Mapping[str, str]) -> Iterator[str]:
    """What each PATH entry has under `name`, in order. Each entry is looked up by
    `resolve_tool`, so its rules (no current directory, `%PATHEXT%`) stay the only ones."""
    path = env.get("PATH")
    if path is None:
        entries = [] if os.name == "nt" else os.get_exec_path(dict(env))
    else:
        entries = path.split(os.pathsep)
    for entry in entries:
        found = resolve_tool(name, {**env, "PATH": entry}).resolved if entry else None
        if found:
            yield found


def _on_path(name: str, env: Mapping[str, str]) -> str | None:
    """The first PATH entry whose `name` is SEGGER's Commander; one that is not (a JDK's
    `jlink`) does not end the search."""
    return next((p for p in _path_matches(name, env) if is_segger_commander(p, name)), None)


def _in_dir(directory: str, platform: str) -> str | None:
    suffixes = ("", ".exe") if platform.startswith("win") else ("",)
    for name in JLINK_NAMES:
        for suffix in suffixes:
            candidate = os.path.join(directory, name + suffix)
            if os.path.isfile(candidate):
                return candidate
    return None


def _inside(path: str, root: str) -> bool:
    try:
        real_path, real_root = os.path.realpath(path), os.path.realpath(root)
        return os.path.commonpath([real_path, real_root]) == real_root
    except (ValueError, OSError):
        return False


def is_venv_bin(folder: str) -> bool:
    return os.path.isfile(os.path.join(os.path.dirname(os.path.realpath(folder)), "pyvenv.cfg"))


def _is_project_venv_bin(entry: str, project_dir: str) -> bool:
    """A PATH entry that is a virtualenv `bin`/`Scripts` directory (its parent holds
    `pyvenv.cfg`) living INSIDE the project directory."""
    return _inside(entry, project_dir) and is_venv_bin(entry)


def _path_without_project(env: Mapping[str, str], project_dir: str | None) -> dict[str, str]:
    """`env` with every PATH entry that is a project virtualenv's bin directory removed
    -- an ACTIVATED project `.venv` on the user's PATH is still the project's, and the
    whole point of tan-cli#1336 is that the project's venv never supplies this binary."""
    path = env.get("PATH")
    if not project_dir or not path:
        return dict(env)
    kept = [d for d in path.split(os.pathsep) if d and not _is_project_venv_bin(d, project_dir)]
    return {**env, "PATH": os.pathsep.join(kept)}


def skipped_note(
    cli_path: str | None = None,
    env: Mapping[str, str] | None = None,
    *,
    project_dir: str | None = None,
) -> str:
    """Names the `JLink.exe` files on PATH that `resolve_jlink` skipped because SEGGER's
    library is not beside them (a package manager's shim, say); "" when there is none, or
    when the operator named a binary, so that PATH was not searched. A JDK's `jlink` and
    other programs spelled `jlink` are not mentioned."""
    env = os.environ if env is None else env
    if cli_path or env.get(ENV_OVERRIDE):
        return ""
    skipped = [
        p for p in _path_matches("JLink", _path_without_project(env, project_dir))
        if not is_segger_commander(p, "JLink") and jdk_home(p) is None and _spelled_jlink(p)
    ]
    if not skipped:
        return ""
    return (
        f"tan skipped {', '.join(skipped)} on PATH, because SEGGER's J-Link library is not "
        f"beside it. If it is SEGGER's J-Link Commander, name it with --jlink or {ENV_OVERRIDE}."
    )


def passed_over_note(
    found: JlinkBinary, env: Mapping[str, str] | None = None, *, platform: str | None = None
) -> str:
    """Names the install folders with a Commander whose version tan cannot read, when
    another folder was used instead; else ""."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    if not found.source.startswith(_INSTALL_SOURCE):
        return ""
    passed = [
        root for root in _install_roots(env, platform)
        if root != os.path.dirname(found.path) and _in_dir(root, platform)
        and installed_version(root, platform) is None
    ]
    if not passed:
        return ""
    return (
        f"tan passed over {', '.join(passed)}, because it cannot read which J-Link version is "
        f"in there. To use it, set {ENV_OVERRIDE} to the J-Link Commander in that folder."
    )


def installed(
    env: Mapping[str, str] | None = None, *, platform: str | None = None
) -> list[tuple[str, Version]]:
    """`(program, version)` of the J-Links in the install folders, newest first, without those whose
    version tan cannot read."""
    platform = sys.platform if platform is None else platform
    return [
        (program, version) for root in _install_roots(os.environ if env is None else env, platform)
        if (program := _in_dir(root, platform)) and (version := installed_version(root, platform))
    ]


def explicit_jdk_refusal(
    cli_path: str | None, env: Mapping[str, str] | None = None, *, origin: str = "--jlink"
) -> str | None:
    """Why `resolve_jlink` refused the binary the operator named, when that binary is a
    JDK's `jlink`; `None` in every other case. `origin` is where `cli_path` came from."""
    env = os.environ if env is None else env
    value, origin = (cli_path, origin) if cli_path else (env.get(ENV_OVERRIDE), ENV_OVERRIDE)
    if not value or not os.path.isfile(value):
        return None
    home = jdk_home(value)
    if home is None:
        return None
    return (
        f"{origin} names {value}, which is the `jlink` linker of the Java JDK in {home}, not "
        f"SEGGER's J-Link Commander. tan did not start it. Point {origin} at SEGGER's JLinkExe "
        "(JLink.exe on Windows) or at a wrapper for it."
    )


def named_refusal(
    cli_path: str | None, env: Mapping[str, str] | None = None, *, origin: str = "--jlink"
) -> str | None:
    """Why `resolve_jlink` refused the binary the operator named: a JDK's `jlink`, a folder or
    no file; `None` when none was named."""
    env = os.environ if env is None else env
    value, name = (cli_path, origin) if cli_path else (env.get(ENV_OVERRIDE), ENV_OVERRIDE)
    if not value or (jdk := explicit_jdk_refusal(cli_path, env, origin=origin)):
        return jdk if value else None
    if os.path.isfile(value):
        return None
    what = "is a folder, not a program file" if os.path.isdir(value) else "is no file"
    return (f"{name} names {value}, which {what}. Point {name} at SEGGER's JLinkExe (JLink.exe on "
            "Windows) or at a wrapper for it.")


def resolve_jlink(
    cli_path: str | None,
    env: Mapping[str, str] | None = None,
    *,
    platform: str | None = None,
    project_dir: str | None = None,
) -> JlinkBinary | None:
    """The J-Link binary tan may spawn, or `None` when none is found. An
    explicit `cli_path` / `TAN_JLINK` that does not name an existing file
    resolves to `None` rather than falling through: the operator named a
    binary, and quietly using a different one is the thing this refuses. So does one that
    names a JDK's `jlink`; `explicit_jdk_refusal` words that."""
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    for value, source in ((cli_path, "the --jlink flag"), (env.get(ENV_OVERRIDE), f"{ENV_OVERRIDE}")):
        if value:
            path = os.path.abspath(value)
            usable = os.path.isfile(path) and jdk_home(path) is None
            return JlinkBinary(path, source) if usable else None
    path_env = _path_without_project(env, project_dir)
    for name in JLINK_NAMES:
        found = _on_path(name, path_env)
        if found:
            return JlinkBinary(os.path.abspath(found), "PATH")
    for root in _install_roots(env, platform):
        found = _in_dir(root, platform)
        if found:
            return JlinkBinary(found, f"{_INSTALL_SOURCE} {root}")
    return None
