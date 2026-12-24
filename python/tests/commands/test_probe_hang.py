# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1693: `tan probe identify` with a real program that hangs as J-Link V9.74 once did:
an ID session printed up to its `S/N:` line and then nothing. No hardware."""
from __future__ import annotations

import os
import sys
import time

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


@pytest.mark.parametrize("urbs,outcome,said", [
    (None, "timed-out", ["timed out in the dpidr session",
                         "(2 tries in all); tan stopped J-Link after its time limit"]),
    (7, "hung-before-target", ["hung before it reached the board in the dpidr session",
                               "(2 tries in all); tan stopped J-Link, so the board may"]),
])
def test_a_hang_after_the_serial_number_is_stopped_and_repeated_once(
        env, monkeypatch, urbs, outcome, said):  # noqa: F811
    marker, waits, hung, real = env / "hung", [], [], jlink_process._Run._exited
    limits, skipped = [], [0.0]

    def exited(run, limit_s):
        """The time to wait is over as soon as the program hangs, however slow this computer is."""
        limits.append(limit_s)
        while not real(run, 0.05):
            said_all = marker.exists() and "S/N: " in run.output.texts()[0]
            if said_all and hung in ([], [run.proc.pid]):
                hung[:] = [run.proc.pid]
                skipped[0] += limit_s
                return False
        return True

    monkeypatch.setattr(jlink_process, "_clock", lambda: time.monotonic() + skipped[0])
    monkeypatch.setattr(jlink_runner, "urb_count", lambda _path: urbs)
    (env / "tools" / "JLinkExe").write_text(PROGRAM.format(marker=str(marker)), encoding="utf-8")
    monkeypatch.setattr(jlink_process._Run, "_exited", exited)
    monkeypatch.setattr(jlink_runner, "_sleep", waits.append)
    rc, data, issues, _ = _run(env, "identify", build_root=_manifest(env))
    assert rc == 0 and data["identity"]["dpidr"] == "0x4C013477", issues
    assert codes(issues) == ["probe.jlink-retried", "probe.core-not-checked"]
    assert all(words in issues[0].message for words in said), issues[0].message
    assert [(a["outcome"], a["returncode"]) for a in data["connection"]["attempts"]] == [
        ("ok", 0), (outcome, -1), ("ok", 0), ("ok", 0)]
    assert max(limits) == 5.0 and 60 < skipped[0] <= 75  # a look every 5 s, up to the time limit
    # The pause, then the probe was watched until `SETTLED_S` after the stop. A slow PC needs fewer looks.
    assert waits[0] == js.RETRY_DELAY_S and {*waits[1:]} == {js.RECOVERY_POLL_S}
    assert js.STABLE_POLLS <= len(waits) - 1 <= js.SETTLED_S / js.RECOVERY_POLL_S
    with pytest.raises(ProcessLookupError):  # tan started it, so tan has collected it
        os.kill(hung[0], 0)
