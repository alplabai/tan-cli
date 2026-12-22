# SPDX-License-Identifier: Apache-2.0
"""Which J-Link version a SEGGER install folder holds, read from names and files only
(tan-cli#1694). No J-Link program is started.

In order: the folder's own name, the name of the folder it links to, then the files in it:

* Linux and macOS: the version in the name of SEGGER's library. The real installs V9.50
  and V9.74 hold `libjlinkarm.so.9.50.0` and `libjlinkarm.so.9.74.0`.
* Windows: the version resource of `JLink.exe`, else of SEGGER's DLL.

A version is `(major * 100 + minor, letter)`, as SEGGER writes it: V9.68a is `(968, "a")`.
In a file version the letter is the third number: 0 none, 1 `a`, 2 `b`."""
from __future__ import annotations

import os
import re

#: `JLink_V974`, `JLink_V968a`, `JLink_V1016`, `JLink_Linux_V974_x86_64`, `JLink_V10.16`.
_FOLDER_VERSION_RE = re.compile(r"_V(\d+)(?:\.(\d{2}))?([a-z]?)(?![a-z0-9])", re.I)
#: `libjlinkarm.so.9.74.0`, `libjlinkarm.9.74.0.dylib`; not the links `libjlinkarm.so.9`.
_LIBRARY_VERSION_RE = re.compile(
    r"^libjlinkarm\.(?:so\.(\d+)\.(\d+)\.(\d+)|(\d+)\.(\d+)\.(\d+)\.dylib)$"
)
#: The Windows files whose version resource states the J-Link version, in this order.
_WINDOWS_FILES = ("JLink.exe", "JLink_x64.dll", "JLinkARM.dll")

Version = tuple[int, str]


def folder_version(name: str) -> Version | None:
    """The version an install folder's name states: `JLink_V968a` -> `(968, "a")`,
    `JLink_V1016` -> `(1016, "")`. `None` for a folder without one (`JLink`)."""
    match = _FOLDER_VERSION_RE.search(name)
    if match is None:
        return None
    number, minor, letter = match.groups()
    return int(number) * 100 + int(minor) if minor else int(number), letter.lower()


def _from_numbers(major: int, minor: int, revision: int) -> Version | None:
    # A generic 1.0.0 or a year is no J-Link version: count it as not readable, so that the
    # folder comes last and `tan doctor` names it, instead of sorting it by a wrong number.
    if not 4 <= major <= 99 or minor > 99:
        return None
    return major * 100 + minor, chr(ord("a") + revision - 1) if 1 <= revision <= 26 else ""


def _library_version(folder: str) -> Version | None:
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    found = [
        _from_numbers(*(int(n) for n in match.groups() if n is not None))
        for match in map(_LIBRARY_VERSION_RE.match, names) if match
    ]
    return max((v for v in found if v is not None), default=None)


def windows_file_version(path: str) -> tuple[int, int, int] | None:
    """The first three numbers of a Windows file's version resource, or `None`. Windows
    reads the resource as data; the file is not run."""
    if os.name != "nt" or not os.path.isfile(path):
        return None
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("version")
    api.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    api.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    api.GetFileVersionInfoW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    api.VerQueryValueW.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.UINT)]
    size = api.GetFileVersionInfoSizeW(path, None)
    if not size:
        return None
    block, value, length = ctypes.create_string_buffer(size), ctypes.c_void_p(), wintypes.UINT()
    if not api.GetFileVersionInfoW(path, 0, size, block) or not api.VerQueryValueW(
        block, "\\", ctypes.byref(value), ctypes.byref(length)
    ):
        return None
    # VS_FIXEDFILEINFO: signature, structure version, file version (high, low), ...
    if length.value < 16:
        return None
    signature, _structure, high, low = ctypes.cast(value, ctypes.POINTER(wintypes.DWORD * 4))[0]
    if signature != 0xFEEF04BD:
        return None
    return high >> 16, high & 0xFFFF, low >> 16


def installed_version(folder: str, platform: str) -> Version | None:
    """The J-Link version in `folder`, or `None` when nothing states it."""
    named = folder_version(os.path.basename(folder)) or folder_version(
        os.path.basename(os.path.realpath(folder)))
    if named is not None:
        return named
    if not platform.startswith("win"):
        return _library_version(folder)
    for name in _WINDOWS_FILES:
        numbers = windows_file_version(os.path.join(folder, name))
        version = _from_numbers(*numbers) if numbers else None
        if version is not None:
            return version
    return None
