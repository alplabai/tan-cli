# SPDX-License-Identifier: Apache-2.0
"""Which running system wrote a file that others may read too (tan-cli#1731)? A file lock and a
process list say something only on the system they belong to: Windows and WSL, two computers with
one network folder, or two containers do not see each other's.

Only hashes leave this module, so a file names no computer. A part that the system does not tell
is `None`."""
from __future__ import annotations

import ctypes
import hashlib
import os
import socket
import sys


def current() -> dict[str, str | None]:
    """`os`, `host` (the installation), `boot` (since its last start) and on Linux `pids` (the PID
    namespace)."""
    try:
        host, boot, pids = _parts()
    except (OSError, AttributeError, ValueError):
        host = boot = pids = None
    return {"os": sys.platform, "host": _hash(host), "boot": _hash(boot), "pids": _hash(pids)}


def same(one: dict[str, str | None], other: dict[str, str | None]) -> bool:
    """Both are the same running system. In doubt `False`."""
    return one == other and one.get("boot") is not None


def restarted(old: dict[str, str | None], new: dict[str, str | None]) -> bool:
    """`new` is the installation of `old` after another start: no process of then runs here any
    more.
    In doubt `False`."""
    return (old.get("os") == new["os"] and None not in (
        old.get("host"), new["host"], old.get("boot"), new["boot"])
        and old["host"] == new["host"] and old["boot"] != new["boot"])


def _hash(text: str | None) -> str | None:
    return hashlib.sha256(f"tan session: {text}".encode()).hexdigest()[:32] if text else None


def _parts() -> tuple[str | None, str | None, str | None]:
    if os.name == "nt":
        return _windows()
    if sys.platform.startswith("linux"):
        machine = _file("/etc/machine-id")
        # With the name: copied virtual machines often have the same ID.
        return (f"{machine} {os.uname().nodename}" if machine else None,
                _file("/proc/sys/kernel/random/boot_id"), os.readlink("/proc/self/ns/pid"))
    return _sysctl("kern.uuid"), _sysctl("kern.bootsessionuuid"), None  # macOS


def _file(path: str) -> str | None:
    try:
        with open(path, encoding="ascii") as fh:
            return fh.read().strip() or None
    except (OSError, ValueError):
        return None


def _windows() -> tuple[str | None, str | None, None]:
    import winreg  # noqa: PLC0415 -- Windows only

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
        # With the name, as on Linux: copied installations can have the same ID.
        host = f"{winreg.QueryValueEx(key, 'MachineGuid')[0]} {socket.gethostname()}"
    # `KUSER_SHARED_DATA.BootId`: Windows counts its starts there. 0 before Windows 10 1803.
    count = ctypes.c_uint32.from_address(0x7FFE0000 + 0x2C4).value
    return host, f"{host} {count}" if count else None, None


def _sysctl(name: str) -> str | None:
    libc = ctypes.CDLL(None)
    text, size = ctypes.create_string_buffer(256), ctypes.c_size_t(256)
    if libc.sysctlbyname(name.encode(), text, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    return text.value.decode("ascii", errors="replace") or None
