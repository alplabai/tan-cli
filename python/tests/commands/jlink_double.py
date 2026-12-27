# SPDX-License-Identifier: Apache-2.0
"""The one place where a test double takes the part of J-Link in `tan flash` (tan-cli#1693)."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from tan.commands import flash_jlink, jlink_process, jlink_runner
from tan.core.jlink_session import SCRIPT_PREAMBLE

END = "Script processing completed."
_REAL = flash_jlink.start


def put(monkeypatch, fake) -> None:
    """From now on `fake(argv, script, timeout, exe, cwd, **how)` is every J-Link: the list of the
    probes, the sessions that read, and (`conftest`) the write. It returns a `flash_cmd._Outcome`.
    A good list gets J-Link's last line when it has none. A session that `jlink_process` would not start,
    because its script does more than such a session needs, gets the answer of `jlink_process`."""
    def start(argv, script, *a, **k):
        if jlink_process.refused_here(script) is not None:
            return _REAL(argv, script, *a, **k)
        out = fake(argv, script, *a, **k)
        if "ShowEmuList" in script and out.success and END not in out.stdout:
            out = replace(out, stdout=f"{out.stdout}\n{END}\n")
        return out

    monkeypatch.setattr(flash_jlink, "start", start)


def put_if_none(monkeypatch, fake) -> None:
    """The same, but a double that is there already stays."""
    if now() is _REAL:
        put(monkeypatch, fake)


def now():
    """The double, or the real start. A double around another one calls this first."""
    return flash_jlink.start


def as_a_process(monkeypatch, fake) -> None:
    """`fake(argv, script, timeout, exe)` answers in the place of the J-Link program only. All that tan does
    around it is real, also the check of the script in `jlink_process.spawn`."""
    def run(argv, exe, timeout, *_a, **_k):
        script = Path(argv[-1]).read_text(encoding="utf-8")
        assert script.startswith(SCRIPT_PREAMBLE)
        return fake(argv[:-1], script.removeprefix(SCRIPT_PREAMBLE), timeout, exe)

    monkeypatch.setattr(jlink_runner, "spawn", jlink_process.spawn)
    monkeypatch.setattr(jlink_process, "run_process", run)
