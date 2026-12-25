# SPDX-License-Identifier: Apache-2.0
"""tan-cli#1712: a `tan` that a test starts never finds the J-Link software of the host."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
#: A host with J-Link in an install folder: a made-up one, because a test cannot write to the real one.
CHILD = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from tan.core import jlink_binary, jlink_probe
jlink_binary._POSIX_INSTALL_DIRS = dict.fromkeys(("linux", "darwin"), sys.argv[2])
env = {"PATH": "", "ProgramFiles": os.path.dirname(sys.argv[2])}
found = jlink_binary.resolve_jlink(None, env)
print(json.dumps([found and found.path, jlink_probe.enumerate_jlinks.__module__]))
"""


@pytest.fixture
def host(tmp_path):
    program = tmp_path / "SEGGER" / "JLink_V950" / ("JLink.exe" if os.name == "nt" else "JLinkExe")
    program.parent.mkdir(parents=True)
    program.write_text("", encoding="utf-8")
    program.chmod(0o755)
    return program


def _child(host, *options, **kw):
    done = subprocess.run(
        [sys.executable, *options, "-c", CHILD, str(PACKAGE_ROOT), str(host.parent.parent)],
        capture_output=True, text=True, check=True, timeout=60, **kw)
    return json.loads(done.stdout)


@pytest.mark.parametrize("env", [None, {"PYTHONPATH": str(PACKAGE_ROOT)}, {"PYTHONPATH": None}],
                         ids=["inherited", "own PYTHONPATH", "no PYTHONPATH"])
def test_a_child_process_does_not_find_the_jlink_of_the_host(host, env):
    kw = {} if env is None else {
        "env": {k: v for k, v in {**os.environ, **env}.items() if v is not None}}
    found, probes = _child(host, **kw)
    assert found is None
    assert probes == "sitecustomize"  # and no probe


def test_the_same_child_without_the_guard_finds_it(host):
    """`-E` ignores `PYTHONPATH`. It shows that the test above looks in the right folder."""
    found, probes = _child(host, "-E")
    assert found and Path(found) == host
    assert probes == "tan.core.jlink_probe"
