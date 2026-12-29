# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1745: tan stops the J-Link of a `tan probe dump`, and `tan probe identify` starts at once. The
probe leaves USB a moment later (`fake_probe.Probe`), so `identify` must wait before its first J-Link. No
hardware: the J-Link is the stub of `test_probe_dump.py`."""
from __future__ import annotations

import os

import pytest

from tan.commands import jlink_notes, jlink_runner, jlink_running, probe_cmd
from tan.commands.jlink_runner import Spawned
from tan.core import jlink_session as js
from tests.commands.fake_probe import TIMES, Probe
from tests.commands.test_probe_command import env  # noqa: F401 -- a fixture
from tests.commands.test_probe_dump import DumpJlink

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables / filenames")

CUT = "SEGGER J-Link Commander V10.16\nJ-Link>connect\n"
AWAY = "Connecting to J-Link via USB...FAILED: Cannot connect to J-Link.\n"


class Stopped(DumpJlink):
    """tan stops the first `savebin`. A J-Link that starts before the probe is back cannot open it."""

    def __init__(self, monkeypatch, probe, ctrl_c):
        super().__init__(monkeypatch)
        self.probe, self.ctrl_c = probe, ctrl_c

    def _spawn(self, argv, script, timeout, exe, **kw):
        early = len(self.probe.bad)
        self.probe.starts_one("list" if "ShowEmuList" in script else "read")
        if len(self.probe.bad) > early:
            return Spawned(stdout=AWAY, returncode=1)
        out = super()._spawn(argv, script, timeout, exe, **kw)
        if "savebin" not in script or self.probe.stops:
            return out
        self.probe.stopped()
        if not self.ctrl_c:
            return Spawned(CUT, timed_out=True, killed=True)
        err = KeyboardInterrupt()
        err.jlink_output = Spawned(CUT, killed=True)
        raise err


@pytest.fixture(params=TIMES)
def probe(env, monkeypatch, request):  # noqa: F811
    monkeypatch.setattr(jlink_running, "running", lambda _exe=None: False)
    return Probe(monkeypatch, times=TIMES[request.param])


def _tan(env, probe, verb, *args, **kw):  # noqa: F811
    return probe_cmd._run(
        verb, *(args or (None, None)), None, str(env / "build"), None, probe.info.usb_path, None,
        str(env), enumerate_probes=probe.on_usb, **kw)


@pytest.mark.parametrize("ctrl_c", [False, True], ids=["time limit", "ctrl-c"])
def test_identify_right_after_a_stopped_dump(env, monkeypatch, capsys, probe, ctrl_c):  # noqa: F811
    Stopped(monkeypatch, probe, ctrl_c)
    dump = ("dump", "0x80010000", "0x4000")
    if ctrl_c:
        with pytest.raises(KeyboardInterrupt):
            _tan(env, probe, *dump, out=str(env / "slot0.bin"))
        said = capsys.readouterr().err
    else:
        rc, _data, issues, _lines = _tan(env, probe, *dump, out=str(env / "slot0.bin"))
        said = next(i.message for i in issues if i.severity == "error")
        assert rc == 1 and js.RUN_AGAIN in said
    assert js.PROBABLY_RESET in said and not (env / "slot0.bin").exists()
    before = len(probe.starts)

    rc, data, issues, _lines = _tan(env, probe, "identify")
    assert rc == 0 and data["identity"]["dpidr"] == "0x4C013477", issues
    assert len(probe.starts) > before and probe.bad == []
    assert "tan waits a few seconds until the probe is stable." in capsys.readouterr().err
    assert not [i for i in issues if "nplug" in i.message or "another program" in i.message]
    assert not list(jlink_notes._store().glob("*.json"))


def test_without_the_wait_identify_fails(env, monkeypatch, probe):  # noqa: F811
    """So the test above can fail."""
    Stopped(monkeypatch, probe, ctrl_c=False)
    monkeypatch.setattr(jlink_runner, "wait_until_stable", lambda *_a: True)
    _tan(env, probe, "dump", "0x80010000", "0x4000", out=str(env / "slot0.bin"))
    _tan(env, probe, "identify")
    assert probe.bad
