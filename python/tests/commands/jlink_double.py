# SPDX-License-Identifier: Apache-2.0
"""The one place where a test double takes the part of J-Link in `tan flash` (tan-cli#1693)."""
from __future__ import annotations

from tan.commands import flash_jlink

_REAL = flash_jlink.start


def put(monkeypatch, fake) -> None:
    """From now on `fake(argv, script, timeout, exe, cwd, **how)` is every J-Link: the list of the
    probes, the sessions that read, and (`conftest`) the write. It returns a `flash_cmd._Outcome`."""
    monkeypatch.setattr(flash_jlink, "start", fake)


def put_if_none(monkeypatch, fake) -> None:
    """The same, but a double that is there already stays."""
    if now() is _REAL:
        put(monkeypatch, fake)


def now():
    """The double, or the real start. A double around another one calls this first."""
    return flash_jlink.start
