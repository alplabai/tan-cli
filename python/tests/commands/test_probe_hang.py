# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan probe identify` with a real program that hangs as J-Link V9.74 once did:
an ID session printed up to its `S/N:` line and then nothing. No hardware."""
from __future__ import annotations

import os
import sys

import pytest

from tan.commands import jlink_process, jlink_runner
from tan.core import jlink_session as js
from tests.commands.test_probe_command import (  # noqa: F401 -- `env` is a fixture
    SERIAL, _manifest, _run, codes, env,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX executables")

PROGRAM = f"""#!{sys.executable}
import os, sys, time
script, marker = open(sys.argv[-1]).read(), {{marker!r}}
if "ShowEmuList" in script:
    print("J-Link[0]: Connection: USB, Serial number: {SERIAL}, ProductName: J-Link")
    sys.exit(0)
print("Processing script file...\\nJ-Link>exec DisableAutoUpdateFW\\nOK (returned: 0)")
print("Connecting to J-Link ...O.K.\\nS/N: {int(SERIAL)}", flush=True)
if not os.path.exists(marker):
    open(marker, "w").close()
    time.sleep(120)
print("VTref=1.780V\\nRead DP register 0 = 0x4C013477\\nScript processing completed.")
"""


def test_a_hang_after_the_serial_number_is_stopped_and_repeated_once(env, monkeypatch):  # noqa: F811
    marker, waits, hung, real = env / "hung", [], [], jlink_process._Run._exited

    def exited(run, limit_s):
        """The time limit is over as soon as the program hangs, however slow this computer is."""
        assert limit_s == 75.0
        while not real(run, 0.05):
            if marker.exists() and not hung:
                hung.append(run.proc.pid)
                return False
        return True

    (env / "tools" / "JLinkExe").write_text(PROGRAM.format(marker=str(marker)), encoding="utf-8")
    monkeypatch.setattr(jlink_process._Run, "_exited", exited)
    monkeypatch.setattr(jlink_runner, "_sleep", waits.append)
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert rc == 0 and data["identity"]["dpidr"] == "0x4C013477", issues
    assert codes(issues) == ["probe.jlink-retried", "probe.core-not-checked"]
    assert "timed out in the dpidr session" in issues[0].message
    assert "(2 tries in all); tan stopped J-Link after its time limit" in issues[0].message
    assert [(a["outcome"], a["returncode"]) for a in data["connection"]["attempts"]] == [
        ("ok", 0), ("timed-out", -1), ("ok", 0), ("ok", 0)]
    # the pause, then the probe was watched until it had been on USB for 3 s
    assert waits == [js.RETRY_DELAY_S] + [js.RECOVERY_POLL_S] * (js.STABLE_POLLS - 1)
    with pytest.raises(ProcessLookupError):  # tan started it, so tan has collected it
        os.kill(hung[0], 0)
